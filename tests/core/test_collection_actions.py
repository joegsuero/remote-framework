"""Actions on the collection (HALLAZGOS_PRODUCCION P-23, ADR-043).

A quote for a cart, a check against the catalogue: a verb of the resource as a
whole, with no record to run on. Before, it had to be declared on some record
(``POST /pedidos/0/cotizar/``) or left outside the contract. ``@action(on=
'collection')`` is served at ``POST /v1/<resource>s/<name>/``, answers a Message
or nothing, and is the same verb on every door, client, document and diff.
"""
from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Annotated

import pytest

from remote_framework import Field, Message, Resource, action, contract_of, service
from remote_framework.contract import ActionSpec
from remote_framework.contract_diff import BREAKING, diff
from remote_framework.exceptions import ContractError, RemoteNotFound
from remote_framework.handler import MemoryStore, NotFound, ResourceHandler
from remote_framework.openapi import from_openapi, to_openapi
from remote_framework.remote_model import RemoteModel
from remote_framework.serving import ContractApp, Headers, Request
from remote_framework.testing import fake


class Linea(Message):
    producto: int
    cantidad: int = Field(ge=1)


class Cotizacion(Message):
    total: Decimal


@service(name='ventas', version='v1')
class Ventas:
    class Pedido(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True)
        total: Decimal = Field(default=Decimal('0'))

        @action(on='collection')
        def cotizar(self, lineas: Annotated[list[Linea], Field(min_items=1)]) -> Cotizacion: ...

        @action(on='collection', idempotent=True)
        def recalcular(self) -> None: ...

        @action()
        def anular(self) -> Cotizacion: ...


PEDIDO = contract_of(Ventas).resource('Pedido')
PRICES = {1: Decimal('2.50'), 2: Decimal('10')}
RAN: list[str] = []


def cotizar(lineas):
    RAN.append('cotizar')
    # A message parameter reaches the implementation as the record's values
    # do: as a mapping, the same on every door.
    return Cotizacion(total=sum((PRICES[line['producto']] * line['cantidad']
                                 for line in lineas), Decimal('0')))


def recalcular():
    RAN.append('recalcular')


ACTIONS = {'Pedido': {'cotizar': cotizar, 'recalcular': recalcular,
                      'anular': lambda record: Cotizacion(total=-record['total'])}}
SEED = {'Pedido': [{'id': 1, 'total': Decimal('5')}]}
CART = {'lineas': [{'producto': 1, 'cantidad': 2}, {'producto': 2, 'cantidad': 1}]}


@pytest.fixture(autouse=True)
def forget():
    RAN.clear()


def handler():
    from remote_framework.idempotency import MemoryIdempotencyStore
    return ResourceHandler(PEDIDO, MemoryStore(PEDIDO, SEED['Pedido']),
                           actions=ACTIONS['Pedido'], idempotency=MemoryIdempotencyStore())


def call(application, method, path, body=None, headers=()):
    raw = b'' if body is None else json.dumps(body).encode()
    pairs = list(headers) + ([('Content-Type', 'application/json')] if body is not None else [])
    response = application.handle(Request(method, path, '', Headers(pairs), raw,
                                          host='testserver'))
    return response.status, json.loads(response.body) if response.body else None


def app():
    return ContractApp(Ventas, {'Pedido': MemoryStore(PEDIDO, SEED['Pedido'])},
                       anonymous=True, actions=ACTIONS)


class TestDeclaring:
    def test_the_contract_says_where_each_action_runs(self):
        on = {act.name: (act.on, act.on_collection) for act in PEDIDO.actions}

        assert on == {'cotizar': ('collection', True), 'recalcular': ('collection', True),
                      'anular': ('record', False)}

    def test_an_action_on_the_collection_cannot_answer_a_record(self):
        with pytest.raises(ContractError, match='no record to answer with'):
            ActionSpec(name='rehacer', on='collection')

    def test_it_runs_on_a_record_or_the_collection_and_nowhere_else(self):
        with pytest.raises(ContractError, match="'record' or 'collection', not 'todo'"):
            ActionSpec(name='rehacer', returns='nothing', on='todo')


