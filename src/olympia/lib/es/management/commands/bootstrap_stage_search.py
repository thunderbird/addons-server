import re

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from olympia import amo
from olympia.addons.indexers import AddonIndexer, create_new_index
from olympia.addons.models import Addon
from olympia.addons.tasks import index_addons
from olympia.amo.search import get_es
from olympia.amo.utils import chunked
from olympia.lib.es.utils import timestamp_index


class Command(BaseCommand):
    help = 'Initialize the public catalog on the dedicated stage search domain.'

    def handle(self, *args, **options):
        endpoint = getattr(settings, 'STAGE_SEARCH_URL', '')
        alias = AddonIndexer.get_index_alias()
        if (settings.ENV != 'tbstage' or alias != 'addons_tbstage' or
                settings.ES_HOSTS != [endpoint] or
                settings.ENABLE_ADDON_STATS_INDEX or not re.fullmatch(
                    r'https://vpc-atn-stage-search-[a-z0-9]+\.us-west-2\.es\.amazonaws\.com',
                    endpoint)):
            raise CommandError('Expected the dedicated stage search domain.')

        es = get_es()
        if es.indices.exists_alias(name=alias):
            if not es.count(index=alias)['count']:
                raise CommandError('The stage search catalog alias is empty.')
            self.stdout.write('The stage search catalog is already initialized.')
            return

        add_ons = (Addon.objects.public()
                   .filter(appsupport__app__in=[amo.THUNDERBIRD.id, amo.SEAMONKEY.id])
                   .order_by('pk').values_list('pk', flat=True).distinct())
        ids = list(add_ons)
        if not ids:
            raise CommandError('No public add-ons were found in the stage database.')

        index = timestamp_index(alias)
        create_new_index(index)
        self.stdout.write('Indexing {} public add-ons into {}.'.format(len(ids), index))
        for batch in chunked(ids, 100):
            index_addons(batch, index=index)

        es.indices.refresh(index=index)
        count = es.count(index=index)['count']
        if count < len(ids):
            raise CommandError('Stage catalog is incomplete ({}/{}).'.format(count, len(ids)))

        es.indices.put_alias(index=index, name=alias)
        self.stdout.write('Initialized {} with {} add-ons.'.format(alias, count))
