"""What a hook asks to write with the record is written with it, or neither is.

HALLAZGOS_PRODUCCION P-09: an outbox -- the event in the same transaction
as the order -- meant subclassing ``SQLAlchemyStore``, since a hook runs
outside the store's transaction. ``with_the_write(step)`` hands the store a
step it runs inside its own (ADR-044). Every store here, alike.
"""
import pytest

from remote_framework import Field, Resource, contract_of
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import MemoryStore, ResourceHandler, Store, with_the_write
from remote_framework.server import DjangoStore
from tests.conformance.test_servers import ACTIONS, PRODUCTO, rows, sqlalchemy_store
from tests.serverapp.models import Producto as Tabla

NUEVO = {'sku': 'Z-1', 'nombre': 'Nuevo', 'precio': '1.00', 'stock': 5,
         'alta': '2024-01-01T10:00:00Z'}


def memory():
    return MemoryStore(PRODUCTO, rows())


def django():
    for row in rows():
        Tabla.objects.create(**row)
    return DjangoStore(PRODUCTO, Tabla.objects.all())


STORES = {'memory': memory, 'sqlalchemy': sqlalchemy_store, 'django': django}


@pytest.fixture(params=sorted(STORES))
def store(request, db, settings):
    settings.USE_TZ = True
    return STORES[request.param]()


def handler(store, **hooks):
    return ResourceHandler(PRODUCTO, store, hooks=hooks, actions=ACTIONS['Producto'])


def broken(record, connection):
    raise RuntimeError('the outbox is full')


class TestTheStepRunsWithTheWrite:
    def test_a_create_runs_it_with_the_record_as_stored(self, store):
        seen = []

        def al_crear(values):
            with_the_write(lambda record, connection: seen.append(record))
            return values
        created = handler(store, create=al_crear).create(NUEVO)

        assert [record['id'] for record in seen] == [created['id']]

    def test_a_step_that_fails_takes_the_new_record_with_it(self, store):
        def al_crear(values):
            with_the_write(broken)
            return values

        with pytest.raises(RuntimeError, match='outbox is full'):
            handler(store, create=al_crear).create(NUEVO)

        assert store.get(6) is None, 'the record was written without its event'

    def test_a_step_that_fails_takes_the_change_back(self, store):
        def al_cambiar(record, values):
            with_the_write(broken)
            return values

        with pytest.raises(RuntimeError):
            handler(store, update=al_cambiar).update('4', {'stock': 1}, partial=True)

        assert store.get(4)['stock'] == 3

    def test_a_step_that_fails_keeps_the_record_a_delete_would_remove(self, store):
        def al_borrar(record):
            with_the_write(broken)

        with pytest.raises(RuntimeError):
            handler(store, delete=al_borrar).delete('4')

        assert store.get(4) is not None

    def test_a_delete_runs_it_with_the_record_as_it_was(self, store):
        seen = []

        def al_borrar(record):
            with_the_write(lambda record, connection: seen.append(record['sku']))
        handler(store, delete=al_borrar).delete('4')

        assert seen == ['B-2'] and store.get(4) is None

    def test_an_action_runs_it_once_even_when_a_conflict_runs_the_action_again(self, store):
        seen, runs = [], []

        def cerrar(record, motivo):
            runs.append(1)
            if len(runs) == 1:
                # What a concurrent request does: write behind the handler's back.
                store.update(4, {'stock': 2})
            with_the_write(lambda written, connection: seen.append(written['estado']))
            return {'estado': 'cerrado'}
        served = ResourceHandler(PRODUCTO, store, actions={**ACTIONS['Producto'],
                                                            'cerrar': cerrar})
        served.act('4', 'cerrar', {'motivo': ''})

        assert len(runs) == 2 and seen == ['cerrado']

    def test_a_generator_hook_asks_before_it_yields_and_not_after(self, store):
        def al_crear(values):
            with_the_write(lambda record, connection: None)
            yield values
            with_the_write(lambda record, connection: None)

        with pytest.raises(RuntimeError, match='after the write'):
            handler(store, create=al_crear).create(NUEVO)

    def test_a_write_the_hook_makes_itself_does_not_take_the_step(self, store):
        # The hook writes through the same store before handing its values
        # over: the step is for the handler's write, not for that one.
        seen = []

        def al_crear(values):
            with_the_write(lambda record, connection: seen.append(record['sku']))
            store.update(5, {'stock': 99})
            return values
        handler(store, create=al_crear).create(NUEVO)

        assert seen == ['Z-1']


class TestWhereThereIsNoWrite:
    def test_outside_a_hook_it_says_where_it_belongs(self):
        with pytest.raises(RuntimeError, match='Call it from one'):
            with_the_write(lambda record, connection: None)

    def test_a_store_that_cannot_run_it_refuses_the_write(self):
        class Nota(Resource, operations=['get', 'create']):
            id: int = Field(pk=True)
            texto: str
        nota = contract_of(Nota)

        class Plain(Store):
            def __init__(self):
                self.inner = MemoryStore(nota, [])

            def get(self, pk):
                return self.inner.get(pk)

            def create(self, values):
                return self.inner.create(values)

        def al_crear(values):
            with_the_write(lambda record, connection: None)
            return values

        with pytest.raises(ConfigurationError, match='runs_steps_with_the_write'):
            ResourceHandler(nota, Plain(), hooks={'create': al_crear}).create({'texto': 'x'})


class TestTheStoresConnection:
    def test_sqlalchemy_writes_the_event_in_the_same_transaction(self):
        import sqlalchemy as sa
        store = sqlalchemy_store()
        eventos = sa.Table('eventos', store.table.metadata,
                           sa.Column('id', sa.Integer, primary_key=True),
                           sa.Column('producto', sa.Integer, nullable=False))
        eventos.create(store.engine)

        def evento(record, connection):
            connection.execute(eventos.insert().values(producto=record['id']))

        def al_crear(values):
            with_the_write(evento)
            if values['sku'] == 'Z-2':
                with_the_write(broken)
            return values
        served = handler(store, create=al_crear)

        created = served.create(NUEVO)
        with pytest.raises(RuntimeError):
            served.create({**NUEVO, 'sku': 'Z-2'})

        with store.engine.connect() as connection:
            assert connection.execute(sa.select(eventos.c.producto)).scalars().all() \
                == [created['id']]
        assert store.get(created['id'] + 1) is None

    def test_django_writes_the_event_in_the_same_transaction(self, db, settings):
        settings.USE_TZ = True
        from tests.serverapp.models import Categoria
        store = django()

        def evento(record, connection):
            Categoria.objects.using(connection.alias).create(nombre=f'evento-{record["id"]}')

        def al_crear(values):
            with_the_write(evento)
            if values['sku'] == 'Z-2':
                with_the_write(broken)
            return values
        served = handler(store, create=al_crear)

        created = served.create(NUEVO)
        with pytest.raises(RuntimeError):
            served.create({**NUEVO, 'sku': 'Z-2'})

        assert list(Categoria.objects.values_list('nombre', flat=True)) \
            == [f'evento-{created["id"]}']
        assert not Tabla.objects.filter(sku='Z-2').exists()