class TestTheHandler:
    def test_it_runs_with_no_record_and_answers_its_message(self):
        assert handler().act(None, 'cotizar', CART) == {'total': '15.00'}

    def test_nothing_is_an_empty_answer(self):
        assert handler().act(None, 'recalcular', None) is None
        assert RAN == ['recalcular']

    def test_its_parameters_are_judged_before_it_runs(self):
        from remote_framework.handler import InvalidInput
        with pytest.raises(InvalidInput) as caught:
            handler().act(None, 'cotizar', {'lineas': []})
        assert 'fewer than its min_items of 1' in caught.value.errors['lineas'][0]
        assert RAN == []

    def test_a_key_does_not_reach_it_and_a_record_action_needs_one(self):
        with pytest.raises(NotFound):
            handler().act('1', 'cotizar', CART)
        with pytest.raises(NotFound):
            handler().act(None, 'anular', None)
        assert RAN == []

    def test_a_repeated_key_runs_it_once(self):
        served = handler()
        first = served.act(None, 'cotizar', CART, idempotency_key='c-1', caller='tienda')
        again = served.act(None, 'cotizar', CART, idempotency_key='c-1', caller='tienda')

        assert first == again and RAN == ['cotizar']

    def test_its_key_is_its_own(self):
        # The same key on another action, or from another caller, runs again.
        served = handler()
        served.act(None, 'recalcular', None, idempotency_key='k', caller='tienda')
        served.act(None, 'cotizar', CART, idempotency_key='k', caller='tienda')
        served.act(None, 'cotizar', CART, idempotency_key='k', caller='otra')

        assert RAN == ['recalcular', 'cotizar', 'cotizar']

    def test_an_answer_the_contract_does_not_declare_is_refused(self):
        served = ResourceHandler(PEDIDO, MemoryStore(PEDIDO), actions={
            **ACTIONS['Pedido'], 'recalcular': lambda: {'algo': 1}})
        with pytest.raises(TypeError):
            served.act(None, 'recalcular', None)


class TestTheDoors:
    def test_it_is_served_at_the_collection_path(self):
        status, body = call(app(), 'POST', '/v1/pedidos/cotizar/', CART)

        assert (status, Decimal(str(body['total']))) == (200, Decimal('15.00'))

    def test_any_other_method_there_is_the_items(self):
        # GET /v1/pedidos/cotizar/ asks for the record keyed 'cotizar'.
        assert call(app(), 'GET', '/v1/pedidos/cotizar/')[0] == 404
        assert RAN == []

    def test_a_record_action_and_the_record_are_where_they_were(self):
        assert call(app(), 'POST', '/v1/pedidos/1/anular/', {})[0] == 200
        assert call(app(), 'GET', '/v1/pedidos/1/')[0] == 200
        assert call(app(), 'POST', '/v1/pedidos/1/cotizar/', CART)[0] == 404

    def test_its_route_carries_no_key(self):
        served = app()

        assert served.route_of('/v1/pedidos/cotizar/') == '/v1/pedidos/cotizar/'
        assert served.route_of('/v1/pedidos/7/anular/') == '/v1/pedidos/{id}/anular/'
        assert served.route_of('/v1/pedidos/7/') == '/v1/pedidos/{id}/'


class TestTheClient:
    def test_the_client_calls_it_with_no_key(self):
        with fake(Ventas, seed=SEED, actions=ACTIONS) as double:
            remote = double.client()

            assert remote.Pedido.cotizar(**CART) == Cotizacion(total=Decimal('15.00'))
            assert remote.Pedido.recalcular(idempotency_key='r-1') is None
            assert remote.Pedido.anular(1) == Cotizacion(total=Decimal('-5'))
        assert [(c.method, c.path) for c in double.calls] == [
            ('POST', '/v1/pedidos/cotizar/'), ('POST', '/v1/pedidos/recalcular/'),
            ('POST', '/v1/pedidos/1/anular/')]
        assert double.calls[1].headers['Idempotency-Key'] == 'r-1'

    def test_a_key_given_to_a_collection_action_is_refused_before_the_request(self):
        with fake(Ventas, seed=SEED, actions=ACTIONS) as double:
            remote = double.client()
            with pytest.raises(TypeError, match='collection'):
                remote.Pedido.act('cotizar', 1, **CART)
            with pytest.raises(TypeError):
                remote.Pedido.act('anular', None)
        assert double.calls == []



