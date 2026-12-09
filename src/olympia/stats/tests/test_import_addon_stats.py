import hashlib
import json
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, call

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection

import pytest

from olympia.amo.tests import addon_factory
from olympia.stats.management.commands import import_addon_stats as importer
from olympia.stats.models import UpdateCount


DAY = '2026-12-08'
NEXT_DAY = '2026-12-09'


class Handoffs:
    def __init__(self):
        self.objects = {}

    def get_paginator(self, operation):
        assert operation == 'list_objects_v2'
        return self

    def paginate(self, *, Bucket, Prefix, StartAfter):
        yield {'Contents': [{'Key': key} for key in sorted(self.objects)
                            if key.startswith(Prefix) and key > StartAfter]}

    def get_object(self, *, Bucket, Key):
        return {'Body': BytesIO(self.objects[Key])}

    def ready(self, day, revision='revision', guid='addon@example', count=1):
        artifacts = {}
        for group, data in {
            'app': '{3550f703-e582-4d05-9a08-453d09bdfdc6}\t140.0',
            'locale': 'en-US',
            'os': 'WINNT',
            'status': 'userEnabled',
            'version': '1.0',
        }.items():
            body = f'{day}\t{guid}\t{data}\t{count}\t112\r\n'.encode()
            key = f'prod/atn/artifacts/{day}/{revision}/{group}'
            self.objects[key] = body
            artifacts[group] = {
                'key': key, 'size': len(body), 'sha256': hashlib.sha256(body).hexdigest(),
            }
        manifest = {'day': day, 'revision': revision, 'artifacts': artifacts}
        self.objects[f'prod/atn/ready/{day}.json'] = json.dumps(manifest).encode()
        return manifest


@pytest.fixture
def handoffs():
    return Handoffs()


@pytest.fixture
def phases(monkeypatch):
    phases = Mock()
    for name in ('import_counts', 'index_counts', 'write_metrics_totals', 'write_average'):
        monkeypatch.setattr(importer, name, getattr(phases, name))
    monkeypatch.setattr(importer, 'utc_today', lambda: date(2026, 12, 10))
    return phases


def test_verify_artifacts_and_keep_escaped_fields(handoffs, tmp_path):
    manifest = handoffs.ready(DAY, guid='addon!!@example')
    artifact = manifest['artifacts']['status']
    key = artifact['key']
    original = handoffs.objects[key]
    body = original + b'bad\trow\n' + original.replace(b'addon', b'\xffaddon')
    handoffs.objects[key] = body
    artifact.update(size=len(body), sha256=hashlib.sha256(body).hexdigest())

    importer.stage_artifacts(handoffs, 'bucket', manifest, tmp_path)

    assert len(list((tmp_path / DAY).iterdir())) == 5
    assert (tmp_path / DAY / 'update_counts_by_status.hive').read_bytes() == original


def test_dry_run_rejects_checksum_mismatch(handoffs, tmp_path):
    manifest = handoffs.ready(DAY)
    handoffs.objects[manifest['artifacts']['os']['key']] = b'wrong'
    checkpoint = tmp_path / 'completed.json'

    with pytest.raises(CommandError, match=f'import {DAY}'):
        importer.consume(handoffs, 'bucket', checkpoint, date.fromisoformat(DAY), dry_run=True)

    assert not checkpoint.exists()


def test_retries_only_the_failed_index_and_imports_a_new_revision(handoffs, phases, tmp_path):
    manifest = handoffs.ready(DAY)
    checkpoint = tmp_path / 'completed.json'
    first_day = date.fromisoformat(DAY)
    handoffs.ready(NEXT_DAY)
    phases.index_counts.side_effect = [RuntimeError('search unavailable'), None]

    with pytest.raises(CommandError, match=f'index {DAY}'):
        importer.consume(handoffs, 'bucket', checkpoint, first_day)

    assert json.loads(checkpoint.read_bytes()) == {
        'average_pending': False,
        'completed': {NEXT_DAY: 'revision'},
        'progress': {DAY: {'revision': 'revision', 'imported': True, 'totals': True}},
    }
    phases.import_counts.assert_any_call(handoffs, 'bucket', manifest, False, False)
    phases.write_metrics_totals.assert_has_calls([call(DAY), call(NEXT_DAY)])
    phases.write_average.assert_called_once()

    phases.reset_mock(side_effect=True)
    importer.consume(handoffs, 'bucket', checkpoint, first_day)
    assert phases.mock_calls == [call.index_counts(DAY)]

    phases.reset_mock()
    revised = handoffs.ready(DAY, revision='second-revision')
    importer.consume(handoffs, 'bucket', checkpoint, first_day)
    phases.import_counts.assert_called_once_with(handoffs, 'bucket', revised, False, False)
    assert json.loads(checkpoint.read_bytes())['completed'][DAY] == 'second-revision'


