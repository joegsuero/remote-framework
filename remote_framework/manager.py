from django.db import models

from .backends import build_backend
from .backends.exceptions import BackendError
from .exceptions import RemoteConnectionError
from .query import RemoteQuerySet

#: Model attributes that override the global backend configuration.
_MODEL_BACKEND_CONFIG = (
    ('remote_auth_method', 'auth_method'),
    ('remote_auth_config', 'auth_config'),
    ('remote_timeout', 'timeout'),
    ('remote_max_retries', 'max_retries'),
    ('remote_base_url', 'base_url'),
)


def build_backend_for_model(model):
    """Build a backend instance configured from ``model``'s remote attributes.

    Per-model ``remote_backend`` wins over the ``REMOTE_MODEL_BACKEND`` setting,
    which in turn wins over the ``http`` default.
    """
    kwargs = {}
    for model_attr, backend_kwarg in _MODEL_BACKEND_CONFIG:
        value = getattr(model, model_attr, None)
        if value is not None:
            kwargs[backend_kwarg] = value

    backend_name = getattr(model, 'remote_backend', None)
    return build_backend(backend_name, **kwargs)


class RemoteManager(models.Manager):
    """Manager using RemoteQuerySet and handling cached backend instance."""

    def _initialize_backend(self):
        """Creates and returns the backend instance."""
        try:
            return build_backend_for_model(self.model)
        except BackendError as e:
            raise RemoteConnectionError(
                f"Failed to initialize backend for {self.model.__name__}: {e}"
            ) from e

    def get_backend(self):
        """Returns the backend instance (creates and caches on first call)."""
        if not hasattr(self, '_cached_backend'):
            self._cached_backend = self._initialize_backend()
        return self._cached_backend

    def reset_backend(self):
        """Drop the cached backend so the next call rebuilds it.

        Needed whenever configuration changes at runtime -- notably in tests.
        """
        if hasattr(self, '_cached_backend'):
            del self._cached_backend

    def get_queryset(self):
        """Django hook to get the base QuerySet instance."""
        backend = self.get_backend()
        return RemoteQuerySet(self.model, backend=backend)

    def create(self, **kwargs):
        """Convenience method for 'objects.create()'."""
        return self.get_queryset().create(**kwargs)

    def raw(self, url, method='GET', **kwargs):
        """Perform a raw API call to a specific URL."""
        return self.get_backend().request(method, url, **kwargs)