class Pedido(RemoteModel, contract=Ventas.Pedido):
    pass


class TestTheModel:
    def test_it_is_a_method_of_the_class(self):
        with fake(Ventas, seed=SEED, actions=ACTIONS):
            assert Pedido.cotizar(**CART) == Cotizacion(total=Decimal('15.00'))
            assert Pedido.recalcular() is None
            # A record's action is still the record's.
            assert Pedido.objects.get(pk=1).anular() == Cotizacion(total=Decimal('-5'))

    def test_it_carries_the_callers_key(self):
        with fake(Ventas, seed=SEED, actions=ACTIONS) as double:
            Pedido.recalcular(idempotency_key='r-2')
        assert double.calls[-1].headers['Idempotency-Key'] == 'r-2'

    def test_awaited(self):
        pytest.importorskip('httpcore')
        double = fake(Ventas, seed=SEED, actions=ACTIONS)
        Pedido.objects.set_backend(double.async_backend(versioned=False))
        try:
            answer = asyncio.run(Pedido.acotizar(**CART))
        finally:
            Pedido.objects.set_backend(None)
        assert answer == Cotizacion(total=Decimal('15.00'))
        assert [(c.method, c.path) for c in double.calls] == [
            ('POST', '/v1/pedidos/cotizar/')]

    def test_the_django_model_has_it_too(self):
        from remote_framework.django import RemoteModel as DjangoModel

        class PedidoGuardado(DjangoModel, contract=Ventas.Pedido):
            class Meta:
                app_label = 'tests'

        with fake(Ventas, seed=SEED, actions=ACTIONS):
            assert PedidoGuardado.cotizar(**CART) == Cotizacion(total=Decimal('15.00'))
            assert PedidoGuardado.objects.get(pk=1).anular() == Cotizacion(
                total=Decimal('-5'))


class TestTheDocumentAndTheDiff:
    def test_openapi_has_a_post_on_the_collection_with_no_key(self):
        paths = to_openapi(contract_of(Ventas))['paths']
        operation = paths['/v1/pedidos/cotizar/']

        assert set(operation) == {'post'}
        assert not any(p.get('in') == 'path' for p in operation['post'].get('parameters', ()))
        assert '404' not in operation['post']['responses']
        assert '/v1/pedidos/{id}/cotizar/' not in paths

    def test_the_document_reads_back_to_the_same_contract(self):
        spec = contract_of(Ventas)

        assert from_openapi(to_openapi(spec)) == spec

    def test_moving_an_action_between_record_and_collection_breaks_clients(self):
        @service(name='ventas', version='v1')
        class Antes:
            class Pedido(Resource, operations=['get']):
                id: int = Field(pk=True)

                @action()
                def anular(self) -> Cotizacion: ...

        @service(name='ventas', version='v1')
        class Despues:
            class Pedido(Resource, operations=['get']):
                id: int = Field(pk=True)

                @action(on='collection')
                def anular(self) -> Cotizacion: ...

        changes = [(c.kind, c.what) for c in
                   diff(contract_of(Antes), contract_of(Despues)).changes]

        assert (BREAKING, 'runs on the collection now, not on the record: a client still '
                          'calls it where it was') in changes


class TestProtobuf:
    def test_the_request_of_a_collection_action_has_no_key(self):
        pytest.importorskip('grpc')
        from remote_framework.binding.protobuf import binding, make_lock
        bound = binding(Ventas, make_lock(Ventas))

        assert 'pk' not in bound.message('CotizarPedidoRequest').DESCRIPTOR.fields_by_name
        assert 'pk' in bound.message('AnularPedidoRequest').DESCRIPTOR.fields_by_name


def test_a_missing_record_action_answers_404_not_the_collections():
    with fake(Ventas, seed=SEED, actions=ACTIONS) as double:
        with pytest.raises(RemoteNotFound):
            double.client().Pedido.anular(99)
