"""WSGI entry point: ``gunicorn catalog_site.wsgi``."""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'catalog_site.settings')

from shop_tracing import start_tracing  # noqa: E402

start_tracing('catalog')
application = get_wsgi_application()
