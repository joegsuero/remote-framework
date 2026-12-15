"""The protobuf binding: messages from the contract, numbers from the lock (ADR-025)."""
import datetime
import json
import uuid
from decimal import Decimal
from typing import Optional

import pytest

pytest.importorskip('google.protobuf')

from remote_framework import Field, Message, Resource, action, contract_of, service  # noqa: E402
from remote_framework.binding.protobuf import (  # noqa: E402
    ProtobufBinding,
    dump_lock,
    load_lock,
    lock_problems,
    make_lock,
    to_proto,
)
from remote_framework.exceptions import ConfigurationError, ContractError  # noqa: E402

UTC = datetime.timezone.utc


def compile_proto(root, name, capfd):
    """Compile ``root/name`` with protoc, as a user's build would, or fail with its words.

    In this process: ``python -m grpc_tools.protoc`` in a subprocess compiled
    the file and then, now and again, aborted on its way out in gRPC's event
    engine (``epoll_wait error: Bad file descriptor``, exit -6) -- a failure
    of the interpreter's shutdown, not of the file, that turned CI red.
    """
    from pathlib import Path

    import grpc_tools
    from grpc_tools import protoc
    include = str(Path(grpc_tools.__file__).parent / '_proto')
    code = protoc.main(['protoc', f'-I{root}', f'-I{include}', f'--python_out={root}', name])
    assert code == 0, capfd.readouterr().err
    assert (root / name.replace('.proto', '_pb2.py')).exists()


def catalogo(*extra, drop=()):
    """The same service, with fields added or removed: a contract evolving."""
    fields = {
        '__annotations__': {'id': int, 'nombre': str, 'precio': Decimal,
                            'alta': datetime.datetime, 'lote': Optional[uuid.UUID],
                            'etiquetas': list[str]},
        'id': Field(pk=True, filterable=['in']),
        'nombre': Field(max_length=50, filterable=['icontains'], searchable=True),
        'precio': Field(filterable=['lt']),
        'alta': Field(filterable=['gte']),
        'lote': Field(),
        'etiquetas': Field(default=[]),
    }
    for name in drop:
        del fields['__annotations__'][name]
        del fields[name]
    for name, kind in extra:
        fields['__annotations__'][name] = kind
        fields[name] = Field(default=None) if 'Optional' in str(kind) else Field()

    def rebajar(self, porcentaje: int) -> 'Producto': ...  # noqa: F821

    fields['rebajar'] = action(idempotent=True)(rebajar)
    producto = type('Producto', (Resource,), fields,
                    operations=['list', 'get', 'create', 'update', 'delete'])
    return service(name='catalogo', version='v1')(
        type('Catalogo', (), {'Producto': producto}))


class TestTheLock:
    def test_a_new_lock_numbers_in_declaration_order(self):
        lock = make_lock(catalogo())
        assert lock['messages']['Producto'] == {
            'id': 1, 'nombre': 2, 'precio': 3, 'alta': 4, 'lote': 5, 'etiquetas': 6}

    def test_numbers_never_move_when_the_contract_does(self):
        # The failure the lock exists for: with order-derived numbers, removing
        # `precio` would give `alta` number 3, and an old client's precio bytes
        # would be read as alta. Silently.
        first = make_lock(catalogo())
        later = make_lock(catalogo(('stock', Optional[int]), drop=['precio']), first)
        numbers = later['messages']['Producto']
        assert (numbers['alta'], numbers['lote'], numbers['etiquetas']) == (4, 5, 6)
        assert numbers['stock'] == 7
        assert 3 in later['reserved']['Producto']

    def test_a_reserved_number_is_never_given_again(self):
        first = make_lock(catalogo())
        without = make_lock(catalogo(drop=['etiquetas']), first)      # 6 reserved
        again = make_lock(catalogo(('etiquetas2', Optional[int]), drop=['etiquetas']),
                          without)
        assert again['messages']['Producto']['etiquetas2'] == 7

    def test_the_committed_text_is_stable(self):
        lock = make_lock(catalogo())
        assert dump_lock(lock) == dump_lock(json.loads(dump_lock(lock)))
        assert dump_lock(lock).endswith('}\n')

    def test_a_missing_lock_is_refused_naming_the_command(self):
        declared = catalogo()
        with pytest.raises(ConfigurationError, match='remote contract lock'):
            load_lock(declared)

    def test_a_lock_behind_the_contract_is_refused(self):
        old = make_lock(catalogo())
        newer = catalogo(('stock', Optional[int]))
        assert lock_problems(newer, old) == ['no number for Producto.stock',
                                             'no number for ProductoInput.stock']
        with pytest.raises(ConfigurationError, match='out of date'):
            load_lock(newer, old)

    def test_the_lock_of_another_service_is_refused(self):
        lock = dict(make_lock(catalogo()), service='pedidos')
        with pytest.raises(ConfigurationError, match='is for pedidos v1'):
            load_lock(catalogo(), lock)


