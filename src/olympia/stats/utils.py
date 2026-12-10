from contextlib import contextmanager

from django.core.management.base import CommandError
from django.db import InterfaceError, OperationalError, connection

from olympia.core import logger
from olympia.stats.models import ThemeUpdateCount, UpdateCount


log = logger.getLogger('z.stats')
CONNECTION_ERRORS = (InterfaceError, OperationalError)


@contextmanager
def stats_lock(operation):
    """Coordinate with the legacy consumer on the writer's MySQL session."""
    name = f'stats_pipeline_{operation}'
    with connection.cursor() as cursor:
        cursor.execute('SELECT GET_LOCK(%s, 0)', [name])
        acquired, = cursor.fetchone()
        if acquired is None:
            raise CommandError(f'Could not acquire the {name} lock')
        try:
            yield acquired == 1
        finally:
            if acquired == 1:
                try:
                    cursor.execute('SELECT RELEASE_LOCK(%s)', [name])
                except CONNECTION_ERRORS:
                    # MySQL releases advisory locks when their session closes.
                    connection.close()
                    log.warning('Lost the MySQL session while releasing %s', name)


def migrate_theme_update_count(lwt, static_theme, **kw):
    """Create UpdateCount instances from ThemeUpdateCount instances.
    By default all instances for the specified lwt (lightweight theme) are
    copied.  Any additional **kw are passed to the filter to - for example to
    limit to a certain day or day range."""
    theme_update_counts = ThemeUpdateCount.objects.filter(
        addon_id=lwt.id, **kw).iterator()
    update_counts = [
        UpdateCount(addon_id=static_theme.id, date=tuc.date, count=tuc.count)
        for tuc in theme_update_counts
    ]
    UpdateCount.objects.bulk_create(update_counts, 100)
