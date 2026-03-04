"""
Minimal Django settings for running remote_framework tests in isolation.
"""

SECRET_KEY = 'test-secret-key-for-remote-framework'

INSTALLED_APPS = [
    'django.contrib.contenttypes',
    'django.contrib.auth',
]

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': ':memory:',
    }
}

# Remote framework settings for tests (HTTPS disabled for testing)
REMOTE_MODEL_BASE_URL = 'http://testserver/api/v1'
REMOTE_MODEL_TIMEOUT = 5
REMOTE_MODEL_MAX_RETRIES = 1
REMOTE_MODEL_AUTH_METHOD = 'none'
REMOTE_MODEL_REQUIRE_HTTPS = False
REMOTE_MODEL_ALLOWED_HOSTS = None

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