class TestTheMessages:
    @pytest.fixture
    def b(self):
        declared = catalogo()
        return ProtobufBinding(declared, make_lock(declared))

    def test_a_record_round_trips_with_its_types_on_the_wire(self, b):
        producto = contract_of(catalogo()).resource('Producto')
        wire = {'id': 1, 'nombre': 'Tornillo', 'precio': '9.99',
                'alta': '2024-01-01T10:00:00+00:00', 'lote': None,
                'etiquetas': ['a', 'b']}
        message = b.record(producto, wire)
        assert message.alta.seconds == 1704103200            # a Timestamp
        assert not message.HasField('lote')                  # null is absent
        assert b.record_values(producto, b.message('Producto').FromString(
            message.SerializeToString())) == wire

    def test_a_datetime_without_a_zone_is_refused(self, b):
        producto = contract_of(catalogo()).resource('Producto')
        with pytest.raises(ValueError, match='zone'):
            b.record(producto, {'id': 1, 'alta': datetime.datetime(2024, 1, 1)})

    def test_the_mask_tells_an_empty_list_and_a_null_from_absence(self, b):
        producto = contract_of(catalogo()).resource('Producto')
        values = b.to_message('ProductoInput', {'nombre': 'x', 'etiquetas': []})
        assert b.from_message(values, producto.fields, only={'nombre'}) == {'nombre': 'x'}
        assert b.from_message(values, producto.fields,
                              only={'etiquetas', 'lote'}) == {'etiquetas': [], 'lote': None}

    def test_each_declared_filter_is_a_field_and_nothing_else_is(self, b):
        fields = set(b.message('ListProductoRequest').DESCRIPTOR.fields_by_name)
        assert {'id__in', 'exclude__id__in', 'nombre__icontains', 'precio__lt',
                'alta__gte', 'limit', 'offset', 'ordering', 'search'} <= fields
        assert 'precio__gt' not in fields and 'lote' not in fields

    def test_a_name_two_messages_would_share_is_a_contract_error(self):
        @service(name='raro', version='v1')
        class Raro:
            class Producto(Resource):
                id: int = Field(pk=True)

            class ProductoPage(Resource):
                id: int = Field(pk=True)

        with pytest.raises(ContractError, match='ProductoPage'):
            make_lock(Raro)


class Paso(Message):
    cuando: datetime.datetime
    nota: Optional[str]


class Envio(Message):
    calle: str
    importe: Decimal
    pasos: list[Paso] = Field(default=[])


def pedidos():
    @service(name='pedidos', version='v1')
    class Pedidos:
        class Pedido(Resource, operations=['get', 'create']):
            id: int = Field(pk=True)
            envio: Optional[Envio] = Field(default=None)
            pasos: list[Paso] = Field(default=[])

            @action()
            def rastrear(self, desde: Paso) -> Envio: ...

    return Pedidos


