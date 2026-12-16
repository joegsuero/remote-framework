from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, overload

from ...config import SETTINGS
from ...secret import reveal

if TYPE_CHECKING:
    from ..base import SettingsReader


class Credential:
    """An attribute that keeps what it was given -- a secret reference, often --
    and resolves it on every read.

    Read once and kept, a rotated token or password reached the backend only
    with a restart, while the signing key beside it rotated live. A reference
    resolves through its own cache (its ``ttl``), so a read costs a lookup and
    a rotation lands within one ``ttl``. A plain value is returned as it is.
    """

    slot: str

    def __set_name__(self, owner: type[Any], name: str) -> None:
        self.slot = f'_credential_{name}'

    @overload
    def __get__(self, instance: None, owner: type[Any] | None = None) -> Credential: ...

    @overload
    def __get__(self, instance: object, owner: type[Any] | None = None) -> Any: ...

    def __get__(self, instance: object, owner: type[Any] | None = None) -> Any:
        if instance is None:
            return self
        return reveal(instance.__dict__.get(self.slot))

    def __set__(self, instance: Any, value: Any) -> None:
        instance.__dict__[self.slot] = value


def raw_setting(settings: SettingsReader, name: str, default: Any = None) -> Any:
    """A setting as written, a reference left unresolved, for a :class:`Credential`."""
    get_raw = getattr(settings, 'get_raw', None)
    if get_raw is None:
        return settings.get_value(name, default)
    return get_raw(name, default)


class BaseAuth(ABC):
    """
    Clase base abstracta para todos los métodos de autenticación
    """

    def __init__(self, settings: SettingsReader | None = None, **kwargs: Any) -> None:
        #: Where a credential not given in ``auth_config`` is read from: the
        #: settings of the service this backend talks to (see
        #: ``config.service_settings``), not necessarily the process-wide
        #: ones. Reading the global ``SETTINGS`` here is how one service's
        #: token would end up on requests to another.
        self.settings: SettingsReader = settings if settings is not None else SETTINGS
        self.config: dict[str, Any] = kwargs

    def check_credentials(self) -> None:
        """Read every :class:`Credential` once, so that a reference that cannot be
        read fails while the backend is built -- at startup, naming it -- and
        not on the first request."""
        for cls in type(self).__mro__:
            for name, value in vars(cls).items():
                if isinstance(value, Credential):
                    getattr(self, name)

    @abstractmethod
    def get_headers(self) -> dict[str, str]:
        """
        Retornar headers de autenticación para la petición
        """
        pass

    @abstractmethod
    def authenticate_request(self, request_kwargs: dict[str, Any]) -> None:
        """
        Autenticar una petición (modificar request_kwargs)
        """
        pass

    def refresh_auth(self) -> object:
        """
        Refrescar credenciales (para tokens expirables)
        """
        pass

    def is_expired(self) -> bool:
        """
        Verificar si la autenticación ha expirado
        """
        return False

    def get_session(self) -> Any:
        """
        Obtener sesión configurada (para métodos que usan sesión)
        """
        return None


class NoAuth(BaseAuth):
    """
    Sin autenticación (por defecto)
    """

    def get_headers(self) -> dict[str, str]:
        return {}

    def authenticate_request(self, request_kwargs: dict[str, Any]) -> None:
        # No hacer nada
        pass
