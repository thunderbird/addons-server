import json
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError

import pytest
from product_details import ProductDetails
from product_details.settings_defaults import PROD_DETAILS_DIR

from olympia.amo.management.commands import update_product_details
from olympia.lib import product_details_backend


def test_product_details_reads_the_requested_file_once(tmpdir):
    expected = {'LATEST_THUNDERBIRD_VERSION': '140.0'}
    tmpdir.join('thunderbird_versions.json').write(
        json.dumps(expected))
    details = ProductDetails(json_dir=str(tmpdir))
    storage = details._storage

    with patch.object(storage, 'content', wraps=storage.content) as read:
        with patch.object(storage, '_cache') as shared_cache:
            assert details.thunderbird_versions == expected
            assert details.thunderbird_versions == expected

    read.assert_called_once_with('thunderbird_versions.json')
    assert shared_cache.mock_calls == []


def test_running_workers_reload_the_scheduled_snapshot(settings, tmp_path):
    settings.STORAGE_ROOT = tmp_path
    path = tmp_path / 'cache' / 'thunderbird_versions.json'
    bundled = ProductDetails(json_dir=PROD_DETAILS_DIR).thunderbird_versions
    workers = [ProductDetails(), ProductDetails()]
    published = {
        'LATEST_THUNDERBIRD_VERSION': '140.0',
        'LATEST_THUNDERBIRD_NIGHTLY_VERSION': '142.0a1',
    }

    with patch.object(product_details_backend, 'monotonic', return_value=100) as clock:
        assert [worker.thunderbird_versions for worker in workers] == [bundled, bundled]

        with patch.object(update_product_details.requests, 'get') as get:
            get.return_value.json.return_value = published
            call_command('update_product_details')
        get.assert_called_once_with(update_product_details.THUNDERBIRD_VERSIONS_URL, timeout=10)
        assert json.loads(path.read_text()) == published
        assert [worker.thunderbird_versions for worker in workers] == [bundled, bundled]

        clock.return_value += product_details_backend.THUNDERBIRD_VERSIONS_REFRESH
        assert [worker.thunderbird_versions for worker in workers] == [published, published]

        path.write_text('{}')
        clock.return_value += product_details_backend.THUNDERBIRD_VERSIONS_REFRESH
        assert [worker.thunderbird_versions for worker in workers] == [published, published]

        path.unlink()
        clock.return_value += product_details_backend.THUNDERBIRD_VERSIONS_REFRESH
        assert [worker.thunderbird_versions for worker in workers] == [published, published]


def test_invalid_feed_keeps_the_published_snapshot(settings, tmp_path):
    settings.STORAGE_ROOT = tmp_path
    path = tmp_path / 'cache' / 'thunderbird_versions.json'
    previous = {
        'LATEST_THUNDERBIRD_VERSION': '140.0',
        'LATEST_THUNDERBIRD_NIGHTLY_VERSION': '142.0a1',
    }
    path.parent.mkdir()
    path.write_text(json.dumps(previous))

    with patch.object(update_product_details.requests, 'get') as get:
        get.return_value.json.return_value = {'LATEST_THUNDERBIRD_VERSION': '141.0'}
        with pytest.raises(CommandError, match='Could not fetch Thunderbird version data'):
            call_command('update_product_details')
    assert json.loads(path.read_text()) == previous
