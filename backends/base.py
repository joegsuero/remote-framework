from abc import ABC, abstractmethod
from django.conf import settings

from remote_framework.backends.exceptions import ConfigurationError
from ..exceptions import RemoteAPIError, RemoteConnectionError


class BaseBackend(ABC):
    """
    Clase base abstracta para todos los backends de RemoteModel
    """

    def __init__(self, timeout=None, max_retries=None):
        self.timeout = timeout or getattr(settings, 'REMOTE_MODEL_TIMEOUT', 30)
        self.max_retries = max_retries or getattr(
            settings, 'REMOTE_MODEL_MAX_RETRIES', 3)
        self._session = None

    @abstractmethod
    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        """
        Listar recursos con filtros, paginación y ordenamiento
        """
        pass

    @abstractmethod
    def get(self, model, remote_id):
        """
        Obtener un recurso específico por ID
        """
        pass

    @abstractmethod
    def create(self, model, data):
        """
        Crear un nuevo recurso
        """
        pass

    @abstractmethod
    def update(self, model, remote_id, data):
        """
        Actualizar un recurso existente
        """
        pass

    @abstractmethod
    def delete(self, model, remote_id):
        """
        Eliminar un recurso
        """
        pass

    def bulk_create(self, model, objects_data):
        """
        Crear múltiples recursos (opcional, implementación por defecto)
        """
        return [self.create(model, data) for data in objects_data]

    def bulk_update(self, model, objects_data):
        """
        Actualizar múltiples recursos (opcional)
        """
        results = []
        for data in objects_data:
            if 'remote_id' not in data:
                raise ValueError("Se requiere remote_id para bulk_update")
            results.append(self.update(model, data['remote_id'], data))
        return results

    def count(self, model, filters=None):
        """
        Contar recursos (puede ser optimizado por cada backend)
        """
        return len(self.list(model, filters=filters))

    def exists(self, model, remote_id):
        """
        Verificar si un recurso existe
        """
        try:
            self.get(model, remote_id)
            return True
        except RemoteAPIError as e:
            if e.status_code == 404:
                return False
            raise

    def _handle_response(self, response, operation):
        """
        Método helper para manejar respuestas (común para HTTP/gRPC)
        """
        # Este método será implementado de forma específica por cada backend
        pass

    def _validate_model_config(self, model):
        """
        Validar que el modelo tenga la configuración necesaria
        """
        if not hasattr(model._meta, 'remote_endpoint'):
            raise ConfigurationError(
                f"El modelo {model.__name__} debe tener configurado 'remote_endpoint' "
                f"en su clase Meta"
            )
