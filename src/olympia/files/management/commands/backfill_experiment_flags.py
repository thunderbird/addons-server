from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand

from olympia.addons.models import Addon
from olympia.addons.tasks import index_addons
from olympia.amo.utils import chunked
from olympia.files.models import File
from olympia.files.utils import get_sha256, parse_addon


class Command(BaseCommand):
    help = 'Repair experiment and strict compatibility flags from verified XPI manifests.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Write the repairs. By default, only report them.')

    def handle(self, *args, **options):
        files = (File.objects.using('default').filter(is_webextension=True)
                 .exclude(is_experiment=True, strict_compatibility=True)
                 .select_related('version__addon')
                 .only('pk', 'status', 'filename', 'hash', 'is_experiment',
                       'strict_compatibility', 'version__version', 'version__addon__type',
                       'version__addon__status',
                       'version__addon__disabled_by_user').order_by('pk'))
        after = 0
        matches = updated = skipped = 0
        missing_experiment = missing_strict = 0
        while True:
            batch = list(files.filter(pk__gt=after)[:500])
            if not batch:
                break
            for file_ in batch:
                try:
                    with open(file_.current_file_path, 'rb') as archive:
                        data = parse_addon(archive, minimal=True)
                        if not (data.get('is_webextension') and data.get('is_experiment')):
                            continue
                        archive.seek(0)
                        if 'sha256:' + get_sha256(archive) != file_.hash:
                            raise ValueError('archive checksum differs from stored hash')
                except (OSError, ValidationError, ValueError) as exc:
                    skipped += 1
                    self.stderr.write('Skipped file {}: {}'.format(file_.pk, exc))
                    continue
                matches += 1
                missing_experiment += not file_.is_experiment
                missing_strict += not file_.strict_compatibility
                self.stdout.write('File {} (add-on {}): is_experiment={}, '
                                  'strict_compatibility={}'.format(
                                      file_.pk, file_.version.addon_id,
                                      file_.is_experiment, file_.strict_compatibility))
                if options['apply']:
                    updated += (File.objects.using('default')
                                .filter(pk=file_.pk, hash=file_.hash)
                                .exclude(is_experiment=True, strict_compatibility=True)
                                .update(is_experiment=True, strict_compatibility=True))
            after = batch[-1].pk
        self.stdout.write('Verified {} experiment files ({} missing is_experiment, '
                          '{} missing strict_compatibility), updated {}, skipped {}.'.format(
                              matches, missing_experiment, missing_strict, updated, skipped))
        if options['apply']:
            # Include already-repaired rows so a rerun recovers a partial cache
            # invalidation or search queue failure after the database writes.
            addons = (Addon.objects.using('default')
                     .filter(versions__files__is_webextension=True,
                             versions__files__is_experiment=True,
                             versions__files__strict_compatibility=True)
                     .only('pk', 'type').distinct().order_by('pk'))
            for batch in chunked(addons.iterator(), 100):
                for addon in batch:
                    addon.invalidate_d2c_versions()
                index_addons.delay([addon.pk for addon in batch])
