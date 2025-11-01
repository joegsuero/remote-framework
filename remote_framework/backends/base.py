from abc import ABC, abstractmethod

from remote_framework.backends.exceptions import ConfigurationError
from ..exceptions import RemoteAPIError


from abc import ABC, abstractmethod

from remote_framework.backends.exceptions import ConfigurationError
from remote_framework.exceptions import RemoteAPIError
from remote_framework.config import SETTINGS, RemoteSettings


class BaseBackend(ABC):
    """Abstract base class for all RemoteModel backends."""

    def __init__(self, config=None, timeout=None, max_retries=None, **kwargs):
        # Use injected config or global SETTINGS object
        self.config: RemoteSettings = config if config is not None else SETTINGS

        # Resolve core configuration values
        self.timeout = self._get_config_value(
            'REMOTE_MODEL_TIMEOUT', timeout)
        self.max_retries = self._get_config_value(
            'REMOTE_MODEL_MAX_RETRIES', max_retries)
        self._session = None
        self._setup_backend(**kwargs)

    def _get_config_value(self, setting_name, provided_value):
        """
        Retrieves config value: 1. provided value, 2. self.config (global/injected).
        """
        if provided_value is not None:
            return provided_value

        # Use the config object's safe getter
        return self.config.get_value(setting_name)

    def _setup_backend(self, **kwargs):
        """Hook for backend-specific initialization."""
        pass

    # --- CORE CRUD (ABSTRACT) ---

    @abstractmethod
    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        """Retrieve a list of remote objects."""
        pass

    @abstractmethod
    def get(self, model, remote_id):
        """Retrieve a single remote object by ID."""
        pass

    @abstractmethod
    def create(self, model, data):
        """Create a new remote object (POST)."""
        pass

    @abstractmethod
    def update(self, model, remote_id, data):
        """Update a remote object (PUT/full replacement)."""
        pass

    # PATCH is optional for partial updates.
    def patch(self, model, remote_id, data):
        """Partially update a remote object (PATCH)."""
        # Default to full update if PATCH is not implemented
        return self.update(model, remote_id, data)

    @abstractmethod
    def delete(self, model, remote_id):
        """Delete a remote object."""
        pass

    # --- BULK OPERATIONS ---

    def bulk_create(self, model, objects_data):
        """Create multiple objects (default: sequential create)."""
        return [self.create(model, data) for data in objects_data]

    def bulk_update(self, model, objects_data):
        """Update multiple objects (default: sequential update)."""
        results = []
        for data in objects_data:
            remote_id = data.get('remote_id')
            if not remote_id:
                raise ValueError("remote_id required for bulk_update")
            results.append(self.update(model, remote_id, data))
        return results

    # --- QUERY OPERATIONS ---

    def count(self, model, filters=None):
        """Return total count (default: list all and count)."""
        return len(self.list(model, filters=filters))

    def exists(self, model, remote_id):
        """Check if an object exists by ID."""
        try:
            self.get(model, remote_id)
            return True
        except RemoteAPIError as e:
            if getattr(e, 'status_code', 0) == 404:
                return False
            raise

    # --- UTILITY METHODS ---

    def _handle_response(self, response, operation):
        """Hook to process raw API response and handle errors."""
        pass

    def _validate_model_config(self, model):
        """Ensure the model has required remote configuration."""
        if not hasattr(model, 'get_remote_endpoint'):
            raise ConfigurationError(
                f"Model {model.__name__} must implement get_remote_endpoint()"
            )
