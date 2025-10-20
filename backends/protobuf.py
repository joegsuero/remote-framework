# import grpc
from .base import BaseBackend
from ..exceptions import RemoteConnectionError


class ProtobufBackend(BaseBackend):
    """
    Backend gRPC/Protobuf para RemoteModel (Futura implementación)
    """

    def __init__(self, channel=None, stub_class=None, **kwargs):
        super().__init__(**kwargs)
        self.channel = channel
        self.stub_class = stub_class

        # TODO: Configurar canal gRPC
        if not self.channel:
            # Crear canal por defecto
            pass

    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        # TODO: Implementar con gRPC
        raise NotImplementedError("Backend Protobuf no implementado aún")

    def get(self, model, remote_id):
        # TODO: Implementar con gRPC
        raise NotImplementedError("Backend Protobuf no implementado aún")

    def create(self, model, data):
        # TODO: Implementar con gRPC
        raise NotImplementedError("Backend Protobuf no implementado aún")

    def update(self, model, remote_id, data):
        # TODO: Implementar con gRPC
        raise NotImplementedError("Backend Protobuf no implementado aún")

    def delete(self, model, remote_id):
        # TODO: Implementar con gRPC
        raise NotImplementedError("Backend Protobuf no implementado aún")
