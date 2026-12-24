"""A batch where it meets a transport or a database: gRPC, and the unique values
and transactions of the SQL stores."""
import datetime
from decimal import Decimal

import pytest

pytest.importorskip('grpc')

from django.test import override_settings  # noqa: E402

from remote_framework import (  # noqa: E402
    DomainError,
    Field,
    Message,
    Resource,
    action,
    client,
    service,
)
from remote_framework.backends.grpc_backend import GrpcBackend  # noqa: E402
from remote_framework.binding.protobuf import make_lock  # noqa: E402
from remote_framework.conformance import PRODUCT, rows  # noqa: E402
from remote_framework.exceptions import (  # noqa: E402
    RemoteConflict,
    RemoteNotFound,
    RemoteValidationError,
)
from remote_framework.grpc_server import grpc_server  # noqa: E402
from remote_framework.handler import (  # noqa: E402
    InvalidInput,
    MemoryStore,
    ResourceHandler,
    Write,
    with_the_write,
)
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402
from tests.conformance.test_servers import (  # noqa: E402
    async_sqlalchemy_store,
    django_store,
    sqlalchemy_store,
)


class SoldOut(DomainError, status=409):
    left: int


class Price(Message):
    total: Decimal
    note: str | None


@service(name='orders', version='v1')
class Orders:
    class Order(Resource, operations=['list', 'get', 'create', 'update', 'delete'], batch=3,
                errors={'create': [SoldOut]}):
        ref: str = Field(pk=True, read_only=False, filterable=['in'])
        when: datetime.datetime | None = Field(default=None)
        units: int | None = Field(default=1, ge=1)
        tags: list[str] = Field(default=[])

        @action(batch=3, errors=[SoldOut])
        def take(self, units: int, tags: list[str] = []) -> 'Orders.Order': ...  # noqa: B006

        @action(batch=3)
        def price(self, times: int) -> Price: ...

        @action(batch=3, idempotent=True)
        def ping(self) -> None: ...


def take(record, units, tags):
    if units > record['units']:
        raise SoldOut('too many', left=record['units'])
    return {'units': record['units'] - units, 'tags': tags}


ACTIONS = {'take': take, 'ping': lambda record: None,
           'price': lambda record, times: Price(total=Decimal(times), note=None)}


@pytest.fixture
def orders():
    def sold_out(values):
        if values['units'] == 9:
            raise SoldOut('none left', left=0)
        return values
    lock = make_lock(Orders)
    server = grpc_server(Orders, {'Order': MemoryStore(Orders.Order)}, '127.0.0.1:0',
                         anonymous=True, lock=lock, hooks={'Order': {'create': sold_out}},
                         actions={'Order': ACTIONS})
    backend = GrpcBackend(Orders, base_url=f'grpc://127.0.0.1:{server.port}', lock=lock,
                          auth_method='none', max_retries=0,
                          circuit_breaker=NullCircuitBreaker())
    yield client(Orders, backend=backend).Order.objects
    backend.close()
    server.stop(0)


class TestOverGrpc:
    def test_it_writes_what_http_writes(self, orders):
        noon = datetime.datetime(2026, 5, 1, 12, tzinfo=datetime.timezone.utc)
        made = orders.bulk_create([{'ref': 'a', 'when': noon, 'tags': ['x', 'y']},
                                   {'ref': 'b'}, {'ref': 'c'}, {'ref': 'd', 'units': None}],
                                  idempotency_key='k')
        assert [(o.ref, o.when, o.units, o.tags) for o in made] == [
            ('a', noon, 1, ['x', 'y']), ('b', None, 1, []), ('c', None, 1, []),
            ('d', None, None, [])]
        assert orders.bulk_update([{'ref': 'a', 'when': None, 'tags': []},
                                   {'ref': 'zz', 'when': noon, 'tags': ['z']}],
                                  ['when', 'tags']) == 1
        first = orders.get(pk='a')
        # Emptied and nulled, and what was not named as it was.
        assert (first.when, first.tags, first.units) == (None, [], 1)
        assert orders.filter(ref__in=['a', 'b', 'zz']).delete() == 2
        assert orders.bulk_create([{'ref': 'a'}, {'ref': 'b'}, {'ref': 'c'}, {'ref': 'd'}][:2]
                                  )[1].ref == 'b'

    def test_its_errors_name_the_record(self, orders):
        with pytest.raises(SoldOut, match='^record 1: none left$'):
            orders.bulk_create([{'ref': 'a'}, {'ref': 'b', 'units': 9}])
        orders.bulk_create([{'ref': 'a'}])
        with pytest.raises(RemoteValidationError) as caught:
            orders.bulk_create([{'ref': 'b'}, {'ref': 'a'}])
        assert caught.value.error_dict == {
            'record 1: ref': ['a record with this key already exists']}
        assert orders.count() == 1

    def test_an_action_runs_on_many(self, orders):
        orders.bulk_create([{'ref': 'a', 'units': 5}, {'ref': 'b', 'units': 5}])
        assert [(o.ref, o.units, o.tags) for o in orders.bulk_act('take', [
            {'ref': 'b', 'units': 1, 'tags': ['x']}, {'ref': 'a', 'units': 0}])] == [
                ('b', 4, ['x']), ('a', 5, [])]
        assert [(p.total, p.note) for p in orders.bulk_act('price', [
            {'ref': 'a', 'times': 3}, {'ref': 'b', 'times': 4}])] == [
                (Decimal(3), None), (Decimal(4), None)]
        assert orders.bulk_act('ping', [{'ref': 'a'}]) is None
        with pytest.raises(SoldOut, match='^record 1: too many$') as caught:
            orders.bulk_act('take', [{'ref': 'a', 'units': 1}, {'ref': 'b', 'units': 9}])
        assert caught.value.left == 4
        with pytest.raises(RemoteNotFound, match='record 1'):
            orders.bulk_act('take', [{'ref': 'a', 'units': 1}, {'ref': 'zz', 'units': 1}])
        assert [o.units for o in orders.all()] == [5, 4]


