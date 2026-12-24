"""The framework-free server: a handler over the in-memory store.

Everything here runs with no web framework and no database, which is the
point of the handler: the same rules serve a Django table, a fake in a test,
and later an ASGI or WSGI app.
"""
import datetime
import typing
import uuid
from decimal import Decimal

import pytest

from remote_framework import Field, Message, Resource, action, contract_of
from remote_framework.binding.rest import QueryRefused, parse_list
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import (
    ContractViolation,
    HandlerError,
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
    stock: int | None = Field(filterable=['gt', 'isnull'])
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
            ResourceHandler(RESOURCE, MemoryStore(RESOURCE))

    def test_a_create_hook_may_be_what_fills_it(self):
        def dated(values):
            return dict(values, alta=MOMENT)

        built = ResourceHandler(RESOURCE, MemoryStore(RESOURCE), hooks={'create': dated})
        assert built.create({'nombre': 'Clavo', 'precio': '1'})['alta'].startswith('2024-06-01')
        with pytest.raises(ConfigurationError, match='nothing did'):
            MemoryStore(RESOURCE).create({'nombre': 'Clavo', 'precio': Decimal('1')})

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


class TestValueConstraints:
    """The handler refuses what the contract rules out, on the way in and out."""

    class Existencia(Resource, operations=['get', 'create', 'update']):
        sku: str = Field(pk=True, read_only=False, pattern=r'^[A-Z]{3}-[0-9]+$')
        cantidad: int = Field(ge=0)
        precio: Decimal = Field(gt=Decimal('0'))
        reservada: int = Field(read_only=True, initial=0)
        medidas: list[int] = Field(default=[], ge=1)

        @action()
        def reservar(self, cantidad: typing.Annotated[int, Field(ge=1)]) -> 'Existencia':  # noqa: F821
            ...

    def handler(self, store=None, **options):
        resource = contract_of(self.Existencia)
        store = store or MemoryStore(resource)
        reservar = options.pop('reservar', lambda record, cantidad: {
            'reservada': record['reservada'] + cantidad})
        return ResourceHandler(resource, store, actions={'reservar': reservar}, **options)

    def test_a_valid_write_passes(self):
        created = self.handler().create({'sku': 'TRN-1', 'cantidad': 0, 'precio': '0.01'})
        assert (created['cantidad'], created['precio']) == (0, '0.01')

    @pytest.mark.parametrize('body, field, message', [
        ({'cantidad': -1}, 'cantidad', 'less than its minimum of 0 (ge)'),
        ({'precio': '0'}, 'precio', 'not greater than 0 (gt)'),
        ({'precio': '-0.00001'}, 'precio', 'not greater than 0 (gt)'),
        ({'sku': 'trn-1'}, 'sku', 'not a match for its pattern'),
        ({'medidas': [3, 0]}, 'medidas', 'less than its minimum of 1'),
    ])
    def test_a_write_outside_the_constraints_is_refused(self, body, field, message):
        valid = {'sku': 'TRN-1', 'cantidad': 1, 'precio': '1'}
        with pytest.raises(InvalidInput) as caught:
            self.handler().create({**valid, **body})
        assert list(caught.value.errors) == [field]
        assert message in caught.value.errors[field][0]

    def test_a_partial_update_is_checked_as_well(self):
        handler = self.handler()
        handler.create({'sku': 'TRN-1', 'cantidad': 1, 'precio': '1'})
        with pytest.raises(InvalidInput, match='minimum of 0'):
            handler.update('TRN-1', {'cantidad': -5}, partial=True)

    def test_an_action_parameter_is_checked_before_the_implementation_runs(self):
        ran = []
        handler = self.handler(reservar=lambda record, cantidad: ran.append(cantidad))
        handler.create({'sku': 'TRN-1', 'cantidad': 1, 'precio': '1'})

        with pytest.raises(InvalidInput, match='minimum of 1'):
            handler.act('TRN-1', 'reservar', {'cantidad': 0})
        assert ran == []

    def test_a_stored_value_outside_the_constraints_is_not_sent(self):
        # The store is not trusted: a row written behind the service's back
        # is caught by the side that would have sent it.
        resource = contract_of(self.Existencia)
        store = MemoryStore(resource, [{'sku': 'TRN-1', 'cantidad': -3,
                                        'precio': Decimal('1'), 'reservada': 0,
                                        'medidas': ()}])
        with pytest.raises(ContractViolation):
            self.handler(store).get('TRN-1')

    def test_an_action_that_breaks_a_bound_is_not_sent(self):
        handler = self.handler(reservar=lambda record, cantidad: {'cantidad': -cantidad})
        handler.create({'sku': 'TRN-1', 'cantidad': 1, 'precio': '1'})
        with pytest.raises(ContractViolation):
            handler.act('TRN-1', 'reservar', {'cantidad': 2})


class TestInitialValues:
    """A read-only field starts where the contract says, on every create."""

    class Existencia(Resource, operations=['get', 'create', 'update']):
        sku: str = Field(pk=True, read_only=False)
        reservada: int = Field(read_only=True, initial=0)
        etiquetas: list[str] = Field(read_only=True, initial=['nueva'])

    def test_a_create_stores_the_initial_value_whatever_the_client_sent(self):
        resource = contract_of(self.Existencia)
        handler = ResourceHandler(resource, MemoryStore(resource))

        created = handler.create({'sku': 'TRN-1', 'reservada': 99})
        assert (created['reservada'], created['etiquetas']) == (0, ['nueva'])

    def test_an_update_leaves_it_where_it_is(self):
        resource = contract_of(self.Existencia)
        store = MemoryStore(resource, [{'sku': 'TRN-1', 'reservada': 4, 'etiquetas': ()}])

        updated = ResourceHandler(resource, store).update('TRN-1', {}, partial=True)
        assert updated['reservada'] == 4

    def test_the_memory_store_needs_no_generate_for_it(self):
        # Without `initial`, a read-only never-null field makes the handler
        # refuse to start unless something fills it.
        resource = contract_of(self.Existencia)
        assert MemoryStore(resource).unfilled() == []

    def test_a_create_hook_sees_it_and_may_set_another(self):
        resource = contract_of(self.Existencia)
        seen = []

        def apartar(values):
            seen.append(values['reservada'])
            return dict(values, reservada=2)

        handler = ResourceHandler(resource, MemoryStore(resource), hooks={'create': apartar})
        assert handler.create({'sku': 'TRN-1'})['reservada'] == 2
        assert seen == [0]


class Linea(Message):
    producto: int
    cantidad: int = Field(ge=1)
    precio: Decimal = Field(default=Decimal('0'))


class Direccion(Message):
    calle: str
    cp: str | None


class Cotizacion(Message):
    total: Decimal
    lineas: list[Linea]


class TestMessages:
    """A message is parsed field by field, stored whole and checked on the way out."""

    class Pedido(Resource, operations=['get', 'create', 'update']):
        id: int = Field(pk=True)
        lineas: list[Linea]
        envio: Direccion | None = Field(default=None)

        @action()
        def cotizar(self, recargo: Decimal = Decimal('0')) -> Cotizacion: ...

        @action()
        def agregar(self, linea: Linea) -> 'Pedido':  # noqa: F821
            ...

    @staticmethod
    def cotizar(record, recargo):
        total = sum(line['precio'] * line['cantidad'] for line in record['lineas']) + recargo
        return Cotizacion(total=total, lineas=[Linea(**line) for line in record['lineas']])

    @staticmethod
    def agregar(record, linea):
        return {'lineas': record['lineas'] + [linea]}

    def handler(self, **actions):
        resource = contract_of(self.Pedido)
        self.store = MemoryStore(resource)
        return ResourceHandler(resource, self.store, actions={
            'cotizar': actions.get('cotizar', self.cotizar),
            'agregar': actions.get('agregar', self.agregar)})

    def test_a_write_stores_python_values_and_answers_the_wire_form(self):
        handler = self.handler()
        created = handler.create({'lineas': [{'producto': 1, 'cantidad': 2, 'precio': '1.50'}],
                                  'envio': {'calle': 'Mayor 1'}})

        assert created['lineas'] == [{'producto': 1, 'cantidad': 2, 'precio': '1.50'}]
        assert created['envio'] == {'calle': 'Mayor 1', 'cp': None}
        stored = self.store.get(created['id'])
        assert stored['lineas'][0]['precio'] == Decimal('1.50')

    def test_an_implementation_that_edits_a_message_in_place_changes_nothing(self):
        # A message is a dict inside the record. With a shallow copy the edit
        # would reach the record the handler answers with when no changes are
        # returned: a change shown to the caller and never stored.
        def careless(record, linea):
            record['envio']['calle'] = 'Otra 9'
            record['lineas'][0]['cantidad'] = 7
        handler = self.handler(agregar=careless)
        created = handler.create({'lineas': [{'producto': 1, 'cantidad': 2}],
                                  'envio': {'calle': 'Mayor 1'}})
        answer = handler.act(str(created['id']), 'agregar',
                             {'linea': {'producto': 2, 'cantidad': 1}})

        assert answer['envio']['calle'] == 'Mayor 1'
        assert answer['lineas'][0]['cantidad'] == 2
        assert answer == handler.get(str(created['id']))

    def test_a_field_left_out_takes_its_default_or_null(self):
        created = self.handler().create({'lineas': [{'producto': 1, 'cantidad': 2}]})
        assert created['lineas'][0]['precio'] == '0'

    def test_every_problem_is_named_by_its_element_and_field(self):
        with pytest.raises(InvalidInput) as caught:
            self.handler().create({'lineas': [{'producto': 1, 'cantidad': 1},
                                              {'producto': 'x', 'cantidad': 0}],
                                   'envio': {'cp': None}})
        assert caught.value.errors == {
            'lineas': ['element 1: producto: not an integer; '
                       'cantidad: less than its minimum of 1 (ge)'],
            'envio': ['calle: required']}

    @pytest.mark.parametrize('value, expected', [
        ('Mayor 1', 'not a JSON object, as a Direccion is'),
        ({'calle': None}, 'calle: may not be null'),
    ])
    def test_a_value_that_is_not_one_is_refused(self, value, expected):
        with pytest.raises(InvalidInput) as caught:
            self.handler().create({'lineas': [], 'envio': value})
        assert caught.value.errors == {'envio': [expected]}

    def test_a_key_it_does_not_declare_is_refused(self):
        with pytest.raises(InvalidInput) as caught:
            self.handler().create({'lineas': [], 'envio': {'calle': 'A', 'piso': 3}})
        assert caught.value.errors == {
            'envio': ['piso: not a field of Direccion in this service']}

    def test_an_action_answers_with_its_message(self):
        handler = self.handler()
        pk = handler.create({'lineas': [{'producto': 1, 'cantidad': 2, 'precio': '1.5'}]})['id']

        answer = handler.act(pk, 'cotizar', {'recargo': '0.5'})
        assert answer == {'total': '3.5', 'lineas': [
            {'producto': 1, 'cantidad': 2, 'precio': '1.5'}]}

    def test_an_action_may_change_the_record_and_answer_too(self):
        def cotizar(record, recargo):
            return {'envio': {'calle': 'cotizado', 'cp': None}}, {'total': Decimal(1),
                                                                   'lineas': []}
        handler = self.handler(cotizar=cotizar)
        pk = handler.create({'lineas': []})['id']

        assert handler.act(pk, 'cotizar', {}) == {'total': '1', 'lineas': []}
        assert handler.get(pk)['envio'] == {'calle': 'cotizado', 'cp': None}

    def test_a_message_parameter_is_parsed_like_a_field(self):
        handler = self.handler()
        pk = handler.create({'lineas': []})['id']
        after = handler.act(pk, 'agregar', {'linea': {'producto': 7, 'cantidad': 1}})
        assert after['lineas'] == [{'producto': 7, 'cantidad': 1, 'precio': '0'}]
        with pytest.raises(InvalidInput, match='cantidad: less than'):
            handler.act(pk, 'agregar', {'linea': {'producto': 7, 'cantidad': 0}})

    @pytest.mark.parametrize('answer', [
        {'total': 'mucho', 'lineas': []},
        {'lineas': []},
        None,
        'nada',
    ])
    def test_an_answer_that_breaks_the_contract_is_not_sent(self, answer):
        handler = self.handler(cotizar=lambda record, recargo: answer)
        pk = handler.create({'lineas': []})['id']
        with pytest.raises(ContractViolation):
            handler.act(pk, 'cotizar', {})

    def test_a_stored_message_that_breaks_the_contract_is_not_sent(self):
        handler = self.handler()
        self.store.create({'id': 9, 'lineas': [{'producto': 1, 'cantidad': 0,
                                                'precio': Decimal(1)}], 'envio': None})
        with pytest.raises(ContractViolation):
            handler.get(9)

    def test_an_implementation_cannot_change_what_is_stored_behind_the_write(self):
        # It gets a copy: changing a line in place would skip the conditional
        # write, and every check that comes with it.
        def sneaky(record, linea):
            record['lineas'][0]['cantidad'] = 99
            return None
        handler = self.handler(agregar=sneaky)
        pk = handler.create({'lineas': [{'producto': 1, 'cantidad': 1}]})['id']
        handler.act(pk, 'agregar', {'linea': {'producto': 2, 'cantidad': 1}})
        assert handler.get(pk)['lineas'][0]['cantidad'] == 1

    def test_the_memory_store_hands_out_copies(self):
        handler = self.handler()
        pk = handler.create({'lineas': [{'producto': 1, 'cantidad': 1}]})['id']
        self.store.get(pk)['lineas'][0]['cantidad'] = 50
        self.store.records()[0]['lineas'].clear()
        assert handler.get(pk)['lineas'][0]['cantidad'] == 1


class TestHooks:
    """What happens on create, update and delete, between the contract and the store."""

    def test_a_create_hook_fills_what_the_server_decides(self, store):
        def precio_de_lista(values):
            return dict(values, precio=Decimal('1.00'))

        built = ResourceHandler(RESOURCE, store, hooks={'create': precio_de_lista})
        created = built.create({'nombre': 'Clavo', 'precio': '7'})
        assert created['precio'] == '1.00'

    def test_a_generator_hook_compensates_when_the_write_fails(self, store):
        log = []

        class Failing(MemoryStore):
            def create(self, values):
                raise RuntimeError('disk full')

        def reserve(values):
            log.append('reserved')
            try:
                yield values
            except RuntimeError:
                log.append('released')
                raise
            log.append('confirmed')

        failing = ResourceHandler(RESOURCE, Failing(RESOURCE, generate={'alta': lambda: MOMENT}),
                                  hooks={'create': reserve})
        with pytest.raises(RuntimeError, match='disk full'):
            failing.create({'nombre': 'Clavo', 'precio': '1'})
        assert log == ['reserved', 'released']

        log.clear()
        ResourceHandler(RESOURCE, store, hooks={'create': reserve}).create(
            {'nombre': 'Clavo', 'precio': '1'})
        assert log == ['reserved', 'confirmed']

    def test_a_hook_cannot_swallow_a_failed_write(self):
        class Failing(MemoryStore):
            def create(self, values):
                raise RuntimeError('disk full')

        def forgiving(values):
            try:
                yield values
            except RuntimeError:
                pass             # does not re-raise

        with pytest.raises(RuntimeError):
            ResourceHandler(RESOURCE, Failing(RESOURCE, generate={'alta': lambda: MOMENT}),
                            hooks={'create': forgiving}).create(
                {'nombre': 'Clavo', 'precio': '1'})

    def test_an_update_hook_decides_on_the_record_and_holds_only_if_unchanged(self, store):
        seen = []

        def solo_si_hay_stock(record, changes):
            seen.append(record['stock'])
            if len(seen) == 1:
                store.update(1, {'stock': 0})          # another request, in between
            if not record['stock']:
                raise InvalidInput({'stock': ['sin stock, no se cambia el precio']})
            return changes

        built = ResourceHandler(RESOURCE, store, hooks={'update': solo_si_hay_stock})
        with pytest.raises(InvalidInput, match='sin stock'):
            built.update('1', {'precio': '1'}, partial=True)
        assert seen == [10, 0] and store.get(1)['precio'] == Decimal('9.99')

    def test_a_delete_hook_sees_the_record_and_can_refuse(self, store):
        def solo_inactivos(record):
            if record['activo']:
                raise InvalidInput({'activo': ['desactívalo primero']})

        built = ResourceHandler(RESOURCE, store, hooks={'delete': solo_inactivos})
        with pytest.raises(InvalidInput):
            built.delete('1')
        built.delete('2')
        assert store.get(2) is None and store.get(1) is not None

    def test_an_unknown_hook_or_resource_is_refused(self, store):
        with pytest.raises(ConfigurationError, match="'crear'"):
            ResourceHandler(RESOURCE, store, hooks={'crear': lambda v: v})
        from remote_framework import service
        from remote_framework.serving import ContractApp

        @service(name='tienda', version='v1')
        class Tienda:
            Producto = Producto

        with pytest.raises(ConfigurationError, match='hooks for Prodcto'):
            ContractApp(Tienda, {'Producto': store}, anonymous=True,
                        hooks={'Prodcto': {'create': lambda v: v}})


class TestAnUndoAfterTheDeadline:
    """The code that undoes a failed write gets a budget of its own.

    The write usually fails because time ran out; under the spent deadline
    the undo was refused before it was sent, and the reservation leaked.
    """

    def test_the_code_after_the_yield_runs_under_a_fresh_budget(self, store):
        import time as clock

        from remote_framework.deadlines import deadline, remaining_time
        seen = []

        class Slow(MemoryStore):
            def create(self, values):
                clock.sleep(0.05)
                raise RuntimeError('timed out writing')

        def reserve(values):
            try:
                yield values
            except RuntimeError:
                seen.append(remaining_time())
                raise

        built = ResourceHandler(RESOURCE, Slow(RESOURCE, generate={'alta': lambda: MOMENT}),
                                hooks={'create': reserve})
        with deadline(0.01), pytest.raises(RuntimeError):
            built.create({'nombre': 'Clavo', 'precio': '1'})
        assert 4 < seen[0] <= 5

    def test_the_grace_is_a_setting(self, store):
        from django.test import override_settings

        from remote_framework.deadlines import deadline, remaining_time
        seen = []

        class Failing(MemoryStore):
            def create(self, values):
                raise RuntimeError('no')

        def reserve(values):
            try:
                yield values
            except RuntimeError:
                seen.append(remaining_time())
                raise

        built = ResourceHandler(RESOURCE, Failing(RESOURCE, generate={'alta': lambda: MOMENT}),
                                hooks={'create': reserve})
        with override_settings(REMOTE_MODEL_COMPENSATION_GRACE=0.5), deadline(30), \
                pytest.raises(RuntimeError):
            built.create({'nombre': 'Clavo', 'precio': '1'})
        assert 0 < seen[0] <= 0.5


class TestAnotherServicesFailure:
    """Errors from the generated client, escaping a hook or an action."""

    @pytest.mark.parametrize('error, status', [
        (lambda e: e.RemoteUnavailable('down', 503), 503),
        (lambda e: e.RemoteConnectionError('refused'), 503),
        (lambda e: e.UnresolvableHost('stopped'), 503),
        (lambda e: e.RemoteTimeout('slow'), 504),
        (lambda e: e.RemoteRateLimited('too many', 429, retry_after=2), 503),
        (lambda e: e.RemoteAuthenticationError('bad key', 401), 502),
        (lambda e: e.RemoteNotFound('gone', 404), 502),
    ])
    def test_it_is_answered_with_the_status_that_says_whose_fault_it_is(
            self, store, error, status):
        from remote_framework import exceptions

        def calls_out(values):
            raise error(exceptions)

        built = ResourceHandler(RESOURCE, store, hooks={'create': calls_out})
        with pytest.raises(HandlerError) as caught:
            built.create({'nombre': 'Clavo', 'precio': '1'})
        assert caught.value.status == status

    @pytest.mark.parametrize('error', [
        lambda e, r: e.RemoteRateLimited('too many', 429, retry_after=7),
        lambda e, r: e.RemoteUnavailable('busy', 503, retry_after=7),
        lambda e, r: r.CircuitOpen('open', retry_after=7),
    ])
    def test_the_wait_it_asked_for_goes_to_the_caller(self, store, error):
        from remote_framework import exceptions, resilience

        def calls_out(values):
            raise error(exceptions, resilience)

        built = ResourceHandler(RESOURCE, store, hooks={'create': calls_out})
        with pytest.raises(HandlerError) as caught:
            built.create({'nombre': 'Clavo', 'precio': '1'})
        assert (caught.value.status, caught.value.retry_after) == (503, 7)
        assert caught.value.dependency

    def test_its_400_is_this_requests_400_with_the_fields(self, store):
        from remote_framework.exceptions import RemoteValidationError

        def reserva(values):
            raise RemoteValidationError('no', 400, {'cantidad': ['solo hay 2']})

        built = ResourceHandler(RESOURCE, store, hooks={'create': reserva})
        with pytest.raises(InvalidInput) as caught:
            built.create({'nombre': 'Clavo', 'precio': '1'})
        assert caught.value.errors == {'cantidad': ['solo hay 2']}

    def test_its_409_is_a_409_and_not_a_reason_to_run_the_action_again(self):
        from remote_framework.exceptions import RemoteConflict

        class Cosa(Resource, operations=['get']):
            id: int = Field(pk=True)
            n: int

            @action()
            def tocar(self) -> 'Cosa': ...  # noqa: F821

        calls = []

        def tocar(record):
            calls.append(1)
            raise RemoteConflict('taken', 409)

        built = ResourceHandler(contract_of(Cosa), MemoryStore(contract_of(Cosa), [
            {'id': 1, 'n': 0}]), actions={'tocar': tocar})
        with pytest.raises(HandlerError) as caught:
            built.act('1', 'tocar', None)
        assert caught.value.status == 409 and calls == [1]


def test_a_memory_store_takes_the_resource_class_as_the_sqlalchemy_store_does():
    from remote_framework import service

    @service(name='tienda', version='v1')
    class Tienda:
        class Caja(Resource):
            id: int = Field(pk=True)

    assert MemoryStore(Tienda.Caja).resource == MemoryStore(
        contract_of(Tienda).resource('Caja')).resource


class Despacho(Resource, operations=['list', 'get', 'create', 'update', 'delete'],
               callers={'list': ['tienda', 'backoffice'], 'get': ['tienda', 'backoffice'],
                        'create': ['tienda'], 'update': ['backoffice'],
                        'delete': ['backoffice']}):
    id: int = Field(pk=True)
    destino: str = Field(max_length=20)

    @action(callers=['backoffice'])
    def cerrar(self) -> 'Despacho': ...  # noqa: F821 -- read by name


DESPACHO = contract_of(Despacho)


class TestWhoMayCall:
    """callers= is enforced where every door goes through: the handler."""

    @pytest.fixture
    def served(self):
        return ResourceHandler(DESPACHO, MemoryStore(DESPACHO, [{'id': 1, 'destino': 'Vigo'}]),
                               actions={'cerrar': lambda record: None})

    def test_a_named_caller_is_served(self, served):
        from remote_framework.context import calling_as
        with calling_as('tienda'):
            assert served.get('1')['destino'] == 'Vigo'
            assert served.create({'id': 2, 'destino': 'Lugo'})['id'] == 2
        with calling_as('backoffice'):
            assert served.act('1', 'cerrar', None)['id'] == 1
            served.delete('2')

    @pytest.mark.parametrize('call', [
        lambda h: h.list(parse_list(DESPACHO, [])),
        lambda h: h.get('1'),
        lambda h: h.create({'id': 2, 'destino': 'Lugo'}),
        lambda h: h.update('1', {'destino': 'Ourense'}),
        lambda h: h.delete('1'),
        lambda h: h.act('1', 'cerrar', None),
    ])
    def test_nobody_is_a_401_on_every_operation(self, served, call):
        with pytest.raises(HandlerError) as caught:
            call(served)
        assert caught.value.status == 401

    def test_another_caller_is_a_403_and_learns_nothing_of_the_list(self, served, caplog):
        from remote_framework.context import calling_as
        with calling_as('tienda'), pytest.raises(HandlerError) as caught:
            served.update('1', {'destino': 'Ourense'})

        assert caught.value.status == 403
        assert 'backoffice' not in str(caught.value)       # the caller is not told
        assert 'backoffice' in caplog.text                  # the operator is
        assert served.store.get(1)['destino'] == 'Vigo'

    def test_an_actions_own_callers_win_over_the_resources(self, served):
        from remote_framework.context import calling_as
        with calling_as('tienda'), pytest.raises(HandlerError) as caught:
            served.act('1', 'cerrar', None)
        assert caught.value.status == 403

    def test_the_refusal_comes_before_anything_else_is_looked_at(self, served):
        # A record that does not exist, a body the contract refuses: neither
        # is any of a refused caller's business. A 404 or a 400 here would
        # tell it which keys exist and what the resource holds.
        from remote_framework.context import calling_as
        with calling_as('otro'):
            for call in (lambda: served.get('999'), lambda: served.create({'nada': 1}),
                         lambda: served.act('999', 'cerrar', None),
                         lambda: served.get('not-a-key'),
                         lambda: served.act('not-a-key', 'cerrar', None)):
                with pytest.raises(HandlerError) as caught:
                    call()
                assert caught.value.status == 403

    def test_a_resource_that_names_nobody_is_open_as_before(self, store):
        assert ResourceHandler(RESOURCE, store).get('1')['id'] == 1
