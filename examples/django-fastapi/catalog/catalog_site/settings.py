"""Settings of the catalog service: a Django project that serves the catalog
contract and calls the orders service."""

import os
from pathlib import Path

from remote_framework.django import load_settings

BASE_DIR = Path(__file__).resolve().parent.parent

# An example's key: set DJANGO_SECRET_KEY anywhere that is not a laptop.
SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY', 'example-only-not-a-secret')
DEBUG = os.environ.get('DJANGO_DEBUG') == '1'
ALLOWED_HOSTS = os.environ.get('DJANGO_ALLOWED_HOSTS', 'catalog,localhost,127.0.0.1').split(',')

INSTALLED_APPS = [
    'django.contrib.contenttypes',
    'django.contrib.auth',
    'rest_framework',
    'products',
]

MIDDLEWARE = [
    # Outermost, because it reads the body to check the signature. The key id
    # that signed is the request's caller, which the contract's callers= is
    # checked against.
    'remote_framework.middleware.RemoteSignatureMiddleware',
    # Adopts the caller's correlation id and trace, so the call this service
    # makes to orders while serving the request continues them.
    'remote_framework.middleware.RemoteContextMiddleware',
    # Runs the request under what is left of the caller's deadline.
    'remote_framework.middleware.RemoteDeadlineMiddleware',
    'django.middleware.common.CommonMiddleware',
]

ROOT_URLCONF = 'catalog_site.urls'
ASGI_APPLICATION = 'catalog_site.asgi.application'
WSGI_APPLICATION = 'catalog_site.wsgi.application'

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': os.environ.get('CATALOG_DATABASE', BASE_DIR / 'catalog.sqlite3'),
    }
}
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
USE_TZ = True

# The contract's routes are authenticated by the signature middleware, which
# leaves the caller on the request; DRF adds nothing on top of it here.
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [],
    'DEFAULT_PERMISSION_CLASSES': [],
    'UNAUTHENTICATED_USER': None,
}

# The library's settings, from the committed file and then the environment.
load_settings(BASE_DIR / 'remote.toml', globals(), from_env=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {'redact': {'()': 'remote_framework.logging.RedactingFilter'}},
    'handlers': {'console': {'class': 'logging.StreamHandler', 'filters': ['redact']}},
    'root': {'handlers': ['console'], 'level': 'INFO'},
}
