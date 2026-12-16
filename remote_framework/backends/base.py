from __future__ import annotations

import builtins
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from remote_framework.backends.exceptions import ConfigurationError
from remote_framework.config import SETTINGS
from remote_framework.exceptions import RemoteAPIError

if TYPE_CHECKING:
    from typing import Protocol

    class SettingsReader(Protocol):
        """What a backend and an auth method read settings from.

        ``RemoteSettings``, the lazy global ``SETTINGS`` and one service's
        ``ServiceSettings`` all qualify; they share no base class.
        """

        def get_value(self, setting_name: str, /, default: Any = None) -> Any: ...


class BaseBackend(ABC):
    """Abstract base class for all RemoteModel backends."""

    def __init__(self, config: SettingsReader | None = None, timeout: float | None = None,
                 max_retries: int | None = None, **kwargs: Any) -> None:
        # Use injected config or global SETTINGS object
        self.config: SettingsReader = config if config is not None else SETTINGS

        # Resolve core configuration values
        self.timeout = self._get_config_value(
            'REMOTE_MODEL_TIMEOUT', timeout)
        self.max_retries = self._get_config_value(
            'REMOTE_MODEL_MAX_RETRIES', max_retries)
        self._session: Any = None

    def _get_config_value(self, setting_name: str, provided_value: Any = None,
                          default: Any = None) -> Any:
        """
        Retrieves config value: 1. provided value, 2. self.config (global/injected).
        """
        if provided_value is not None:
            return provided_value

        # Use the config object's safe getter
        return self.config.get_value(setting_name, default=default)

    def _setup_backend(self, **kwargs: Any) -> None:
        """Hook for backend-specific initialization."""
        pass

    # --- CORE CRUD (ABSTRACT) ---

    @abstractmethod
    def list(self, model: type[Any], filters: Mapping[str, Any] | None = None,
             limit: int | None = None, offset: int | None = None,
             ordering: Sequence[str] | None = None) -> dict[str, Any]:
        """Retrieve a list of remote objects."""
        pass

    @abstractmethod
    def get(self, model: type[Any], remote_id: Any) -> Any:
        """Retrieve a single remote object by ID."""
        pass

    @abstractmethod
    def create(self, model: type[Any], data: Mapping[str, Any]) -> Any:
        """Create a new remote object (POST)."""
        pass

    @abstractmethod
    def update(self, model: type[Any], remote_id: Any, data: Mapping[str, Any]) -> Any:
        """Update a remote object (PUT/full replacement)."""
        pass

    # PATCH is optional for partial updates.
    def patch(self, model: type[Any], remote_id: Any, data: Mapping[str, Any]) -> Any:
        """Partially update a remote object (PATCH)."""
        # Default to full update if PATCH is not implemented
        return self.update(model, remote_id, data)

    @abstractmethod
    def delete(self, model: type[Any], remote_id: Any) -> Any:
        """Delete a remote object."""
        pass

    # --- BULK OPERATIONS ---

    def bulk_create(self, model: type[Any],
                    objects_data: Iterable[Mapping[str, Any]]) -> builtins.list[Any]:
        """Create multiple objects (default: sequential create)."""
        return [self.create(model, data) for data in objects_data]

    def bulk_update(self, model: type[Any],
                    objects_data: Iterable[Mapping[str, Any]]) -> builtins.list[Any]:
        """Update multiple objects (default: sequential update)."""
        results: list[Any] = []
        for data in objects_data:
            remote_id = data.get('remote_id')
            if not remote_id:
                raise ValueError("remote_id required for bulk_update")
            results.append(self.update(model, remote_id, data))
        return results

    # --- QUERY OPERATIONS ---

    def count(self, model: type[Any], filters: Mapping[str, Any] | None = None) -> int:
        """Return total count (default: list all and count)."""
        return len(self.list(model, filters=filters))

    def exists(self, model: type[Any], remote_id: Any) -> bool:
        """Check if an object exists by ID."""
        try:
            self.get(model, remote_id)
            return True
        except RemoteAPIError as e:
            if getattr(e, 'status_code', 0) == 404:
                return False
            raise

    # --- UTILITY METHODS ---

    def _handle_response(self, response: Any, operation: str) -> Any:
        """Hook to process raw API response and handle errors."""
        pass

    def _validate_model_config(self, model: type[Any]) -> None:
        """Ensure the model has required remote configuration."""
        if not hasattr(model, 'get_remote_endpoint'):
            raise ConfigurationError(
                f"Model {model.__name__} must implement get_remote_endpoint()"
            )
