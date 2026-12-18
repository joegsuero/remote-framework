"""ASGI entry point: ``uvicorn catalog_site.asgi:application``."""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'catalog_site.settings')

from shop_tracing import start_tracing  # noqa: E402

start_tracing('catalog')
application = get_asgi_application()