class TestMessagesOfTheContract:
    """ADR-030: each Message is a protobuf message of its own name."""

    @pytest.fixture
    def b(self):
        declared = pedidos()
        return ProtobufBinding(declared, make_lock(declared))

    def test_each_one_is_a_message_the_lock_numbers(self):
        lock = make_lock(pedidos())
        assert lock['messages']['Envio'] == {'calle': 1, 'importe': 2, 'pasos': 3}
        assert lock['messages']['Paso'] == {'cuando': 1, 'nota': 2}

    def test_the_proto_file_says_so(self):
        text = to_proto(pedidos(), make_lock(pedidos()))
        assert 'message Envio {\n  string calle = 1;\n  string importe = 2;\n' \
               '  repeated Paso pasos = 3;\n}' in text
        assert '  Envio envio = 2;\n  repeated Paso pasos = 3;' in text
        assert 'rpc RastrearPedido(RastrearPedidoRequest) returns (Envio);' in text

    def test_protoc_compiles_it(self, tmp_path, capfd):
        pytest.importorskip('grpc_tools')
        (tmp_path / 'pedidos').mkdir()
        (tmp_path / 'pedidos' / 'v1.proto').write_text(to_proto(pedidos(), make_lock(pedidos())))
        compile_proto(tmp_path, 'pedidos/v1.proto', capfd)

    def test_a_record_holding_them_round_trips_at_any_depth(self, b):
        pedido = contract_of(pedidos()).resource('Pedido')
        wire = {'id': 1, 'pasos': [{'cuando': '2024-01-01T10:00:00+00:00', 'nota': None}],
                'envio': {'calle': 'Mayor 1', 'importe': '9.99', 'pasos': [
                    {'cuando': '2024-01-02T10:00:00+00:00', 'nota': 'salió'}]}}
        message = b.record(pedido, wire)
        assert message.envio.pasos[0].cuando.seconds == 1704189600     # a Timestamp
        assert b.record_values(pedido, b.message('Pedido').FromString(
            message.SerializeToString())) == wire

    def test_an_absent_optional_message_is_null(self, b):
        pedido = contract_of(pedidos()).resource('Pedido')
        message = b.record(pedido, {'id': 1, 'envio': None, 'pasos': []})
        assert not message.HasField('envio')
        assert b.record_values(pedido, message) == {'id': 1, 'envio': None, 'pasos': []}

    def test_an_answer_and_a_parameter_are_built_the_same_way(self, b):
        answer = b.to_message('Envio', {'calle': 'A', 'importe': '1', 'pasos': []})
        request = b.to_message('RastrearPedidoRequest', {
            'pk': 1, 'desde': {'cuando': '2024-01-01T10:00:00+00:00', 'nota': None}})
        assert (answer.calle, request.desde.cuando.seconds) == ('A', 1704103200)

    def test_a_message_named_as_a_generated_one_is_refused(self):
        class PedidoPage(Message):
            n: int

        @service(name='raro', version='v1')
        class Raro:
            class Pedido(Resource):
                id: int = Field(pk=True)
                pagina: Optional[PedidoPage]

        with pytest.raises(ContractError, match='PedidoPage'):
            make_lock(Raro)

    def test_every_random_contract_builds_and_compiles_into_a_binding(self):
        import random

        from tests.contracts import random_service
        rng = random.Random(3)
        for attempt in range(60):
            spec = random_service(rng)
            try:
                binding = ProtobufBinding(spec, make_lock(spec))
            except ContractError as error:
                # A random name can clash with a generated one; nothing else may.
                assert all('two protobuf messages' in p for p in error.problems), attempt
                continue
            assert lock_problems(spec, binding.lock) == [], attempt


class TestTheProtoFile:
    def test_it_is_stable_and_protoc_compiles_it(self, tmp_path, capfd):
        tools = pytest.importorskip('grpc_tools')
        assert tools
        lock = make_lock(catalogo(drop=['lote']), make_lock(catalogo()))
        text = to_proto(catalogo(drop=['lote']), lock)
        assert text == to_proto(catalogo(drop=['lote']), lock)
        assert 'reserved 5;' in text and 'google.protobuf.Timestamp alta = 4;' in text
        (tmp_path / 'catalogo').mkdir()
        (tmp_path / 'catalogo' / 'v1.proto').write_text(text)
        compile_proto(tmp_path, 'catalogo/v1.proto', capfd)