def test_imports_later_days_but_average_waits_for_missing_day(handoffs, phases, tmp_path):
    checkpoint = tmp_path / 'completed.json'
    first_day = date.fromisoformat(DAY)
    later = handoffs.ready(NEXT_DAY)

    importer.consume(handoffs, 'bucket', checkpoint, first_day)

    phases.import_counts.assert_called_once_with(handoffs, 'bucket', later, False, False)
    phases.write_average.assert_not_called()

    phases.reset_mock()
    first = handoffs.ready(DAY)
    importer.consume(handoffs, 'bucket', checkpoint, first_day)
    phases.import_counts.assert_called_once_with(handoffs, 'bucket', first, False, False)
    phases.write_average.assert_called_once()


def test_production_cron_entry_points_use_the_handoff(handoffs, phases, settings, monkeypatch):
    settings.ATN_STATS_HANDOFF_BUCKET = 'handoff-bucket'
    settings.ATN_STATS_HANDOFF_FIRST_DAY = DAY
    settings.READ_ONLY = False
    handoffs.ready(DAY)
    ready = Mock(return_value=handoffs)
    catalog = Mock()
    monkeypatch.setattr(importer.boto3, 'client', ready)
    monkeypatch.setattr(importer, 'write_catalog_totals', catalog)

    call_command('cron', 'update_addon_average_daily_users')
    call_command('cron', 'update_global_totals')

    ready.assert_called_once_with('s3', region_name='us-west-2')
    checkpoint = Path(settings.SHARED_STORAGE) / 'stats-pipeline' / 'completed.json'
    assert json.loads(checkpoint.read_bytes())['completed'] == {DAY: 'revision'}
    catalog.assert_called_once()


def test_concurrent_imports_share_an_exclusive_lock(tmp_path):
    with importer.job_lock(tmp_path, 'import') as acquired:
        assert acquired
        with importer.job_lock(tmp_path, 'import') as duplicate:
            assert not duplicate
        with importer.job_lock(tmp_path, 'catalog') as catalog:
            assert catalog


@pytest.mark.django_db
def test_import_updates_counts_and_rejects_removals_atomically(handoffs):
    addon = addon_factory(guid='addon@example')
    manifest = handoffs.ready(DAY, count=3)
    importer.import_counts(handoffs, 'bucket', manifest, False, False)
    first = UpdateCount.objects.get(addon=addon, date=DAY)
    assert first.count == 3

    importer.import_counts(handoffs, 'bucket', manifest, False, True)
    assert UpdateCount.objects.get(addon=addon, date=DAY).pk == first.pk

    other = addon_factory(guid='other@example')
    revised = handoffs.ready(DAY, revision='different', guid=other.guid, count=5)
    with pytest.raises(CommandError, match='removes add-ons'):
        importer.import_counts(handoffs, 'bucket', revised, False, False)
    assert UpdateCount.objects.get(addon=addon, date=DAY).pk == first.pk
    assert not UpdateCount.objects.filter(addon=other, date=DAY).exists()


@pytest.mark.django_db
def test_catalog_retry_keeps_successful_point_in_time_counts(monkeypatch):
    day = date.fromisoformat(DAY)
    monkeypatch.setattr(importer, 'utc_today', lambda: date.fromisoformat(NEXT_DAY))
    count_first = Mock(return_value=9)
    count_second = Mock(side_effect=[ValueError('temporary failure'), 5])
    monkeypatch.setattr(importer.tasks, '_get_daily_jobs', lambda day: {
        'addon_count_public': count_first, 'collection_count_total': count_second,
    })
    sleep = Mock()
    monkeypatch.setattr(importer.time, 'sleep', sleep)

    importer.write_catalog_totals()

    count_first.assert_called_once()
    assert count_second.call_count == 2
    sleep.assert_called_once_with(300)
    with connection.cursor() as cursor:
        cursor.execute('SELECT name, count FROM global_stats WHERE date=%s', [day])
        assert dict(cursor.fetchall()) == {'addon_count_public': 9, 'collection_count_total': 5}
