from django.conf import settings
from django.utils.module_loading import import_string

from backends.auth.exceptions import AuthError
from .base import BaseAuth
from .session import SessionAuth
from .token import TokenAuth
from .basic import BasicAuth
from .jwt import JWTAuth
from .oauth import OAuth2Auth

_AUTH_METHODS = {
    'session': '.session.SessionAuth',
    'token': '.token.TokenAuth',
    'basic': '.basic.BasicAuth',
    'jwt': '.jwt.JWTAuth',
    'oauth2': '.oauth.OAuth2Auth',
    'none': '.base.NoAuth',
}


def get_auth_method(method_name=None, **kwargs):
    """
    Factory function para obtener el método de autenticación configurado
    """
    if method_name is None:
        method_name = getattr(settings, 'REMOTE_MODEL_AUTH_METHOD', 'none')

    if method_name not in _AUTH_METHODS:
        raise AuthError(f"Método de autenticación '{method_name}' no disponible. "
                        f"Métodos disponibles: {list(_AUTH_METHODS.keys())}")

    auth_path = _AUTH_METHODS[method_name]

    try:
        if auth_path.startswith('.'):
            # Método built-in
            auth_class = import_string(f"{__package__}{auth_path}")
        else:
            # Método personalizado
            auth_class = import_string(auth_path)

        return auth_class(**kwargs)
    except ImportError as e:
        raise AuthError(
            f"No se pudo importar el método de auth '{method_name}': {e}")
    except Exception as e:
        raise AuthError(f"Error inicializando auth '{method_name}': {e}")


def register_auth_method(name, class_path):
    """
    Registrar un método de autenticación personalizado
    """
    _AUTH_METHODS[name] = class_path


def get_available_auth_methods():
    """
    Listar métodos de autenticación disponibles
    """
    return list(_AUTH_METHODS.keys())
