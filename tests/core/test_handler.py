"""The framework-free server: a handler over the in-memory store.

Everything here runs with no web framework and no database, which is the
point of the handler: the same rules serve a Django table, a fake in a test,
and later an ASGI or WSGI app.
"""
import datetime
import typing
import uuid
from decimal import Decimal
from typing import Optional

import pytest

from remote_framework import Field, Resource, action, contract_of
from remote_framework.binding.rest import QueryRefused, parse_list
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import (
    ContractViolation,
    InvalidInput,
    MemoryStore,
    NotFound,
    ResourceHandler,
)

UTC = datetime.timezone.utc


class Producto(Resource, operations=['list', 'get', 'create', 'update', 'delete'],
               page_size=2, max_page_size=3):
    id: int = Field(pk=True, filterable=['in'])
    nombre: str = Field(max_length=20, filterable=['icontains', 'startswith'],
                        searchable=True, orderable=True)
    precio: Decimal = Field(filterable=['lt', 'gte'], orderable=True)
    stock: Optional[int] = Field(filterable=['gt', 'isnull'])
    activo: bool = Field(default=True, filterable=True)
    alta: datetime.datetime = Field(read_only=True)


RESOURCE = contract_of(Producto)

ROWS = [
    {'id': 1, 'nombre': 'Tornillo', 'precio': Decimal('9.99'), 'stock': 10,
     'activo': True, 'alta': datetime.datetime(2024, 1, 1, tzinfo=UTC)},
    {'id': 2, 'nombre': 'Tuerca', 'precio': Decimal('0.50'), 'stock': None,
     'activo': False, 'alta': datetime.datetime(2024, 1, 2, tzinfo=UTC)},
    {'id': 3, 'nombre': 'Arandela', 'precio': Decimal('0.10'), 'stock': 0,
     'activo': True, 'alta': datetime.datetime(2024, 1, 3, tzinfo=UTC)},
]


MOMENT = datetime.datetime(2024, 6, 1, tzinfo=UTC)


@pytest.fixture
def store():
    return MemoryStore(RESOURCE, ROWS, generate={'alta': lambda: MOMENT})


@pytest.fixture
def handler(store):
    return ResourceHandler(RESOURCE, store)


def ids(handler, **params):
    query = parse_list(RESOURCE, [(k, [v]) for k, v in params.items()])
    return [r['id'] for r in handler.list(query).records]


class TestReading:
    def test_a_page_has_the_contract_size_and_says_there_is_more(self, handler):
        page = handler.list(parse_list(RESOURCE, []))

        assert [r['id'] for r in page.records] == [1, 2]
        assert page.count == 3 and page.has_next

    def test_a_limit_above_the_ceiling_is_cut_down(self, handler):
        assert len(handler.list(parse_list(RESOURCE, [('limit', ['50'])])).records) == 3

    @pytest.mark.parametrize('params, expected', [
        ({'id__in': '1,3'}, [1, 3]),
        ({'nombre__icontains': 'TU'}, [2]),
        ({'nombre__startswith': 'T'}, [1, 2]),
        ({'precio__lt': '1'}, [2, 3]),
        ({'stock__gt': '5'}, [1]),
        ({'stock__isnull': 'true'}, [2]),
        ({'activo': 'false'}, [2]),
        # NULL matches no comparison, so excluding one keeps it: the ORM's
        # meaning (NOT (stock > 5 AND stock IS NOT NULL)), not SQL's.
        ({'exclude__stock__gt': '5'}, [2, 3]),
        ({'search': 'ara'}, [3]),
        ({'ordering': '-precio', 'limit': '3'}, [1, 2, 3]),
        ({'ordering': 'precio', 'limit': '3'}, [3, 2, 1]),
    ])
    def test_each_lookup_means_what_the_orm_means(self, handler, params, expected):
        assert ids(handler, **params) == expected

    def test_values_go_out_in_their_wire_form(self, handler):
        record = handler.get('1')

        assert record['precio'] == '9.99'
        assert record['alta'] == '2024-01-01T00:00:00Z'

    def test_a_key_that_is_not_a_key_names_no_record(self, handler):
        with pytest.raises(NotFound):
            handler.get('not-a-number')

    def test_an_undeclared_filter_is_refused_not_ignored(self):
        with pytest.raises(QueryRefused) as caught:
            parse_list(RESOURCE, [('coste__lt', ['3'])])

        assert 'refused rather than ignored' in caught.value.errors['coste__lt'][0]


class TestWriting:
    def test_a_create_takes_defaults_and_ignores_read_only_fields(self, handler, store):
        created = handler.create({'nombre': 'Clavo', 'precio': '1.25', 'stock': 3,
                                  'alta': '1999-01-01T00:00:00Z', 'id': 99})

        assert created['activo'] is True          # the contract's default
        assert created['id'] == 4                  # the store assigned it
        # Never what the client wrote: what the store generates.
        assert store.get(4)['alta'] == MOMENT

    def test_a_create_says_everything_that_is_wrong_at_once(self, handler):
        with pytest.raises(InvalidInput) as caught:
            handler.create({'precio': 'cheap', 'stock': True})

        assert set(caught.value.errors) == {'nombre', 'precio', 'stock'}

    def test_a_patch_requires_nothing_and_cannot_move_the_record(self, handler, store):
        handler.update('1', {'id': 50, 'stock': 7}, partial=True)

        assert store.get(1)['stock'] == 7 and store.get(50) is None

    def test_a_decimal_sent_as_a_number_is_stored_by_its_text(self, handler, store):
        created = handler.create({'nombre': 'X', 'precio': 0.1})

        assert store.get(created['id'])['precio'] == Decimal('0.1')

    def test_a_naive_datetime_is_refused(self):
        class Evento(Resource, operations=['create']):
            id: int = Field(pk=True)
            cuando: datetime.datetime

        handler = ResourceHandler(contract_of(Evento), MemoryStore(contract_of(Evento)))
        with pytest.raises(InvalidInput, match='no offset'):
            handler.create({'cuando': '2024-01-01T10:00:00'})

    def test_delete_and_then_it_is_gone(self, handler):
        handler.delete('3')

        with pytest.raises(NotFound):
            handler.delete('3')


