from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

try:
    from django.db import models
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.manager is the Django adapter, and Django is not "
        "installed. Install the django extra: "
        "pip install 'remote-framework[django]'. The HTTP client, the "
        "contract and the CLI work without it.") from error

from .backends import build_backend
from .backends.exceptions import BackendError, ConfigurationError
from .config import SETTINGS, service_settings
from .context import current_context
from .exceptions import RemoteConnectionError
from .query import RemoteQuerySet

if TYPE_CHECKING:
    from .backends.base import BaseBackend

#: How many differently-configured backends one model keeps alive at once.
#: Each holds a `requests.Session` and its connection pool, so this is a real
#: resource, not just a dict.
DEFAULT_BACKEND_CACHE_SIZE = 32

#: Model attributes that override the global backend configuration.
_MODEL_BACKEND_CONFIG = (
    ('remote_auth_method', 'auth_method'),
    ('remote_auth_config', 'auth_config'),
    ('remote_timeout', 'timeout'),
    ('remote_max_retries', 'max_retries'),
    ('remote_base_url', 'base_url'),
)


def build_backend_for_model(model: Any,
                            overrides: Mapping[str, Any] | None = None) -> BaseBackend:
    """Build a backend instance configured from ``model``'s remote attributes.

    Precedence, narrowest first: the current request context's ``backend``
    overrides, then the model's ``remote_*`` attributes, then the
    ``REMOTE_SERVICES`` section named by ``remote_service``, then the global
    settings. The context wins because it is the only one that knows which
    tenant is being served right now.

    Per-model ``remote_backend`` wins over the service's ``backend`` and the
    ``REMOTE_MODEL_BACKEND`` setting, which in turn win over ``http``.
    """
    kwargs: dict[str, Any] = {}
    service = getattr(model, 'remote_service', None)
    config = service_settings(service) if service else None
    if config is not None:
        kwargs['config'] = config
    for model_attr, backend_kwarg in _MODEL_BACKEND_CONFIG:
        value = getattr(model, model_attr, None)
        if value is not None:
            kwargs[backend_kwarg] = value
    kwargs.update(overrides or {})

    backend_name = getattr(model, 'remote_backend', None)
    if backend_name is None and config is not None:
        # The transport first, as client() chooses it: a gRPC section means
        # gRPC whatever backend class the settings name for HTTP.
        from .client import transport_of
        if transport_of(config) == 'grpc':
            contract = getattr(model, 'remote_contract', None)
            if contract is None:
                raise ConfigurationError(
                    f"{model.__name__} is a RemoteModel written by hand, which speaks "
                    f"HTTP, and REMOTE_SERVICES[{service!r}] says gRPC. Declare it with "
                    f"contract= to use the service's transport, or give it "
                    f"an HTTP section of its own with remote_service")
            from .backends.grpc_backend import GrpcBackend
            return _telling(model, GrpcBackend(
                contract, lock=config.get_value('REMOTE_MODEL_PROTOBUF_LOCK'), **kwargs))
        backend_name = config.get_value('REMOTE_MODEL_BACKEND')
    return _telling(model, build_backend(backend_name, **kwargs))


def _telling(model: Any, backend: Any) -> Any:
    """``backend``, which tells the service what deprecated fields its records are
    read for, if the model has a contract that says which those are."""
    contract = getattr(model, 'remote_contract', None)
    if contract is not None and getattr(backend, 'tells_reads_of', True) is None:
        from .contract import contract_of
        from .usage import tells_reads_of
        backend.tells_reads_of = tells_reads_of(contract_of(contract))
    return backend


class RemoteManager(models.Manager):
    """Manager using RemoteQuerySet, holding backends keyed by request context.

    Django instantiates a manager once per model per process, so a single
    cached backend is shared by every thread and every request. That is right
    when configuration is global -- one connection pool, reused -- and wrong
    the moment it varies per request, because then one tenant's token goes out
    on another tenant's request.

    The cache is therefore keyed by what the current context says about backend
    construction. With no overrides in play the key is constant and this is the
    single cached backend it always was.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._backends: OrderedDict[str, BaseBackend] = OrderedDict()
        self._backends_lock = threading.Lock()
        self._backend_override: BaseBackend | None = None

    def __copy__(self) -> RemoteManager:
        """A copy with its own backend cache.

        Django gives every model that inherits ``objects`` from the abstract
        ``RemoteModel`` a ``copy.copy`` of this manager. A plain shallow copy
        shares ``_backends``, so every remote model in the process shared one
        cache under one key: the first model to build a backend handed it to
        all the others, with its ``remote_auth_config`` -- its token -- and its
        timeouts.
        """
        clone = self.__class__.__new__(self.__class__)
        clone.__dict__.update(self.__dict__)
        clone._backends = OrderedDict()
        clone._backends_lock = threading.Lock()
        return clone

    def _initialize_backend(self, overrides: Mapping[str, Any] | None = None) -> BaseBackend:
        """Creates and returns the backend instance."""
        try:
            return build_backend_for_model(self.model, overrides)
        except BackendError as e:
            raise RemoteConnectionError(
                f"Failed to initialize backend for {self.model.__name__}: {e}"
            ) from e

    @property
    def _cache_size(self) -> int:
        return SETTINGS.get_value('REMOTE_MODEL_BACKEND_CACHE_SIZE',
                                  DEFAULT_BACKEND_CACHE_SIZE)

    def set_backend(self, backend: BaseBackend | None) -> None:
        """Use ``backend`` for every context, ignoring the cache.

        The supported way to inject a double, such as a
        :class:`~remote_framework.testing.MockBackend`. Pass ``None`` to go
        back to building normally.
        """
        self._backend_override = backend

    def get_backend(self) -> BaseBackend:
        """The backend for the current context, built and cached on first use."""
        if self._backend_override is not None:
            return self._backend_override

        context = current_context()
        key = context.backend_key()

        with self._backends_lock:
            backend = self._backends.get(key)
            if backend is not None:
                self._backends.move_to_end(key)
                return backend

        # Built outside the lock: constructing a backend can do real work
        # (an auth handshake), and holding the lock through it would serialise
        # every thread in the process behind one slow tenant.
        backend = self._initialize_backend(dict(context.backend))

        with self._backends_lock:
            existing = self._backends.setdefault(key, backend)
            self._backends.move_to_end(key)
            while len(self._backends) > self._cache_size:
                # Least recently used. The evicted backend's session closes
                # when the last reference to it goes.
                self._backends.popitem(last=False)
            return existing

    def reset_backend(self) -> None:
        """Drop every cached backend and any override, so the next call rebuilds.

        Needed whenever configuration changes at runtime -- notably in tests.
        """
        self._backend_override = None
        with self._backends_lock:
            self._backends.clear()

    def get_queryset(self) -> RemoteQuerySet:
        """Django hook to get the base QuerySet instance.

        A model declared with ``contract=`` gets the generated client's
        queryset, which refuses what the contract does not declare before
        the request.
        """
        backend = self.get_backend()
        if getattr(self.model, 'resource', None) is not None:
            from .client import ContractQuerySet
            return ContractQuerySet(self.model, backend=backend)
        return RemoteQuerySet(self.model, backend=backend)

    def create(self, **kwargs: Any) -> Any:
        """Convenience method for 'objects.create()'."""
        return self.get_queryset().create(**kwargs)

    def raw(self, url: str, method: str = 'GET', **kwargs: Any) -> Any:
        """Perform a raw API call to a specific URL."""
        # Every backend implements request(); BaseBackend does not declare it.
        backend: Any = self.get_backend()
        return backend.request(method, url, **kwargs)
