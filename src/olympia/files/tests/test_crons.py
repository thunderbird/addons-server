import os
import time

from django.conf import settings

from freezegun import freeze_time

from olympia.files.cron import cleanup_extracted_file
from olympia.files.file_viewer import FileViewer
from olympia.files.tests.test_file_viewer import get_file, make_file


def test_cleanup_only_removes_expired_archives():
    file_ = make_file(1, get_file('webextension.xpi'))
    with freeze_time('2017-01-08 23:59:00'):
        viewer = FileViewer(file_)
        assert viewer.prepare()
        prepared_at = time.time()
        os.utime(viewer.cache_dir, (prepared_at, prepared_at))

    with freeze_time('2017-01-09 00:01:00'):
        cleanup_extracted_file()
        assert FileViewer(file_).load_index()

    with freeze_time('2017-01-16 00:01:00'):
        cleanup_extracted_file()
        assert not os.path.exists(viewer.cache_dir)


@freeze_time('2017-01-08 10:01:00')
def test_cleanup_still_removes_old_daily_directories():
    root = os.path.join(settings.TMP_PATH, 'file_viewer')
    today = os.path.join(root, '0108')
    yesterday = os.path.join(root, '0107')
    os.makedirs(today)
    os.makedirs(yesterday)

    cleanup_extracted_file()

    assert os.path.exists(today)
    assert not os.path.exists(yesterday)
