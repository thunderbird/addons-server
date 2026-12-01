import os
import site

from services.wsgi.asgi import adapt_wsgi

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings_local")

wsgidir = os.path.dirname(__file__)
for path in ['../',
             '../..',
             '../../..',
             '../../apps']:
    site.addsitedir(os.path.abspath(os.path.join(wsgidir, path)))

from update import application  # noqa

asgi_application = adapt_wsgi(application)
