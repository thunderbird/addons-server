"""Production error reporting and performance sampling."""
import logging

import sentry_sdk
from sentry_sdk.integrations.atexit import AtexitIntegration
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.dedupe import DedupeIntegration
from sentry_sdk.integrations.django import DjangoIntegration

from olympia.core.languages import LANGUAGE_MAPPING
from olympia.lib.settings_secrets import get_secret


# Sampling runs before LocaleAndAppURLMiddleware strips the URL prefix.
HOMEPAGES = {f'/{locale}/thunderbird/' for locale in LANGUAGE_MAPPING}


def traces_sampler(context):
    environ = context.get('wsgi_environ', {})
    if (environ.get('REQUEST_METHOD') == 'GET' and
            environ.get('PATH_INFO') in HOMEPAGES):
        return 0.1
    return 0.0


def scrub_error_url(event, hint):
    # Django 1.11 can fall back to a raw URL containing a private token.
    if event.get('request'):
        event['request'].pop('url', None)
    if (event.get('transaction') or '').startswith('/'):
        event.pop('transaction')
    return event


def scrub_cache_keys(event, hint):
    # Cache keys can include session IDs. Keep timings and hit/miss data.
    for span in event.get('spans') or ():
        if (span.get('op') or '').startswith('cache.'):
            span.pop('description', None)
            if span.get('data'):
                span['data'].pop('cache.key', None)
    return event


def init_sentry(secret_name, release):
    try:
        dsn = get_secret(secret_name)
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError('Expected a non-empty Sentry DSN')
        sentry_sdk.init(
            dsn=dsn.strip(),
            environment='production',
            release=release,
            ca_certs='/etc/ssl/certs/ca-certificates.crt',
            default_integrations=False,
            integrations=[
                AtexitIntegration(),
                DedupeIntegration(),
                DjangoIntegration(middleware_spans=True, cache_spans=True,
                                  signals_spans=False),
                CeleryIntegration(propagate_traces=False),
            ],
            traces_sampler=traces_sampler,
            before_send=scrub_error_url,
            before_send_transaction=scrub_cache_keys,
            data_collection={
                'user_info': False,
                'cookies': {'mode': 'off'},
                'http_headers': {'request': {'mode': 'off'}},
                'http_bodies': [],
                'url_query_params': {'mode': 'off'},
                'stack_frame_variables': False,
                'database_query_data': False,
                'queues': False,
            },
        )
    except Exception as exc:
        # Observability must not block startup or log the DSN.
        logging.getLogger(__name__).warning(
            'Sentry disabled (%s). Check access to %s and its DSN.',
            type(exc).__name__, secret_name)
