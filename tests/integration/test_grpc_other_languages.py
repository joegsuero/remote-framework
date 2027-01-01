"""What a gRPC client that is not this library's finds: the contract, by reflection,
and the errors as ``google.rpc.Status``.

Read with ``grpcio-reflection`` and ``grpcio-status``, which are gRPC's own: a decoder
written here would only confirm what the encoder assumed.
"""
import json
import string
import threading
from urllib.parse import quote

import pytest

pytest.importorskip('grpc')
rpc_status = pytest.importorskip('grpc_status.rpc_status')
pytest.importorskip('grpc_reflection')

import grpc  # noqa: E402
from google.protobuf import (  # noqa: E402
    descriptor_pb2,
    descriptor_pool,
    json_format,
    message_factory,
)
from google.rpc import error_details_pb2, status_pb2  # noqa: E402
from grpc_reflection.v1alpha import reflection_pb2  # noqa: E402
from grpc_reflection.v1alpha.proto_reflection_descriptor_database import (  # noqa: E402
    ProtoReflectionDescriptorDatabase,
)

from remote_framework import DomainError, Field, Resource, action, client, service  # noqa: E402
from remote_framework import grpc_server as door  # noqa: E402
from remote_framework.backends.grpc_backend import GrpcBackend  # noqa: E402
from remote_framework.binding import standard  # noqa: E402
from remote_framework.binding.protobuf import binding, make_lock  # noqa: E402
from remote_framework.exceptions import RemoteAPIError, RemoteRateLimited  # noqa: E402
from remote_framework.grpc_server import grpc_server  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402


class OutOfStock(DomainError, status=409):
    """There are not enough units left."""
    available: int
    where: str


@service(name='shop', version='v1')
class Shop:
    class Item(Resource, operations=['list', 'get', 'create'], batch=500):
        id: int = Field(pk=True)
        name: str = Field(max_length=3)
        price: int = Field(ge=0)

        @action(errors=[OutOfStock])
        def reserve(self, quantity: int) -> 'Item': ...  # noqa: F821


LOCK = make_lock(Shop)
SERVICE = 'shop.v1.Shop'


def reserve(record, quantity):
    raise OutOfStock('sólo quedan 3', available=3, where='Montevideo')


@pytest.fixture
def start():
    servers = []

    def start(**options):
        options.setdefault('anonymous', 'authenticate' not in options)
        servers.append(grpc_server(
            Shop, {'Item': MemoryStore(Shop.Item, [{'id': 1, 'name': 'a', 'price': 1}])},
            '127.0.0.1:0', lock=LOCK, actions={'Item': {'reserve': reserve}}, **options))
        return servers[-1]
    yield start
    for server in servers:
        server.stop(0)


def channel(server):
    return grpc.insecure_channel(f'127.0.0.1:{server.port}', [('grpc.enable_http_proxy', 0)])


def mine(server):
    return client(Shop, backend=GrpcBackend(
        Shop, base_url=f'grpc://127.0.0.1:{server.port}', lock=LOCK, auth_method='none',
        max_retries=0, circuit_breaker=NullCircuitBreaker()))


def refused(server, rpc, request, more=b'', **values):
    """The ``google.rpc.Status`` of a call that fails, and the call."""
    messages = binding(Shop, LOCK)
    with pytest.raises(grpc.RpcError) as caught:
        channel(server).unary_unary(messages.path(rpc))(
            messages.message(request)(**values).SerializeToString() + more, timeout=10)
    # from_call() refuses one whose code or text is not the call's.
    return rpc_status.from_call(caught.value), caught.value


def detail(status, kind):
    found = [any_ for any_ in status.details if any_.Is(kind.DESCRIPTOR)]
    assert len(found) == 1, status
    message = kind()
    found[0].Unpack(message)
    return message


