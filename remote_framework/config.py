import typing as t


class RemoteSettings:
    """Basic configuration container. Defines setting names and agnostic defaults."""

    REMOTE_MODEL_TIMEOUT: int = 30
    REMOTE_MODEL_MAX_RETRIES: int = 3
    REMOTE_MODEL_BASE_URL: str = ''
    REMOTE_MODEL_AUTH_METHOD: str = 'none'
    REMOTE_MODEL_REQUIRE_HTTPS: bool = True
    REMOTE_MODEL_ALLOWED_HOSTS: list = None  # None = all hosts allowed

    def __init__(self, **kwargs):
        """Allows overriding default values upon instantiation."""
        for key, value in kwargs.items():
            if hasattr(self, key):
                setattr(self, key, value)
            # else: silently ignore unknown keys

    def get_value(self, setting_name: str, default: t.Any = None) -> t.Any:
        """Safe method to retrieve a configuration value."""
        if hasattr(self, setting_name):
            return getattr(self, setting_name)
        return default


AGNOSTIC_SETTINGS = RemoteSettings()


def _load_django_settings() -> RemoteSettings:
    """
    Safely attempts to load settings from django.conf.settings.
    Returns agnostic config if Django is not installed or configured.
    """
    try:
        from django.conf import settings as django_settings

        # Check if Django settings have been initialized
        if not getattr(django_settings, 'configured', False):
            return AGNOSTIC_SETTINGS

        django_config = RemoteSettings()

        # Load known settings from Django or fallback to default
        for name in dir(AGNOSTIC_SETTINGS):
            if name.isupper():

                default_value = getattr(AGNOSTIC_SETTINGS, name)

                # Prioritize Django setting, then RemoteSettings default
                value = getattr(django_settings, name, default_value)
                setattr(django_config, name, value)

        return django_config

    except (ImportError, RuntimeError, EnvironmentError):
        # ImportError: Django is not installed/accessible.
        # RuntimeError: Django settings not configured.
        return AGNOSTIC_SETTINGS


# The global configuration object used throughout the library
SETTINGS = _load_django_settings()
