import logging
import os
import re
from urllib.parse import parse_qsl, urlencode

from a2wsgi import WSGIMiddleware


SEARCH_FIELDS = {'q', 'tag', 'cat', 'appver', 'atype', 'platform', 'sort',
                 'page', 'page_size', 'type', 'app', 'lang'}
VERSIONCHECK_FIELDS = {'reqVersion', 'id', 'version', 'appID', 'appVersion',
                       'currentAppVersion', 'appOS', 'appABI', 'maxAppVersion',
                       'compatMode', 'locale', 'status', 'updateType'}
SEARCH_PATH = re.compile(r'/(?:search|autocomplete|recommendations|tag)(?:/|$)')


def filter_access_log(record):
    """Keep Uvicorn's HTTP access record, including known public query fields."""
    client, method, target, protocol, status = record.args
    path, _, query = target.partition('?')
    if '/users/unsubscribe/' in path:
        prefix, endpoint, _ = path.partition('/users/unsubscribe/')
        path = prefix + endpoint + '[redacted]'
    elif query:
        fields = ()
        if path.endswith('/VersionCheck.php'):
            fields = VERSIONCHECK_FIELDS
        elif SEARCH_PATH.search(path):
            fields = SEARCH_FIELDS
        elif path.startswith('/user-media/addons/'):
            fields = {'filehash'}
        params = parse_qsl(query, keep_blank_values=True)
        query = urlencode([(key, value) for key, value in params if key in fields])
        if query:
            path += '?' + query
    record.args = (client, method, path, protocol, status)
    return True


def adapt_wsgi(app):
    # Both WSGI apps configure logging on import and disable existing loggers.
    logging.getLogger('uvicorn.error').disabled = False
    access_log = logging.getLogger('uvicorn.access')
    access_log.addFilter(filter_access_log)
    access_log.disabled = False
    return WSGIMiddleware(app, workers=int(os.environ.get('WSGI_THREADS', 4)))
