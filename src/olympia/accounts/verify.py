import requests

from django_statsd.clients import statsd

IdentificationError = LookupError


def fxa_identify(code, config=None):
    """Get an FxA profile for an access token. If identification fails an
    IdentificationError is raised."""
    try:
        with statsd.timer('accounts.fxa.identify.all'):
            token = get_fxa_token(code, config)['access_token']
            profile = get_fxa_profile(token, config)
    except Exception:
        statsd.incr('accounts.fxa.identify.all.fail')
        raise
    else:
        statsd.incr('accounts.fxa.identify.all.success')
        return profile


def get_fxa_token(code, config):
    payload = {
        'code': code,
        'client_id': config['client_id'],
        'client_secret': config['client_secret'],
    }
    if config.get('redirect_url'):
        payload['redirect_uri'] = config['redirect_url']
    with statsd.timer('accounts.fxa.identify.token'):
        response = requests.post(config['oauth_host'] + '/token', data=payload)
    if response.status_code != 200:
        raise IdentificationError(
            'FxA token endpoint returned HTTP {}'.format(response.status_code))
    data = response.json()
    if not data.get('access_token'):
        raise IdentificationError('FxA response missing access token')
    return data


def get_fxa_profile(token, config):
    with statsd.timer('accounts.fxa.identify.profile'):
        response = requests.get(config['profile_host'] + '/profile', headers={
            'Authorization': 'Bearer {token}'.format(token=token),
        })
    if response.status_code != 200:
        raise IdentificationError(
            'FxA profile endpoint returned HTTP {}'.format(response.status_code))
    profile = response.json()
    if not profile.get('email'):
        raise IdentificationError('FxA profile missing email')
    return profile
