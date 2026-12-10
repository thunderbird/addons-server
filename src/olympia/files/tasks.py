from django.conf import settings
from django.core.cache import cache

from celery import Task
from celery.exceptions import MaxRetriesExceededError, Retry
from kombu.exceptions import OperationalError

import olympia.core.logger

from olympia.amo.celery import task
from olympia.amo.decorators import use_primary_db
from olympia.files.file_viewer import FileViewer
from olympia.files.models import File, WebextPermission
from olympia.files.utils import parse_xpi
from olympia.users.models import UserProfile


log = olympia.core.logger.getLogger('z.files.task')
PREPARATION_TIMEOUT = 5 * 60
LOCK_RETRY_DELAY = 5


def queue_file_viewer(viewer):
    key = 'file-viewer-pending:{}'.format(viewer.archive_key)
    if cache.add(key, True, timeout=PREPARATION_TIMEOUT):
        viewer.preparation_message().delete()
        try:
            prepare_file_viewer.apply_async(
                args=(viewer.file.pk, viewer.archive_key), retry=False,
                expires=PREPARATION_TIMEOUT)
        except (OperationalError, OSError):
            cache.delete(key)
            log.warning('Could not queue archive %s', viewer, exc_info=True)
            return False
    return True


# Publish directly so the request can report a broker failure immediately.
@task(base=Task, bind=True, ignore_result=True, soft_time_limit=240,
      time_limit=270, default_retry_delay=LOCK_RETRY_DELAY,
      max_retries=PREPARATION_TIMEOUT // LOCK_RETRY_DELAY)
@use_primary_db
def prepare_file_viewer(self, file_id, archive_key):
    file_ = (File.objects.filter(pk=file_id)
             .select_related('version__addon').first())
    key = 'file-viewer-pending:{}'.format(archive_key)
    viewer = FileViewer(file_) if file_ else None
    if viewer is None or viewer.archive_key != archive_key:
        cache.delete(key)
        return
    try:
        if not viewer.prepare():
            # An extraction may already own the shared lock without preparing
            # the index. Check again once it has had a chance to finish.
            self.retry()
    except Retry:
        raise
    except MaxRetriesExceededError:
        log.info('Archive %s is still locked after retrying', file_id)
    except Exception as exc:
        viewer.report_preparation_error(exc)
    else:
        viewer.preparation_message().delete()
    cache.delete(key)


@task
@use_primary_db
def extract_webext_permissions(ids, **kw):
    log.info('[%s@%s] Extracting permissions from Files, starting at id: %s...'
             % (len(ids), extract_webext_permissions.rate_limit, ids[0]))
    files = File.objects.filter(pk__in=ids).no_transforms()

    # A user needs to be passed down to parse_xpi(), so we use the task user.
    user = UserProfile.objects.get(pk=settings.TASK_USER_ID)

    for file_ in files:
        try:
            log.info('Parsing File.id: %s @ %s' %
                     (file_.pk, file_.current_file_path))
            parsed_data = parse_xpi(file_.current_file_path, user=user)
            permissions = parsed_data.get('permissions', [])
            # Add content_scripts host matches too.
            for script in parsed_data.get('content_scripts', []):
                permissions.extend(script.get('matches', []))
            if permissions:
                log.info('Found %s permissions for: %s' %
                         (len(permissions), file_.pk))
                WebextPermission.objects.update_or_create(
                    defaults={'permissions': permissions}, file=file_)
        except Exception as err:
            log.error('Failed to extract: %s, error: %s' % (file_.pk, err))
