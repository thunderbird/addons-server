from unittest.mock import patch

import pytest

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


def test_init_sentry():
    dsn = 'https://public@sentry.invalid/42'
    with patch.object(sentry, 'get_secret', return_value=dsn + '\n') as get, \
            patch.object(sentry.sentry_sdk, 'init') as init:
        sentry.init_sentry('test/sentry_dsn', 'abc123')
    get.assert_called_once_with('test/sentry_dsn')
    options = init.call_args[1]
    assert options['dsn'] == dsn
    assert options['release'] == 'abc123'
    assert options['traces_sampler'] is sentry.traces_sampler
    assert options['data_collection']['stack_frame_variables'] is False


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
