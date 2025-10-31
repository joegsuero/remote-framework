from abc import ABC, abstractmethod
from django.conf import settings


class BaseAuth(ABC):
    """
    Clase base abstracta para todos los métodos de autenticación
    """

    def __init__(self, **kwargs):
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
