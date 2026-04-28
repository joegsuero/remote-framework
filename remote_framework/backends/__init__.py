from django.conf import settings
from .exceptions import BackendError
from .http import HttpBackend
from .protobuf import ProtobufBackend

_BACKENDS = {
    'http': HttpBackend,
    'protobuf': ProtobufBackend,
    'graphql': '.graphql.GraphQLBackend',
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
    try:
        if isinstance(backend_class, str):
            import importlib
            module_path, class_name = backend_class.rsplit('.', 1)
            module = importlib.import_module(module_path)
            backend_class = getattr(module, class_name)
        return backend_class(**kwargs)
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
