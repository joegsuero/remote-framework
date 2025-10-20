class RemoteModelException(Exception):
    pass


class ObjectDoesNotExist(RemoteModelException):
    pass


class MultipleObjectsReturned(RemoteModelException):
    pass


class RemoteConnectionError(RemoteModelException):
    pass


class RemoteAPIError(RemoteModelException):
    pass
