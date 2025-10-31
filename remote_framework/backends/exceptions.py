class BackendError(Exception):
    """General backend error for remote operations."""


class ConfigurationError(BackendError):
    """Backend configuration error."""


class SerializationError(BackendError):
    """Data serialization/deserialization error."""
