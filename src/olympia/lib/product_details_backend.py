import json
import logging
from pathlib import Path
from threading import Lock
from time import monotonic

from django.conf import settings

from product_details.storage import PDFileStorage


log = logging.getLogger(__name__)
THUNDERBIRD_VERSIONS_FILENAME = 'thunderbird_versions.json'
THUNDERBIRD_VERSIONS_REFRESH = 60


def thunderbird_versions_path():
    return Path(settings.STORAGE_ROOT) / 'cache' / THUNDERBIRD_VERSIONS_FILENAME


def validate_thunderbird_versions(data):
    required = ('LATEST_THUNDERBIRD_VERSION', 'LATEST_THUNDERBIRD_NIGHTLY_VERSION')
    if not isinstance(data, dict) or any(
        not isinstance(data.get(key), str) or not data[key] for key in required
    ):
        raise ValueError('Thunderbird version data must include Release and Daily versions.')
    return data


class NoCachePDFileStorage(PDFileStorage):
    """Keep each requested product-details file parsed in the worker."""

    def __init__(self, json_dir=None, cache_name=None, cache_timeout=None):
        super().__init__(json_dir, cache_name, cache_timeout)
        self._json_data = {}
        self._use_shared_versions = json_dir is None
        self._thunderbird_versions = None
        self._next_refresh = 0
        self._refresh_lock = Lock()

    def data(self, name):
        if self._use_shared_versions and name == THUNDERBIRD_VERSIONS_FILENAME:
            self._refresh_thunderbird_versions()
            if self._thunderbird_versions is not None:
                return self._thunderbird_versions

        data = self._json_data.get(name)
        if data is not None:
            return data

        content = self.content(name)
        if not content:
            return None
        try:
            data = json.loads(content)
        except ValueError:
            return None

        self._json_data[name] = data
        return data

    def _refresh_thunderbird_versions(self):
        if monotonic() < self._next_refresh or not self._refresh_lock.acquire(blocking=False):
            return
        try:
            now = monotonic()
            if now < self._next_refresh:
                return
            self._next_refresh = now + THUNDERBIRD_VERSIONS_REFRESH
            with thunderbird_versions_path().open(encoding='utf-8') as source:
                self._thunderbird_versions = validate_thunderbird_versions(json.load(source))
        except FileNotFoundError:
            log.debug('Shared Thunderbird version file is missing.')
        except (OSError, ValueError) as exc:
            log.warning('Could not read shared Thunderbird version data: %s', exc)
        finally:
            self._refresh_lock.release()
