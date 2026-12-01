import logging

import pytest

from services.wsgi.asgi import filter_access_log


@pytest.mark.parametrize('target, expected', [
    ('/thunderbird/search/?q=test&sort=popular&token=private',
     '/thunderbird/search/?q=test&sort=popular'),
    ('/update/VersionCheck.php?id=example&appVersion=115&unknown=private',
     '/update/VersionCheck.php?id=example&appVersion=115'),
    ('/user-media/addons/1/file.xpi?filehash=sha256%3Aabc&token=private',
     '/user-media/addons/1/file.xpi?filehash=sha256%3Aabc'),
    ('/api/v3/accounts/authenticate/?code=private&state=private',
     '/api/v3/accounts/authenticate/'),
    ('/en-US/thunderbird/users/unsubscribe/private/private/notice',
     '/en-US/thunderbird/users/unsubscribe/[redacted]'),
])
def test_access_log_fields(target, expected):
    record = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, '',
                               ('client', 'GET', target, '1.1', 200), None)
    assert filter_access_log(record)
    assert record.args == ('client', 'GET', expected, '1.1', 200)