STORES = {'django': django_store, 'sqlalchemy': sqlalchemy_store}


def product(sku, **more):
    return {'sku': sku, 'name': 'Pin', 'price': '1', 'created': '2024-05-01T00:00:00Z', **more}


@pytest.fixture(params=sorted(STORES))
def store(request, db):
    with override_settings(USE_TZ=True):
        yield STORES[request.param](rows())


def handler(store, **options):
    import dataclasses
    return ResourceHandler(dataclasses.replace(PRODUCT, actions=(), batch=10), store, **options)


class TestOverADatabase:
    def test_the_same_unique_value_twice_in_one_batch_is_a_400_and_none_is_written(self, store):
        served = handler(store)
        with pytest.raises(InvalidInput) as caught:
            served.batch('create', {'records': [product('Z-1'), product('Z-1')]})
        assert list(caught.value.errors) == ['record 1: sku']
        with pytest.raises(InvalidInput) as caught:
            served.batch('update', {'records': [{'id': 1, 'sku': 'Z-9'},
                                                {'id': 2, 'sku': 'B-1'}]})
        assert list(caught.value.errors) == ['record 1: sku']
        assert store.get(1)['sku'] == 'A-1'
        assert len(store.get_many(list(range(1, 20)))) == 5

    def test_a_step_that_fails_takes_back_the_whole_batch(self, store):
        seen = []

        def hook(values):
            def step(record, connection):
                seen.append((record['sku'], connection is not None))
                if record['sku'] == 'Z-2':
                    raise RuntimeError('no outbox')
            with_the_write(step)
            return values
        with pytest.raises(RuntimeError):
            handler(store, hooks={'create': hook}).batch(
                'create', {'records': [product('Z-1'), product('Z-2')]})
        assert seen == [('Z-1', True), ('Z-2', True)]
        assert store.get(6) is None

    def test_a_hook_decides_on_the_record_and_answers_the_one_stored(self, store):
        stored = []

        def double(record, changes):
            written = yield {'price': record['price'] * 2, **changes}
            stored.append((written['id'], written['price'], written['name']))
        assert handler(store, hooks={'update': double}).batch('update', {'records': [
            {'id': 4, 'name': 'x'}, {'id': 1, 'name': 'y'}]}) == {'count': 2}
        assert stored == [(4, Decimal('1.50'), 'x'), (1, Decimal('19.98'), 'y')]


def test_the_async_store_refuses_a_repeated_unique_value_whole(tmp_path):
    import asyncio

    async def scenario():
        store = await async_sqlalchemy_store(tmp_path / 'batch.sqlite3')
        with pytest.raises(InvalidInput) as caught:
            await handler(store).abatch('create', {'records': [product('Z-1'), product('Z-1')]})
        left = [r['id'] for r in await store.get_many([5, 6, 7])]
        answers = await store.write_many([Write(0, 'delete', 5), Write(1, 'delete', 5)])
        await store.engine.dispose()
        return list(caught.value.errors), left, answers
    assert asyncio.run(scenario()) == (['record 1: sku'], [5], [True, None])


def test_a_race_lost_every_time_is_a_409(monkeypatch):
    from remote_framework.handler import Conflict
    from remote_framework.testing import fake

    class Racing(MemoryStore):
        def write_many(self, writes):
            raise Conflict('again')
    monkeypatch.setattr('remote_framework.handler._conflict_pause', lambda attempt: 0.0)
    with fake(Orders, seed={'Order': [{'ref': 'a', 'when': None, 'units': 1, 'tags': []}]},
              hooks={'Order': {'update': lambda record, changes: changes}},
              actions={'Order': ACTIONS}) as served:
        served.Order.store.__class__ = Racing
        with pytest.raises(RemoteConflict, match='the record kept changing while'):
            served.client().Order.objects.bulk_update([{'ref': 'a', 'units': 2}], ['units'])


def test_an_action_that_answers_nothing_is_a_204_over_drf(db, settings):
    import types
    from dataclasses import replace

    from django.test import Client
    from django.urls import include, path

    from remote_framework import contract_of
    from remote_framework.conformance import Catalog
    from remote_framework.contract import ActionSpec
    from remote_framework.server import serve
    from tests.conformance.test_servers import Tabla

    settings.USE_TZ = True      # before the rows: Django 4.2 has it off by default
    django_store(rows())
    seen = []
    spec = replace(contract_of(Catalog), resources=[replace(PRODUCT, actions=[
        ActionSpec(name='ping', returns='nothing', batch=2)])])
    urls = types.ModuleType('nothing_urls')
    urls.urlpatterns = [path('', include(serve(
        spec, actions={'Product': {'ping': lambda record: seen.append(record['id'])}},
        Product=Tabla.objects.all())))]
    settings.ROOT_URLCONF = urls

    answer = Client().post('/v1/products/_batch_ping/', {'records': [{'id': 2}, {'id': 1}]},
                           content_type='application/json')

    assert (answer.status_code, answer.content, seen) == (204, b'', [2, 1])
