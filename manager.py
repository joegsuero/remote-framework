from django.db import models
from .query import RemoteQuerySet
from .backends import get_backend
from .exceptions import RemoteConnectionError


class RemoteManager(models.Manager):
    """
    Manager que utiliza RemoteQuerySet y gestiona
    la instancia del backend cacheada.
    """

    def _initialize_backend(self):
        """
        Crea la instancia del backend.
        Esta lógica se ha movido desde el RemoteQuerySet.
        """
        # self.model es inyectado por Django
        try:
            auth_method = getattr(self.model, 'remote_auth_method', None)
            auth_config = getattr(self.model, 'remote_auth_config', {})
            timeout = getattr(self.model, 'remote_timeout', None)
            max_retries = getattr(self.model, 'remote_max_retries', None)

            # Asumimos 'http' por ahora, como en tu QuerySet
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
        """
        Devuelve la instancia del backend, creándola y cacheándola
        la primera vez que se llama.

        ¡Este método no ejecuta ninguna llamada de red!
        """
        # Usamos _cached_backend para almacenar la instancia.
        # 'hasattr' es una forma segura de comprobarlo en el ciclo de vida de Django.
        if not hasattr(self, '_cached_backend'):
            self._cached_backend = self._initialize_backend()
        return self._cached_backend

    def get_queryset(self):
        """
        Este es el "gancho" principal. Django llama a esto
        para obtener la instancia base del QuerySet.
        """
        # 1. Obtenemos el backend (cacheado o nuevo)
        backend = self.get_backend()

        # 2. Inyectamos el backend en el nuevo QuerySet
        return RemoteQuerySet(self.model, backend=backend)

    def create(self, **kwargs):
        """
        Método de conveniencia para 'objects.create()'.
        """
        return self.get_queryset().create(**kwargs)
