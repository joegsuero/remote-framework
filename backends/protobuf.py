# import grpc
from .base import BaseBackend


class ProtobufBackend(BaseBackend):
    """Backend gRPC/Protobuf para RemoteModel"""

    def __init__(self, channel=None, stub_class=None, **kwargs):
        super().__init__(**kwargs)
        self.channel = channel
        # self.channel = channel or grpc.insecure_channel('localhost:50051')
        self.stub = stub_class(self.channel) if stub_class else None

    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        # Convertir parámetros del QuerySet a protobuf
        request = self._build_list_request(
            model, filters, limit, offset, ordering)
        response = self.stub.ListResources(request)
        # Convertir respuesta protobuf a formato que entiende el QuerySet
        return self._parse_list_response(response, model)

    def get(self, model, remote_id):
        request = self._build_get_request(remote_id)
        response = self.stub.GetResource(request)
        return model(**self._proto_to_dict(response.data))

    def create(self, model, data):
        request = self._build_create_request(data)
        response = self.stub.CreateResource(request)
        return model(**self._proto_to_dict(response.data))

    def update(self, model, remote_id, data):
        request = self._build_update_request(remote_id, data)
        response = self.stub.UpdateResource(request)
        return model(**self._proto_to_dict(response.data))

    def delete(self, model, remote_id):
        request = self._build_delete_request(remote_id)
        self.stub.DeleteResource(request)
        return True

    # Métodos internos de conversión
    def _build_list_request(self, model, filters, limit, offset, ordering):
        # Convertir parámetros Django a formato protobuf
        pass

    def _parse_list_response(self, response, model):
        # Convertir respuesta protobuf al formato que espera el QuerySet
        return {
            'results': [model(**self._proto_to_dict(item)) for item in response.items],
            'count': response.total_count
        }

    def _proto_to_dict(self, proto_message):
        # Convertir mensaje protobuf a diccionario Python
        return {field.name: getattr(proto_message, field.name) for field in proto_message.DESCRIPTOR.fields}
