"""
Minimal Django settings for running remote_framework tests in isolation.
"""
from tests.databases import django_database

SECRET_KEY = 'test-secret-key-for-remote-framework'

INSTALLED_APPS = [
    'django.contrib.contenttypes',
    'django.contrib.auth',
    # A real table for the server generated from a contract to serve.
    'tests.serverapp',
]

# SQLite in memory, or the PostgreSQL that REMOTE_TEST_POSTGRES_URL names.
DATABASES = {'default': django_database()}

# Remote framework settings for tests.
# The 'dev' profile is the honest way to say "this is not production": it
# allows plain HTTP and loopback instead of switching individual protections
# off. Cloud metadata endpoints stay blocked even here.
REMOTE_MODEL_SECURITY_PROFILE = 'dev'
REMOTE_MODEL_BASE_URL = 'http://testserver/api/v1'
REMOTE_MODEL_TIMEOUT = 5
REMOTE_MODEL_MAX_RETRIES = 1
# No real sleeping in tests; the backoff itself is tested directly.
REMOTE_MODEL_RETRY_BACKOFF = 0
REMOTE_MODEL_AUTH_METHOD = 'none'
REMOTE_MODEL_ALLOWED_HOSTS = None

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