class TestTheStoreIsNotTrusted:
    def test_a_record_breaking_the_contract_is_never_sent(self, store):
        store._records[0]['nombre'] = 'x' * 50     # longer than max_length

        with pytest.raises(ContractViolation):
            ResourceHandler(RESOURCE, store).get('1')

    def test_a_read_only_field_nobody_fills_is_refused_up_front(self):
        # It would make every created record break the contract.
        with pytest.raises(ConfigurationError, match="generate={'alta'"):
            MemoryStore(RESOURCE)

    def test_a_text_key_the_server_cannot_assign_is_refused(self):
        class Etiqueta(Resource):
            slug: str = Field(pk=True)

        with pytest.raises(ConfigurationError, match='no next value'):
            MemoryStore(contract_of(Etiqueta))

    def test_a_duplicate_client_key_is_a_refusal(self):
        class Etiqueta(Resource, operations=['create']):
            slug: str = Field(pk=True, read_only=False)

        handler = ResourceHandler(contract_of(Etiqueta), MemoryStore(contract_of(Etiqueta)))
        handler.create({'slug': 'a'})
        with pytest.raises(InvalidInput, match='already exists'):
            handler.create({'slug': 'a'})

    def test_a_uuid_key_is_assigned(self):
        class Lote(Resource, operations=['create']):
            id: uuid.UUID = Field(pk=True)

        handler = ResourceHandler(contract_of(Lote), MemoryStore(contract_of(Lote)))
        assert uuid.UUID(handler.create({})['id'])


class TestEnumerationsAndLists:
    class Pedido(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True)
        estado: typing.Literal['abierto', 'cerrado'] = Field(default='abierto')
        notas: list[str] = Field(default=[])

    def handler(self, records=()):
        resource = contract_of(self.Pedido)
        return ResourceHandler(resource, MemoryStore(resource, records))

    def test_a_write_outside_the_choices_is_refused(self):
        with pytest.raises(InvalidInput) as caught:
            self.handler().create({'estado': 'perdido'})

        assert 'not one of abierto, cerrado' in caught.value.errors['estado'][0]

    def test_a_stored_value_outside_the_choices_is_never_sent(self):
        handler = self.handler([{'id': 1, 'estado': 'perdido', 'notas': []}])

        with pytest.raises(ContractViolation):
            handler.get('1')

    def test_a_list_holding_null_is_refused(self):
        with pytest.raises(InvalidInput, match='cannot hold null'):
            self.handler().create({'notas': ['a', None]})

    def test_defaults_apply_to_an_enumeration_and_a_list(self):
        handler = self.handler()
        first = handler.create({})
        handler.create({'notas': ['x']})

        assert first['estado'] == 'abierto' and first['notas'] == []
        assert handler.get(str(first['id']))['notas'] == []


class TestActions:
    class Pedido(Resource, operations=['get']):
        id: int = Field(pk=True)
        estado: typing.Literal['abierto', 'cerrado']

        @action(idempotent=True)
        def cerrar(self, motivo: str) -> 'Pedido': ...  # noqa: F821 -- read by name

        @action()
        def avisar(self) -> None: ...

    def handler(self, **implementations):
        resource = contract_of(self.Pedido)
        store = MemoryStore(resource, [{'id': 1, 'estado': 'abierto'}])
        implementations.setdefault('cerrar', lambda record, motivo: {'estado': 'cerrado'})
        implementations.setdefault('avisar', lambda record: None)
        return ResourceHandler(resource, store, actions=implementations)

    def test_an_action_stores_its_changes_and_returns_the_record(self):
        assert self.handler().act('1', 'cerrar', {'motivo': 'roto'})['estado'] == 'cerrado'

    def test_an_action_returning_nothing_answers_nothing(self):
        seen = []
        handler = self.handler(avisar=lambda record: seen.append(record['id']))

        assert handler.act('1', 'avisar', None) is None and seen == [1]

    def test_its_parameters_are_checked(self):
        with pytest.raises(InvalidInput, match='required'):
            self.handler().act('1', 'cerrar', {})

    def test_the_implementation_can_refuse(self):
        def cerrar(record, motivo):
            raise InvalidInput({'estado': ['ya está cerrado']})

        with pytest.raises(InvalidInput, match='ya está cerrado'):
            self.handler(cerrar=cerrar).act('1', 'cerrar', {'motivo': 'x'})

    def test_an_unknown_record_or_action_is_not_found(self):
        with pytest.raises(NotFound):
            self.handler().act('9', 'cerrar', {'motivo': 'x'})
        with pytest.raises(NotFound):
            self.handler().act('1', 'borrar', {})

    def test_a_declared_action_nobody_implemented_refuses_to_start(self):
        resource = contract_of(self.Pedido)
        with pytest.raises(ConfigurationError, match="no implementation for the action 'avisar'"):
            ResourceHandler(resource, MemoryStore(resource),
                            actions={'cerrar': lambda r, motivo: None})
