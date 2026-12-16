from abc import ABC, abstractmethod

from ...config import SETTINGS
from ...secret import reveal


class Credential:
    """An attribute that keeps what it was given -- a secret reference, often --
    and resolves it on every read.

    Read once and kept, a rotated token or password reached the backend only
    with a restart, while the signing key beside it rotated live. A reference
    resolves through its own cache (its ``ttl``), so a read costs a lookup and
    a rotation lands within one ``ttl``. A plain value is returned as it is.
    """

    def __set_name__(self, owner, name):
        self.slot = f'_credential_{name}'

    def __get__(self, instance, owner=None):
        if instance is None:
            return self
        return reveal(instance.__dict__.get(self.slot))

    def __set__(self, instance, value):
        instance.__dict__[self.slot] = value


def raw_setting(settings, name, default=None):
    """A setting as written, a reference left unresolved, for a :class:`Credential`."""
    get_raw = getattr(settings, 'get_raw', None)
    if get_raw is None:
        return settings.get_value(name, default)
    return get_raw(name, default)


class BaseAuth(ABC):
    """
    Clase base abstracta para todos los métodos de autenticación
    """

    def __init__(self, settings=None, **kwargs):
        #: Where a credential not given in ``auth_config`` is read from: the
        #: settings of the service this backend talks to (see
        #: ``config.service_settings``), not necessarily the process-wide
        #: ones. Reading the global ``SETTINGS`` here is how one service's
        #: token would end up on requests to another.
        self.settings = settings if settings is not None else SETTINGS
        self.config = kwargs

    def check_credentials(self):
        """Read every :class:`Credential` once, so that a reference that cannot be
        read fails while the backend is built -- at startup, naming it -- and
        not on the first request."""
        for cls in type(self).__mro__:
            for name, value in vars(cls).items():
                if isinstance(value, Credential):
                    getattr(self, name)

    @abstractmethod
    def get_headers(self):
        """
        Retornar headers de autenticación para la petición
        """
        pass

    @abstractmethod
    def authenticate_request(self, request_kwargs):
        """
        Autenticar una petición (modificar request_kwargs)
        """
        pass

    def refresh_auth(self):
        """
        Refrescar credenciales (para tokens expirables)
        """
        pass

    def is_expired(self):
        """
        Verificar si la autenticación ha expirado
        """
        return False

    def get_session(self):
        """
        Obtener sesión configurada (para métodos que usan sesión)
        """
        return None


class NoAuth(BaseAuth):
    """
    Sin autenticación (por defecto)
    """

    def get_headers(self):
        return {}

    def authenticate_request(self, request_kwargs):
        # No hacer nada
        pass
