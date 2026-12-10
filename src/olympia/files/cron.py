import os
import shutil
import time

from datetime import datetime

from django.conf import settings

import olympia.core.logger

from olympia.files.file_viewer import (
    EXTRACTED_ARCHIVE_LIFETIME, archive_lock, extracted_archive_root)
from olympia.files.models import FileValidation


log = olympia.core.logger.getLogger('z.cron')


def cleanup_extracted_file():
    log.info('Removing extracted files for file viewer.')
    root = os.path.join(settings.TMP_PATH, 'file_viewer')
    if os.path.isdir(root):
        today = datetime.now().strftime('%m%d')
        for day in os.listdir(root):
            path = os.path.join(root, day)
            if day != today and os.path.isdir(path):
                try:
                    shutil.rmtree(path)
                except OSError:
                    log.warning('Could not remove %s', path, exc_info=True)

    root = extracted_archive_root()
    if not os.path.isdir(root):
        return
    cutoff = time.time() - EXTRACTED_ARCHIVE_LIFETIME.total_seconds()
    with os.scandir(root) as entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            try:
                if entry.name.endswith('.expired'):
                    shutil.rmtree(entry.path)
                    continue
                if entry.stat().st_mtime > cutoff:
                    continue
                file_id = entry.name.split('-', 1)[0]
                with archive_lock(file_id) as acquired:
                    if acquired and os.stat(entry.path).st_mtime <= cutoff:
                        retired = entry.path + '.expired'
                        os.rename(entry.path, retired)
                        shutil.rmtree(retired)
            except FileNotFoundError:
                continue
            except OSError:
                log.warning('Could not retire %s', entry.path, exc_info=True)


def cleanup_validation_results():
    """Will remove all validation results.  Used when the validator is
    upgraded and results may no longer be relevant."""
    all = FileValidation.objects.all()
    log.info('Removing %s old validation results.' % (all.count()))
    all.delete()
