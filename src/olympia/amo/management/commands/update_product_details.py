import json
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management.base import BaseCommand, CommandError

import requests

from olympia.lib.product_details_backend import (
    THUNDERBIRD_VERSIONS_FILENAME,
    thunderbird_versions_path,
    validate_thunderbird_versions,
)


THUNDERBIRD_VERSIONS_URL = (
    f'https://product-details.mozilla.org/1.0/{THUNDERBIRD_VERSIONS_FILENAME}'
)


class Command(BaseCommand):
    help = 'Publish the Thunderbird version feed to shared storage.'

    def handle(self, **options):
        try:
            response = requests.get(THUNDERBIRD_VERSIONS_URL, timeout=10)
            response.raise_for_status()
            versions = validate_thunderbird_versions(response.json())
        except (requests.RequestException, ValueError) as exc:
            raise CommandError(f'Could not fetch Thunderbird version data: {exc}') from exc

        destination = thunderbird_versions_path()
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            # Keep the temporary file on the same mount for an atomic replacement.
            with TemporaryDirectory(dir=destination.parent) as directory:
                snapshot = Path(directory) / destination.name
                snapshot.write_text(json.dumps(versions), encoding='utf-8')
                snapshot.replace(destination)
        except OSError as exc:
            raise CommandError(f'Could not publish Thunderbird version data: {exc}') from exc

        self.stdout.write(f'Updated Thunderbird version data at {destination}')
