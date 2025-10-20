from django.conf import settings
from django.utils.module_loading import import_string
from .exceptions import BackendError
from .http import HttpBackend
from .protobuf import ProtobufBackend

# Registro de backends disponibles
_BACKENDS = {
    'http': HttpBackend,
    'protobuf': ProtobufBackend,
    'graphql': '.graphql.GraphQLBackend',  # Opcional futuro
}


def get_backend(backend_name=None, **kwargs):
    """
    Factory function para obtener el backend configurado
    """
    if backend_name is None:
        backend_name = getattr(settings, 'REMOTE_MODEL_BACKEND', 'http')

    if backend_name not in _BACKENDS:
        raise BackendError(f"Backend '{backend_name}' no está disponible. "
                           f"Backends disponibles: {list(_BACKENDS.keys())}")

    backend_class = _BACKENDS[backend_name]
    # print(__package__)
    # print(backend_path)
    try:
        # backend_class = import_string(f"{__package__}{backend_path}")
        return backend_class
    except ImportError as e:
        raise BackendError(
            f"No se pudo importar el backend '{backend_name}': {e}")
    except Exception as e:
        raise BackendError(
            f"Error inicializando backend '{backend_name}': {e}")


def register_backend(name, class_path):
    """
    Registrar un backend personalizado
    """
    _BACKENDS[name] = class_path


def get_available_backends():
    """
    Listar backends disponibles
    """
    return list(_BACKENDS.keys())
