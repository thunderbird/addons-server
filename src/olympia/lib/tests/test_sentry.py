from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from unittest.mock import patch

import pytest
import sentry_sdk
from sentry_sdk.transport import Transport

from olympia.lib import sentry


@pytest.mark.parametrize('path, method, rate', [
    ('/en-US/thunderbird/', 'GET', 0.1),
    ('/de/thunderbird/', 'GET', 0.1),
    ('/en-US/thunderbird/', 'POST', 0.0),
    ('/en-US/thunderbird/search/', 'GET', 0.0),
    ('/robots.txt', 'GET', 0.0),
])
def test_sampling(path, method, rate):
    context = {
        'wsgi_environ': {'PATH_INFO': path, 'REQUEST_METHOD': method},
        'parent_sampled': True,
    }
    assert sentry.traces_sampler(context) == rate


def test_no_task_traces():
    assert sentry.traces_sampler({'parent_sampled': True}) == 0.0


def _capture_sentry_event():
    events = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            events.append(envelope.get_event())

    dsn = 'https://public@sentry.invalid/42'
    with patch.object(sentry, 'get_secret', return_value=dsn + '\n') as get, \
            patch('sentry_sdk.transport.HttpTransport', MemoryTransport):
        sentry.init_sentry('test/sentry_dsn', 'abc123')
    get.assert_called_once_with('test/sentry_dsn')
    assert sentry_sdk.is_initialized()
    client = sentry_sdk.get_client()
    assert isinstance(client.transport, MemoryTransport)
    options = client.options
    assert options['dsn'] == dsn
    assert options['traces_sampler'] is sentry.traces_sampler
    assert options['data_collection']['stack_frame_variables'] is False
    sentry_sdk.capture_message('ATN startup test')
    return events


def test_init_sentry():
    # Sentry patches Django and Celery process-wide during initialization.
    with ProcessPoolExecutor(1, mp_context=get_context('spawn')) as pool:
        events = pool.submit(_capture_sentry_event).result()
    assert len(events) == 1
    assert events[0]['message'] == 'ATN startup test'
    assert events[0]['release'] == 'abc123'
    assert events[0]['environment'] == 'production'


@pytest.mark.parametrize('value', [None, '  ', {}, 'invalid-dsn'])
def test_invalid_secret_is_optional(value):
    with patch.object(sentry, 'get_secret', return_value=value), \
            patch.object(sentry.logging, 'getLogger') as logger:
        sentry.init_sentry('test/sentry_dsn', 'abc123')
    assert logger.return_value.warning.called
    assert 'invalid-dsn' not in str(logger.return_value.warning.call_args)


def test_unavailable_secret_is_optional():
    with patch.object(sentry, 'get_secret', side_effect=Exception), \
            patch.object(sentry.sentry_sdk, 'init') as init:
        sentry.init_sentry('test/sentry_dsn', 'abc123')
    init.assert_not_called()


def test_error_url_removed():
    event = {'request': {'url': 'https://example.org/private/'},
             'transaction': '/private/'}
    assert sentry.scrub_error_url(event, {}) == {'request': {}}


def test_scrubbers_allow_missing_metadata():
    event = {'request': None, 'transaction': None, 'spans': [{'op': None}]}
    assert sentry.scrub_error_url(event, {}) is event
    assert sentry.scrub_cache_keys(event, {}) is event


def test_cache_keys_removed():
    cache = {'op': 'cache.get', 'description': 'private',
             'data': {'cache.key': ['private'], 'cache.hit': True}}
    db = {'op': 'db', 'description': 'SELECT 1'}
    event = sentry.scrub_cache_keys({'spans': [cache, db]}, {})
    assert event['spans'] == [
        {'op': 'cache.get', 'data': {'cache.hit': True}}, db]
