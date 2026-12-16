"""Backend registry.

Two entry points, deliberately separate:

- :func:`get_backend_class` resolves a name to a class and never instantiates.
- :func:`build_backend` resolves the name *and* builds a configured instance.

Conflating the two is what broke ``Model.objects`` before: callers received an
instance from the factory and then called it as if it were a class.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from ..config import SETTINGS
from .exceptions import BackendError
from .http import HttpBackend

if TYPE_CHECKING:
    from .base import BaseBackend

#: Registry mapping a backend name to either a class or a dotted import path.
_BACKENDS: dict[str, type[BaseBackend] | str] = {
    'http': HttpBackend,
    # 'protobuf' was a stub that could never work under a REST-shaped
    # RemoteModel; gRPC is the generated client's GrpcBackend (ADR-025).
}

DEFAULT_BACKEND = 'http'


def _resolve_backend_name(backend_name: str | None = None) -> str:
    if backend_name is None:
        backend_name = SETTINGS.get_value(
            'REMOTE_MODEL_BACKEND', DEFAULT_BACKEND) or DEFAULT_BACKEND
    return backend_name


def get_backend_class(backend_name: str | None = None) -> type[BaseBackend]:
    """Return the backend *class* registered under ``backend_name``.

    Does not instantiate anything. Use :func:`build_backend` for that.
    """
    backend_name = _resolve_backend_name(backend_name)

    if backend_name not in _BACKENDS:
        raise BackendError(
            f"Backend '{backend_name}' is not available. "
            f"Available backends: {list(_BACKENDS.keys())}"
        )

    backend_class = _BACKENDS[backend_name]

    if isinstance(backend_class, str):
        module_path, class_name = backend_class.rsplit('.', 1)
        try:
            module = importlib.import_module(module_path)
            backend_class = getattr(module, class_name)
        except (ImportError, AttributeError) as e:
            raise BackendError(
                f"Could not import backend '{backend_name}' "
                f"from '{_BACKENDS[backend_name]}': {e}"
            ) from e
        # Cache the resolved class so the import happens only once.
        _BACKENDS[backend_name] = backend_class

    return backend_class


def build_backend(backend_name: str | None = None, **kwargs: Any) -> BaseBackend:
    """Resolve ``backend_name`` and return a configured backend *instance*."""
    backend_class = get_backend_class(backend_name)
    try:
        return backend_class(**kwargs)
    except BackendError:
        raise
    except Exception as e:
        raise BackendError(
            f"Error initializing backend "
            f"'{_resolve_backend_name(backend_name)}': {e}"
        ) from e


def get_backend(backend_name: str | None = None, **kwargs: Any) -> BaseBackend:
    """Deprecated alias for :func:`build_backend`.

    Kept so existing code keeps working; new code should say which of the two
    operations it wants.
    """
    return build_backend(backend_name, **kwargs)


def register_backend(name: str, backend: type[BaseBackend] | str) -> None:
    """Register a custom backend by class or by dotted import path."""
    _BACKENDS[name] = backend


def get_available_backends() -> list[str]:
    """List the registered backend names."""
    return list(_BACKENDS.keys())
