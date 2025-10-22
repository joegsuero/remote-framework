from abc import ABC, abstractmethod
from django.conf import settings

from remote_framework.backends.exceptions import ConfigurationError
from ..exceptions import RemoteAPIError


class BaseBackend(ABC):
    """Abstract base class for all RemoteModel backends."""

    def __init__(self, timeout=None, max_retries=None, **kwargs):
        self.timeout = self._get_config_value(
            'REMOTE_MODEL_TIMEOUT', timeout, 30)
        self.max_retries = self._get_config_value(
            'REMOTE_MODEL_MAX_RETRIES', max_retries, 3)
        self._session = None
        self._setup_backend(**kwargs)

    # Intialization methods
    def _get_config_value(self, setting_name, provided_value, default):
        if provided_value is not None:
            return provided_value
        return getattr(settings, setting_name, default)

    def _setup_backend(self, **kwargs):
        pass

    # Core CRUD operations (abstract)
    @abstractmethod
    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        pass

    @abstractmethod
    def get(self, model, remote_id):
        pass

    @abstractmethod
    def create(self, model, data):
        pass

    @abstractmethod
    def update(self, model, remote_id, data):
        pass

    @abstractmethod
    def delete(self, model, remote_id):
        pass

    # Bulk operations
    def bulk_create(self, model, objects_data):
        return [self.create(model, data) for data in objects_data]

    def bulk_update(self, model, objects_data):
        results = []
        for data in objects_data:
            if 'remote_id' not in data:
                raise ValueError("remote_id required for bulk_update")
            results.append(self.update(model, data['remote_id'], data))
        return results

    # Query operations
    def count(self, model, filters=None):
        return len(self.list(model, filters=filters))

    def exists(self, model, remote_id):
        try:
            self.get(model, remote_id)
            return True
        except RemoteAPIError as e:
            if e.status_code == 404:
                return False
            raise

    # Utility methods
    def _handle_response(self, response, operation):
        pass

    def _validate_model_config(self, model):
        if not hasattr(model, 'get_remote_endpoint'):
            raise ConfigurationError(
                f"Model {model.__name__} must implement get_remote_endpoint()"
            )
