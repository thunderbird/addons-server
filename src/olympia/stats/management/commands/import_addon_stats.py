"""Consume the Thunderbird stats pipeline's dated S3 handoffs."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from contextlib import closing, contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import boto3
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connection, transaction

from olympia.addons.cron import calculate_addon_average_daily_users
from olympia.amo.celery import app
from olympia.amo.models import use_primary_db
from olympia.core import logger
from olympia.lib.es.utils import is_reindexing_amo, stats_index_lock
from olympia.stats import tasks
from olympia.stats.models import UpdateCount


log = logger.getLogger('z.stats')
READY_PREFIX = 'prod/atn/ready/'
GROUPS = {'app': 6, 'locale': 5, 'os': 5, 'status': 5, 'version': 5}
FIELD_SEPARATOR = re.compile(r'[\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029\x00]')


def utc_today():
    return datetime.now(timezone.utc).date()


def read_object(s3, bucket, key):
    with closing(s3.get_object(Bucket=bucket, Key=key)['Body']) as body:
        return body.read()


def ready_manifests(s3, bucket, first_day):
    for page in s3.get_paginator('list_objects_v2').paginate(
        Bucket=bucket, Prefix=READY_PREFIX, StartAfter=READY_PREFIX + first_day.isoformat(),
    ):
        for entry in page.get('Contents', ()):
            yield entry['Key']


def load_manifest(s3, bucket, key, first_day):
    name = key[len(READY_PREFIX):]
    day = date.fromisoformat(name[:-5])
    if name != f'{day}.json':
        raise ValueError(f'Invalid ready manifest key {key}')
    if day < first_day:
        return None
    manifest = json.loads(read_object(s3, bucket, key))
    if manifest['day'] != str(day):
        raise ValueError(f'Mismatched ready manifest date for {key}')
    revision = manifest['revision']
    if not isinstance(revision, str) or not revision or '/' in revision:
        raise ValueError(f'Invalid ready manifest revision for {key}')
    return manifest


def stage_artifacts(s3, bucket, manifest, folder):
    day, revision = manifest['day'], manifest['revision']
    artifacts = manifest['artifacts']
    if artifacts.keys() != GROUPS.keys():
        raise ValueError('Expected exactly five ATN aggregation files')
    folder = folder / day
    folder.mkdir()
    for group, columns in GROUPS.items():
        artifact = artifacts[group]
        key = artifact['key']
        if not key.startswith(f'prod/atn/artifacts/{day}/{revision}/') or '..' in key.split('/'):
            raise ValueError('ATN artifact outside the declared revision')
        body = read_object(s3, bucket, key)
        if len(body) != artifact['size'] or hashlib.sha256(body).hexdigest() != artifact['sha256']:
            raise ValueError(f'ATN artifact checksum mismatch for {group} on {day}')
        with (folder / f'update_counts_by_{group}.hive').open('wb') as target:
            write_valid_rows(body, target, day, columns)


def write_valid_rows(body, target, day, columns):
    accepted = rejected = 0
    # Only LF delimits physical records. Other line separators embedded in a
    # field are invalid rather than additional records.
    for line in BytesIO(body):
        line = line.rstrip(b'\n')
        if not line:
            continue
        if line.endswith(b'\r'):
            line = line[:-1]
        try:
            row = line.decode('utf-8').split('\t')
            valid = (len(row) == columns and row[0] == day
                     and not any(FIELD_SEPARATOR.search(field) for field in row)
                     and int(row[-2]) >= 0)
        except (UnicodeDecodeError, ValueError):
            valid = False
        if valid:
            # The producer already escaped literal exclamation marks.
            target.write(line + b'\r\n')
            accepted += 1
        else:
            rejected += 1
    if rejected:
        log.warning('Discarded %s malformed artifact rows for %s', rejected, day)
    if not accepted:
        raise ValueError(f'No usable artifact rows for {day} ({columns} columns)')


def import_counts(s3, bucket, manifest, dry_run, validate_only):
    folder = Path(tempfile.mkdtemp(prefix='atn-stats-'))
    try:
        stage_artifacts(s3, bucket, manifest, folder)
        if dry_run:
            return
        day = manifest['day']
        with connection.cursor() as cursor:
            cursor.execute('SHOW TABLE STATUS WHERE Name = %s', ['update_counts'])
            table_status = cursor.fetchone()
            if not table_status or table_status[1].lower() != 'innodb':
                raise CommandError('Atomic imports require an InnoDB update_counts table')
        fields = ('addon_id', 'count', 'applications', 'locales', 'oses', 'statuses', 'versions')
        counts = UpdateCount.objects.filter(date=day)
        with transaction.atomic():
            previous = set(counts.values_list('addon_id', flat=True))
            if validate_only:
                before = list(counts.order_by('addon_id').values(*fields))
            call_command('update_counts_from_file', str(folder), date=day, stats_source='file')
            current = set(counts.values_list('addon_id', flat=True))
            if not current or not previous.issubset(current):
                raise CommandError('Import is empty or removes add-ons. Reconcile search first.')
            if validate_only:
                if before != list(counts.order_by('addon_id').values(*fields)):
                    raise CommandError('ATN import parity mismatch')
                transaction.set_rollback(True)
                log.info('Verified import parity for %s and rolled back', day)
    finally:
        # The task's temporary filesystem is discarded even if cleanup fails.
        shutil.rmtree(folder, ignore_errors=True)


def write_totals(day, jobs, preserve_existing=False):
    failures = []
    with connection.cursor() as cursor:
        for name, calculate in jobs.items():
            try:
                if preserve_existing:
                    cursor.execute(
                        'SELECT count FROM global_stats WHERE name=%s AND date=%s', [name, day],
                    )
                    if cursor.fetchone() is not None:
                        continue
                expected = int(calculate() or 0)
                cursor.execute(
                    'REPLACE INTO global_stats (name, count, date) VALUES (%s, %s, %s)',
                    [name, expected, day],
                )
                cursor.execute(
                    'SELECT count FROM global_stats WHERE name=%s AND date=%s', [name, day],
                )
                if cursor.fetchone() != (expected,):
                    raise RuntimeError(f'Failed to verify {name} on {day}')
            except Exception:
                log.exception('Failed stats total %s on %s', name, day)
                failures.append(name)
    if failures:
        raise CommandError(f'Totals failed for {day}: {", ".join(failures)}')


def write_catalog_totals():
    day = utc_today() - timedelta(days=1)
    for attempt in range(6):
        if utc_today() != day + timedelta(days=1):
            raise CommandError(f'Catalog point-in-time counts are no longer available for {day}')
        try:
            write_totals(day, tasks._get_daily_jobs(day), preserve_existing=True)
            return
        except Exception:
            if attempt == 5:
                raise
            log.exception('Catalog totals for %s failed. Retrying in five minutes.', day)
            time.sleep(300)


def index_counts(day):
    if not settings.ENABLE_ADDON_STATS_INDEX:
        raise CommandError('Add-on statistics indexing is disabled')
    call_command('index_stats', date=day)


def write_metrics_totals(day):
    day = date.fromisoformat(day)
    write_totals(day, tasks._get_metrics_jobs(day))


def write_average():
    if calculate_addon_average_daily_users(using=DEFAULT_DB_ALIAS) is False:
        raise CommandError('Local statistics processing is disabled')


def save_checkpoint(path, state):
    pending = path.with_suffix('.tmp')
    with pending.open('w', encoding='utf-8') as stream:
        json.dump(state, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)


def attempt(errors, label, operation, *args):
    try:
        operation(*args)
    except Exception:
        log.exception('Failed %s', label)
        errors.append(label)
        return False
    return True


def consume(s3, bucket, checkpoint, first_day, *, dry_run=False, validate_only=False):
    try:
        state = json.loads(checkpoint.read_bytes())
    except FileNotFoundError:
        state = {'completed': {}}
    completed, progress = state['completed'], state.setdefault('progress', {})
    errors, imported = [], set()
    for key in ready_manifests(s3, bucket, first_day):
        try:
            manifest = load_manifest(s3, bucket, key, first_day)
        except Exception:
            log.exception('Failed to read ready manifest %s', key)
            errors.append(key)
            continue
        if manifest is None:
            continue
        day, revision = manifest['day'], manifest['revision']
        if not validate_only and completed.get(day) == revision:
            imported.add(day)
            continue
        phase = progress.get(day, {})
        if phase.get('revision') != revision:
            phase = {'revision': revision}
        if dry_run or validate_only or not phase.get('imported'):
            if not attempt(
                errors, f'import {day}', import_counts, s3, bucket, manifest, dry_run, validate_only,
            ):
                continue
            if dry_run or validate_only:
                log.info('Verified ATN handoff %s revision %s', day, revision)
                continue
            phase['imported'] = True
            progress[day] = phase
            state['average_pending'] = True
            save_checkpoint(checkpoint, state)
        imported.add(day)
        for name, operation in (('index', index_counts), ('totals', write_metrics_totals)):
            if not phase.get(name) and attempt(errors, f'{name} {day}', operation, day):
                phase[name] = True
                save_checkpoint(checkpoint, state)
        if phase.get('index') and phase.get('totals'):
            completed[day] = revision
            del progress[day]
            save_checkpoint(checkpoint, state)
            log.info('Completed ATN handoff %s revision %s', day, revision)

    if not (dry_run or validate_only) and state.get('average_pending'):
        today = utc_today()
        day = max(first_day, today - timedelta(days=12))
        missing = []
        while day < today:
            if str(day) not in imported:
                missing.append(str(day))
            day += timedelta(days=1)
        if missing:
            log.info('Average waits for required imports %s', ', '.join(missing))
        elif attempt(errors, 'average daily users', write_average):
            state['average_pending'] = False
            save_checkpoint(checkpoint, state)
            log.info('Updated average daily users')

    if errors:
        raise CommandError(f'ATN stats operations failed: {", ".join(errors)}')


@contextmanager
def synchronous_tasks():
    options = {'task_always_eager': True, 'task_eager_propagates': True}
    previous = {key: app.conf[key] for key in options}
    app.conf.update(options)
    try:
        yield
    finally:
        app.conf.update(previous)


@contextmanager
def job_lock(directory, name):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / f'{name}.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info('Another stats task owns the %s lock', name)
            yield False
        else:
            yield True


class Command(BaseCommand):
    help = 'Import verified ATN statistics from the Thunderbird stats pipeline'

    def add_arguments(self, parser):
        parser.add_argument('--bucket', default=settings.ATN_STATS_HANDOFF_BUCKET)
        parser.add_argument('--first-day', default=settings.ATN_STATS_HANDOFF_FIRST_DAY,
                            type=date.fromisoformat)
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument('--dry-run', action='store_true', help='Verify pending files only')
        mode.add_argument('--validate-only', action='store_true',
                          help='Compare imports with existing counts and roll back')
        mode.add_argument('--catalog-only', action='store_true',
                          help='Record yesterday’s point-in-time catalog totals')

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        catalog_only = options['catalog_only']
        if not dry_run and settings.READ_ONLY:
            raise CommandError('Stats processing requires a writable site')
        bucket, first_day = options['bucket'], options['first_day']
        if not catalog_only and (not bucket or not first_day):
            raise CommandError('Stats import requires a bucket and first day')
        directory = Path(settings.SHARED_STORAGE) / 'stats-pipeline'
        operation = 'catalog' if catalog_only else 'import'
        lock = nullcontext(True) if dry_run else job_lock(directory, operation)
        with lock as acquired:
            if not acquired:
                return
            if catalog_only:
                with use_primary_db():
                    write_catalog_totals()
            else:
                index_lock = nullcontext(True) if dry_run else stats_index_lock()
                with use_primary_db(), index_lock as can_import:
                    if not can_import or (not dry_run and is_reindexing_amo()):
                        log.info('Deferring the stats import while a rebuild is active')
                        return
                    s3 = boto3.client('s3', region_name='us-west-2')
                    with synchronous_tasks():
                        consume(s3, bucket, directory / 'completed.json', first_day,
                                dry_run=dry_run, validate_only=options['validate_only'])
