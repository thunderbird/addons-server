from celery import Task

import olympia.core.logger

from olympia import amo
from olympia.activity.models import ActivityLog, CommentLog, VersionLog
from olympia.addons.models import Addon
from olympia.amo.celery import task
from olympia.amo.decorators import use_primary_db
from olympia.files.file_viewer import FileViewer
from olympia.files.tasks import queue_file_viewer
from olympia.reviewers.models import AutoApprovalSummary
from olympia.versions.models import Version


log = olympia.core.logger.getLogger('z.task')


def queue_review_archives(version_id):
    try:
        prepare_review_archives.apply_async(args=(version_id,), retry=False,
                                            expires=15 * 60)
    except Exception:
        log.warning('Could not queue review preparation for version %s',
                    version_id, exc_info=True)


@task(base=Task, ignore_result=True)
@use_primary_db
def prepare_review_archives(version_id):
    version = (Version.objects.filter(
        pk=version_id, addon__status__in=amo.VALID_ADDON_STATUSES,
        addon__disabled_by_user=False).first())
    if not version or not version.is_unreviewed:
        return
    for candidate in (version, version.find_review_comparison()):
        if candidate:
            for file_ in candidate.all_files:
                viewer = FileViewer(file_)
                if not viewer.is_prepared():
                    queue_file_viewer(viewer)


@task
def add_commentlog(items, **kw):
    log.info('[%s@%s] Adding CommentLog starting with ActivityLog: %s' %
             (len(items), add_commentlog.rate_limit, items[0]))

    for al in ActivityLog.objects.filter(pk__in=items):
        # Delete existing entries:
        CommentLog.objects.filter(activity_log=al).delete()

        # Create a new entry:
        if 'comments' in al.details:
            CommentLog(comments=al.details['comments'], activity_log=al).save()


@task
def add_versionlog(items, **kw):
    log.info('[%s@%s] Adding VersionLog starting with ActivityLog: %s' %
             (len(items), add_versionlog.rate_limit, items[0]))

    for al in ActivityLog.objects.filter(pk__in=items):
        # Delete existing entries:
        VersionLog.objects.filter(activity_log=al).delete()

        for a in al.arguments:
            if isinstance(a, Version):
                vl = VersionLog(version=a, activity_log=al)
                vl.save()
                # We need to save it twice to backdate the created date.
                vl.created = al.created
                vl.save()


@task
@use_primary_db
def recalculate_post_review_weight(ids):
    """Recalculate the post-review weight that should be assigned to
    auto-approved add-on versions from a list of ids."""
    addons = Addon.objects.filter(id__in=ids)
    for addon in addons:
        summaries = AutoApprovalSummary.objects.filter(
            version__in=addon.versions.all())

        for summary in summaries:
            summary.calculate_weight()
            summary.save()