class TestTheErrors:
    def test_each_field_refused_is_a_violation(self, start):
        server = start()
        status, call = refused(server, 'CreateItem', 'CreateItemRequest', fields=['name', 'price'],
                               values={'name': 'toolong', 'price': -1})
        assert call.code() == grpc.StatusCode.INVALID_ARGUMENT
        assert {v.field: v.description for v in
                detail(status, error_details_pb2.BadRequest).field_violations} == {
            'name': 'longer than its max_length of 3', 'price': 'less than its minimum of 0 (ge)'}

    def test_one_about_no_field_is_about_the_request(self, start):
        # Written by a client whose contract is newer: a field nobody here knows.
        status, call = refused(start(), 'GetItem', 'GetItemRequest', more=b'\xa0\x06\x01', pk=1)
        assert 'non_field_errors' in dict(call.trailing_metadata())['remote-errors']
        violation, = detail(status, error_details_pb2.BadRequest).field_violations
        assert violation.field == '' and violation.description

    def test_a_business_error_says_which_and_with_what(self, start):
        status, call = refused(start(), 'ReserveItem', 'ReserveItemRequest', pk=1, quantity=5)
        info = detail(status, error_details_pb2.ErrorInfo)
        assert (info.reason, info.domain) == ('out_of_stock', 'shop.v1')
        assert dict(info.metadata) == {'available': '3', 'where': 'Montevideo'}
        assert call.details() == status.message == 'sólo quedan 3'

    def test_a_limit_says_when_to_come_back(self, start):
        server = start(limits='1/m')
        messages = binding(Shop, LOCK)
        ask = messages.message('GetItemRequest')(pk=1).SerializeToString()
        channel(server).unary_unary(messages.path('GetItem'))(ask)
        status, call = refused(server, 'GetItem', 'GetItemRequest', pk=1)
        assert call.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
        waits = dict(call.trailing_metadata())['retry-after']
        assert detail(status, error_details_pb2.RetryInfo).retry_delay.seconds == int(waits) > 0

    def test_one_with_nothing_more_to_say_says_nothing_more(self, start):
        status, call = refused(start(), 'GetItem', 'GetItemRequest', pk=9)
        assert call.code() == grpc.StatusCode.NOT_FOUND and status is None

    def test_this_librarys_clients_read_what_they_read(self, start):
        remote = mine(start())
        with pytest.raises(OutOfStock) as caught:
            remote.Item.reserve(1, quantity=5)
        assert caught.value.available == 3

    @pytest.mark.parametrize('records', [1, 20, 30, 50, 100, 500])
    def test_however_many_they_arrive(self, start, records):
        """gRPC drops an answer with over 8 KB of metadata, and says that the client
        called too often: of fifty records refused, the caller was told to slow down."""
        server = start()
        bad = {'fields': ['name', 'price'], 'values': {'name': 'toolong', 'price': -1}}
        status, call = refused(server, 'BatchCreateItem', 'BatchCreateItemRequest',
                               records=[bad] * records)
        assert call.code() == grpc.StatusCode.INVALID_ARGUMENT
        assert sum(len(key) + len(value) * (4 / 3 if key.endswith('-bin') else 1) + 32
                   for key, value in call.trailing_metadata()) + len(call.details()) < 8192
        violations = detail(status, error_details_pb2.BadRequest).field_violations
        errors = json.loads(dict(call.trailing_metadata())['remote-errors'])
        for told in ({v.field or 'non_field_errors': v.description for v in violations},
                     {field: text for field, (text,) in errors.items()}):
            assert told['record 0: name'] == 'longer than its max_length of 3'
            left = told.pop('non_field_errors', 'and 0 more')
            assert int(left.split()[1]) + len(told) == records * 2

    def test_nor_does_an_error_of_many_reach_the_caller_as_a_limit(self, start):
        remote = mine(start())
        with pytest.raises(RemoteAPIError, match='record 0') as caught:
            remote.backend._call(Shop.Item.__remote_contract__, ('batch', 'create'),
                                 remote.backend.protobuf.message('BatchCreateItemRequest')(
                                     records=[{'fields': ['name'], 'values': {'name': 'toolong'}}
                                              ] * 300), 'POST')
        assert caught.value.status_code == 400
        assert not isinstance(caught.value, RemoteRateLimited)


@pytest.mark.parametrize('text, room', [('a' * 50, 50), ('ñ' * 50, 50), ('100%' * 20, 30)])
def test_a_text_is_cut_to_the_bytes_it_takes_once_escaped(text, room):
    assert door._sent(text) == len(quote(text, safe=string.printable.replace('%', '')))
    cut = door._cut(text, room)
    assert door._sent(cut) <= room
    assert cut == text or (cut.endswith('...') and text.startswith(cut[:-3]) and len(cut) > 3)


def test_the_values_of_a_business_error_too_long_for_the_details_still_arrive():
    """Its own metadata is not cut, since the client builds the error from it."""
    from remote_framework.handler import BusinessError
    error = BusinessError(409, 'no', 'big', {'text': 'x' * 5000})
    text, trailing = door._told(
        door._Refused(grpc.StatusCode.FAILED_PRECONDITION, 'no', business=error), 'shop.v1')
    assert [name for name, _ in trailing] == [door.ERROR_METADATA]
    assert json.loads(trailing[0][1])['data'] == error.data


