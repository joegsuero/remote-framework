class RemoteModelException(Exception):
    """Base exception for all remote model operations."""


class ObjectDoesNotExist(RemoteModelException):
    """The requested object does not exist in the remote API."""


class MultipleObjectsReturned(RemoteModelException):
    """Multiple objects were returned when only one was expected."""


class RemoteConnectionError(RemoteModelException):
    """Unable to connect to the remote API."""


class RemoteAPIError(RemoteModelException):
    """The remote API returned an error response."""

    def __init__(self, message, status_code=None, response_data=None):
        self.message = message
        self.status_code = status_code
        self.response_data = response_data
        super().__init__(self.message)


class SecurityError(RemoteModelException):
    """Security policy violation (HTTPS enforcement, disallowed hosts, SSRF)."""
