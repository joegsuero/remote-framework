class BackendError(Exception):
    """Error general del backend"""
    pass


class ConfigurationError(BackendError):
    """Error de configuración del backend"""
    pass


class SerializationError(BackendError):
    """Error en serialización/deserialización"""
    pass