class TestReflection:
    def services(self, server):
        return ProtoReflectionDescriptorDatabase(channel(server)).get_services()

    def test_a_port_says_nothing_unless_it_was_asked_to(self, start):
        with pytest.raises(grpc.RpcError) as caught:
            self.services(start())
        assert caught.value.code() == grpc.StatusCode.UNIMPLEMENTED

    def test_it_lists_what_it_serves(self, start):
        assert self.services(start(reflection=True)) == [
            'grpc.health.v1.Health', 'grpc.reflection.v1.ServerReflection',
            'grpc.reflection.v1alpha.ServerReflection', SERVICE]
        assert 'grpc.health.v1.Health' not in self.services(start(reflection=True, health=False))

    def test_a_client_that_knows_only_the_address_can_call_it(self, start):
        """What ``grpcurl`` does with a line of JSON."""
        connection = channel(start(reflection=True))
        pool = descriptor_pool.DescriptorPool(ProtoReflectionDescriptorDatabase(connection))
        method = pool.FindServiceByName(SERVICE).FindMethodByName('GetItem')
        ask, answer = map(message_factory.GetMessageClass, (method.input_type, method.output_type))
        got = connection.unary_unary(f'/{SERVICE}/GetItem', ask.SerializeToString,
                                     answer.FromString)(json_format.ParseDict({'pk': 1}, ask()))
        assert json_format.MessageToDict(got) == {'id': '1', 'name': 'a', 'price': '1'}

    @pytest.mark.parametrize('version', ['v1', 'v1alpha'])
    def test_it_answers_every_question_of_the_protocol(self, start, version):
        # The two versions are one protocol under two names.
        questions = [
            {'file_by_filename': 'shop/v1.proto'}, {'file_containing_symbol': SERVICE},
            {'file_containing_symbol': f'{SERVICE}.GetItem'},
            {'file_containing_symbol': 'shop.v1.Item.price'},
            {'file_containing_symbol': 'grpc.health.v1.Health'},
            {'file_containing_symbol': 'google.rpc.BadRequest'},
            {'all_extension_numbers_of_type': 'shop.v1.Item'},
            {'file_containing_symbol': 'shop.v1.Nothing'}, {'file_by_filename': 'nothing.proto'},
            {'file_containing_extension': {'containing_type': 'shop.v1.Item',
                                           'extension_number': 1}},
            {'all_extension_numbers_of_type': 'shop.v1.Nothing'}, {}]
        answers = list(channel(start(reflection=True)).stream_stream(
            f'/grpc.reflection.{version}.ServerReflection/ServerReflectionInfo',
            reflection_pb2.ServerReflectionRequest.SerializeToString,
            reflection_pb2.ServerReflectionResponse.FromString)(
                reflection_pb2.ServerReflectionRequest(host='shop', **q) for q in questions))

        def told(answer):
            kind = answer.WhichOneof('message_response')
            if kind == 'error_response':
                return answer.error_response.error_code
            if kind == 'all_extension_numbers_response':
                return answer.all_extension_numbers_response.base_type_name
            return [descriptor_pb2.FileDescriptorProto.FromString(file).name
                    for file in answer.file_descriptor_response.file_descriptor_proto]
        shop = ['shop/v1.proto', 'google/protobuf/timestamp.proto']
        assert [told(answer) for answer in answers] == [
            shop, shop, shop, shop, ['grpc/health/v1/health.proto'],
            ['google/rpc/error_details.proto', 'google/protobuf/duration.proto'],
            'shop.v1.Item', 5, 5, 5, 5, 3]
        assert answers[0].valid_host == 'shop'
        assert answers[0].original_request.file_by_filename == 'shop/v1.proto'

    def test_tools_that_keep_it_open_take_no_thread_from_the_calls(self, start):
        server = start(reflection=True, max_workers=1)
        done = threading.Event()

        def questions():
            yield reflection_pb2.ServerReflectionRequest(list_services='')
            done.wait(10)
        try:
            stream = channel(server).stream_stream(
                '/grpc.reflection.v1.ServerReflection/ServerReflectionInfo',
                reflection_pb2.ServerReflectionRequest.SerializeToString,
                reflection_pb2.ServerReflectionResponse.FromString)(questions())
            assert next(stream).list_services_response.service
            assert mine(server).Item.get(1).id == 1
        finally:
            done.set()

    def test_it_opens_nothing_else(self, start):
        from remote_framework.serving import signed
        server = start(reflection=True, authenticate=signed(keys={'a': 'k' * 32}))
        assert SERVICE in self.services(server)
        with pytest.raises(RemoteAPIError) as caught:
            mine(server).Item.get(1)
        assert caught.value.status_code == 401


@pytest.mark.parametrize('name, canonical', [
    ('google.rpc.Status', status_pb2.Status),
    ('google.rpc.BadRequest', error_details_pb2.BadRequest),
    ('google.rpc.ErrorInfo', error_details_pb2.ErrorInfo),
    ('google.rpc.RetryInfo', error_details_pb2.RetryInfo),
    *((f'grpc.reflection.v1alpha.{kind}', getattr(reflection_pb2, kind)) for kind in (
        'ServerReflectionRequest', 'ServerReflectionResponse', 'ExtensionRequest',
        'FileDescriptorResponse', 'ExtensionNumberResponse', 'ListServiceResponse',
        'ServiceResponse', 'ErrorResponse'))])
def test_the_messages_are_the_standard_ones(name, canonical):
    """Field by field: what it is called, its number, its type and which choice it is of."""
    def fields(descriptor):
        described = descriptor_pb2.DescriptorProto()
        descriptor.CopyToProto(described)
        found = {(f.name, f.number, f.type, f.type_name, f.label,
                  described.oneof_decl[f.oneof_index].name if f.HasField('oneof_index') else '')
                 for f in described.field}
        for nested in descriptor.nested_types:
            found |= {(nested.name, *field) for field in fields(nested)}
        return found
    ours, theirs = fields(standard.message(name).DESCRIPTOR), fields(canonical.DESCRIPTOR)
    assert ours <= theirs
    # Newer fields of theirs are never sent; but none of the older may be missing.
    assert {f for f in theirs - ours if not {'reason', 'localized_message',
                                             'LocalizedMessage'} & set(f)} == set()
