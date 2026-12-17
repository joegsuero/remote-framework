"""An action never loses a concurrent write, on any store (ADR-024).

`ResourceHandler.act` used to read the record, run the implementation and
write what it returned, three steps with nothing tying them together. Two
reservations at once read the same value, and the second write erased the
first: a four-service shop sold the last unit thirty times over, and its
`reserved` column read 1 (microservices-demo, HALLAZGOS H-09).

Now the write is conditional on the record being what the implementation
saw, and the cycle runs again when it is not. The interleaving is forced
here rather than left to thread timing: the implementation itself writes to
the record behind the handler's back the first time it runs, which is
exactly what a concurrent request does.
"""
import threading
import time

import pytest

from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import Conflict, MemoryStore, ResourceHandler, Store
from remote_framework.server import DjangoStore
from tests.conformance.test_servers import PRODUCTO, contar, destino, rows, sqlalchemy_store
from tests.serverapp.models import Producto as Tabla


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


def take_one(record, motivo=''):
    """Like a reservation: decide on the stock read, write the stock left."""
    if record['stock'] < 1:
        from remote_framework.handler import InvalidInput
        raise InvalidInput({'stock': ['none left']})
    return {'stock': record['stock'] - 1}


def handler(store, implementation, retries=None):
    built = ResourceHandler(PRODUCTO, store, actions={'cerrar': implementation,
                                                       'destino': destino, 'contar': contar})
    built.conflict_retries = retries
    return built


class TestTheConditionalWrite:
    def test_it_writes_when_the_record_is_what_was_read(self, store):
        assert store.update(4, {'stock': 2}, expected={'stock': 3, 'estado': 'abierto'}
                            )['stock'] == 2

    def test_it_refuses_and_writes_nothing_when_the_record_changed(self, store):
        with pytest.raises(Conflict):
            store.update(4, {'stock': 2, 'activo': False}, expected={'stock': 99})
        assert (store.get(4)['stock'], store.get(4)['activo']) == (3, True)

    def test_a_null_is_compared_as_null(self, store):
        # `stock = NULL` is never true in SQL; it has to be IS NULL.
        assert store.update(2, {'stock': 1}, expected={'stock': None})['stock'] == 1

    def test_an_unknown_key_is_still_none_and_not_a_conflict(self, store):
        assert store.update(999, {'stock': 1}, expected={'stock': 3}) is None


class TestTheActionRunsAgain:
    def test_a_write_in_between_is_kept_and_the_action_decides_again(self, store):
        seen = []

        def take_one_interrupted(record, motivo=''):
            seen.append(record['stock'])
            if len(seen) == 1:
                # Another request reserves one while this one is deciding.
                store.update(4, {'stock': record['stock'] - 1})
            return take_one(record)

        after = handler(store, take_one_interrupted).act('4', 'cerrar', {'motivo': 'x'})

        # 3 -> the other request took one (2) -> this one, run again, took one.
        assert seen == [3, 2]
        assert after['stock'] == 1 and store.get(4)['stock'] == 1

    def test_it_answers_409_and_writes_nothing_after_its_last_attempt(self, store):
        calls = []

        def always_interrupted(record, motivo=''):
            calls.append(1)
            store.update(4, {'nombre': f'cambio {len(calls)}'})
            return {'stock': 0}

        with pytest.raises(Conflict, match='3 attempts'):
            handler(store, always_interrupted, retries=2).act('4', 'cerrar', {'motivo': ''})
        assert len(calls) == 3 and store.get(4)['stock'] == 3

    def test_the_decision_rests_on_fields_it_does_not_write(self, store):
        # The implementation writes `estado` but decided on `stock`: a change
        # to `stock` in between must still send it round again.
        seen = []

        def close_if_stocked(record, motivo=''):
            seen.append(record['stock'])
            if len(seen) == 1:
                store.update(4, {'stock': 0})
            return {'estado': 'cerrado' if record['stock'] else 'abierto'}

        handler(store, close_if_stocked).act('4', 'cerrar', {'motivo': ''})
        assert seen == [3, 0] and store.get(4)['estado'] == 'abierto'


def sqlalchemy_on_a_file(tmp_path):
    # Real threads need real connections: the suite's in-memory SQLite shares
    # one connection between threads, which SQLite does not allow at once.
    import sqlalchemy as sa

    from remote_framework.sqlalchemy_store import SQLAlchemyStore
    table = sqlalchemy_store().table
    engine = sa.create_engine(f'sqlite:///{tmp_path}/contention.sqlite3',
                              connect_args={'check_same_thread': False, 'timeout': 30})
    table.metadata.create_all(engine)
    store = SQLAlchemyStore(PRODUCTO, table, engine)
    for row in rows():
        store.create(row)
    return store


@pytest.mark.parametrize('build', [lambda tmp: memory(), sqlalchemy_on_a_file],
                         ids=['memory', 'sqlalchemy'])
def test_thirty_reservations_of_ten_units_confirm_ten(build, tmp_path):
    """The shop's failure, with real threads: exactly the stock, never more."""
    store = build(tmp_path)
    store.update(4, {'stock': 10})

    def slow_take(record, motivo=''):
        time.sleep(0.005)               # the latency of any real decision
        return take_one(record)

    served = handler(store, slow_take, retries=100)
    outcome, start = [], threading.Barrier(30)

    def one():
        start.wait()
        try:
            served.act('4', 'cerrar', {'motivo': ''})
            outcome.append('ok')
        except Exception as error:      # InvalidInput once it runs out
            outcome.append(type(error).__name__)

    threads = [threading.Thread(target=one) for _ in range(30)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcome.count('ok') == 10
    assert store.get(4)['stock'] == 0
    assert set(outcome) == {'ok', 'InvalidInput'}


class TestAStoreThatCannotWriteConditionally:
    class Plain(Store):
        def update(self, pk, values):
            return None

    def test_it_cannot_serve_an_action(self):
        with pytest.raises(ConfigurationError, match=r'expected.*erase the first'):
            ResourceHandler(PRODUCTO, self.Plain(),
                            actions={'cerrar': take_one, 'destino': destino, 'contar': contar})

    def test_it_still_serves_a_resource_without_actions(self):
        from remote_framework import Field, Resource, contract_of, service

        @service(name='simple', version='v1')
        class Simple:
            class Cosa(Resource):
                id: int = Field(pk=True)

        ResourceHandler(contract_of(Simple).resource('Cosa'), self.Plain())
