from django.db import models
from .query import RemoteQuerySet
from .backends import get_backend
from .exceptions import RemoteConnectionError


class RemoteManager(models.Manager):
    """Manager using RemoteQuerySet and handling cached backend instance."""

    def _initialize_backend(self):
        """Creates and returns the backend instance."""
        try:
            # Fetch config from the model class
            Model = self.model
            auth_method = getattr(Model, 'remote_auth_method', None)
            auth_config = getattr(Model, 'remote_auth_config', {})
            timeout = getattr(Model, 'remote_timeout', None)
            max_retries = getattr(Model, 'remote_max_retries', None)

            # Assuming 'http' is the default backend type
            backend_class = get_backend('http')

            return backend_class(
                auth_method=auth_method,
                auth_config=auth_config,
                timeout=timeout,
                max_retries=max_retries
            )
        except Exception as e:
            raise RemoteConnectionError(f"Failed to initialize backend: {e}")

    def get_backend(self):
        """Returns the backend instance (creates and caches on first call)."""
        if not hasattr(self, '_cached_backend'):
            self._cached_backend = self._initialize_backend()
        return self._cached_backend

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
