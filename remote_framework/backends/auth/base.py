from abc import ABC, abstractmethod

from ...config import SETTINGS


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
