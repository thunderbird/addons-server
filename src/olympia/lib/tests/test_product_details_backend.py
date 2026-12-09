import json
from unittest.mock import patch

from product_details import ProductDetails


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
