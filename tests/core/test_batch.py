"""``batch=`` in a contract: many records in one request, all of them or none.

The conformance suite runs a batch through every server and store. Here is
what a batch promises beyond that: each record is served by the rules a single
write is -- caller, scope, hooks, business errors, idempotency -- and a failure
in one leaves nothing of the others.
"""
import asyncio
import dataclasses

import pytest

from remote_framework import (
    DomainError,
    Field,
    Resource,
    attempt_key,
    contract_of,
    request_context,
    request_key,
    service,
    with_the_write,
)
from remote_framework.conformance import Catalog
from remote_framework.context import calling_as, current_context
from remote_framework.exceptions import (
    ConfigurationError,
    ContractError,
    InvalidFilter,
    RemoteAPIError,
    RemotePermissionDenied,
    RemoteValidationError,
)
from remote_framework.handler import (
    AsyncMemoryStore,
    Conflict,
    InvalidInput,
    MemoryStore,
    NotAllowed,
    NotAuthenticated,
    NotFound,
    ResourceHandler,
    Store,
)
from remote_framework.idempotency import MemoryIdempotencyStore
from remote_framework.saga import journal, undo_later, undo_step
from remote_framework.testing import fake


class SoldOut(DomainError, status=409):
    left: int


@service(name='orders', version='v1')
class Orders:
    class Order(Resource, operations=['list', 'get', 'create', 'update', 'delete'], batch=3,
                errors={'create': [SoldOut], 'update': [SoldOut]}):
        id: int = Field(pk=True, filterable=['in'])
        customer: int = Field(default=7)
        units: int = Field(ge=1)
        note: str = Field(default='')
        secret: str | None = Field(default=None, write_only=True)


ORDER = contract_of(Orders.Order)
ROWS = [{'id': n, 'customer': 7 if n < 3 else 8, 'units': n, 'note': '', 'secret': None}
        for n in (1, 2, 3)]


def handler(store=None, **options):
    return ResourceHandler(ORDER, store or MemoryStore(ORDER, ROWS), **options)


def orders(*units):
    return {'records': [{'units': n} for n in units]}


class TestTheContract:
    @pytest.mark.parametrize('batch', [1, 0, -5, 1001, True, 2.5, '9'])
    def test_a_size_that_is_no_size_is_refused(self, batch):
        with pytest.raises(ContractError, match='from 2 to 1000'):
            class Bad(Resource, operations=['create'], batch=batch):
                id: int = Field(pk=True)

    def test_it_needs_something_to_write(self):
        with pytest.raises(ContractError, match='allows none of them'):
            class Read(Resource, operations=['list'], batch=5):
                id: int = Field(pk=True)

    def test_only_the_operations_it_allows_have_a_batch(self):
        @service(name='log', version='v1')
        class Log:
            class Entry(Resource, operations=['create'], batch=5):
                id: int = Field(pk=True)

        with fake(Log) as served:
            backend = served.client().backend
            model = served.client().Entry.objects.model
            with pytest.raises(RemoteAPIError) as caught:
                backend.batch(model, 'delete', [1])
        assert caught.value.status_code == 405


class TestAllOrNone:
    def test_a_body_that_is_no_batch_is_refused(self):
        served = handler()
        for body in ([], {}, {'records': []}, {'records': {}}, {'records': [{'units': 1}] * 4},
                     {**orders(1), 'force': True}):
            with pytest.raises(InvalidInput):
                served.batch('create', body)
        with pytest.raises(InvalidInput, match='this one holds 4: send it in several'):
            served.batch('create', orders(1, 1, 1, 1))
        assert len(served.store.records()) == 3

    def test_every_record_is_judged_before_any_is_written(self):
        served = handler()
        with pytest.raises(InvalidInput) as caught:
            served.batch('create', {'records': [{'units': 1}, {'units': 0, 'colour': 1}, 7]})

        assert caught.value.errors == {
            'record 1: colour': ['not a field of Order in this service'],
            'record 1: units': ['less than its minimum of 1 (ge)'],
            'record 2: non_field_errors': ['the body has to be a JSON object']}
        assert len(served.store.records()) == 3

    def test_an_update_says_which_record_and_names_each_once(self):
        served = handler()
        with pytest.raises(InvalidInput) as caught:
            served.batch('update', {'records': [
                {'id': 1, 'units': 5}, {'units': 5}, {'id': 1, 'units': 6}]})

        assert caught.value.errors == {
            'record 1: id': ['required: it says which record'],
            'record 2: id': ['also the key of record 0: name each once']}

    def test_a_delete_counts_the_records_there_were(self):
        assert handler().batch('delete', {'keys': [1, 1, 99]}) == {'count': 1}


class TestWhoMayWrite:
    def test_the_callers_of_an_operation_are_those_of_its_batch(self):
        guarded = dataclasses.replace(ORDER, callers={
            operation: ['shop'] for operation in ORDER.operations})
        served = ResourceHandler(guarded, MemoryStore(guarded, ROWS))
        for operation, body in (('create', orders(1)), ('delete', {'keys': [1]}),
                                ('update', {'records': [{'id': 1, 'units': 2}]})):
            with pytest.raises(NotAuthenticated):
                served.batch(operation, body)
            with calling_as('gateway'), pytest.raises(NotAllowed):
                served.batch(operation, body)
            with calling_as('shop'):
                assert served.batch(operation, body)

    def test_a_record_of_somebody_else_is_one_that_does_not_exist(self, settings):
        settings.REMOTE_MODEL_TRUST_IDENTITY_HEADERS = True
        scopes = {'Order': {'customer': lambda: current_context().user_id}}
        with fake(Orders, seed={'Order': ROWS}, scopes=scopes) as served, \
                request_context(user_id='7'):
            objects = served.client().Order.objects
            assert objects.bulk_update([{'id': n, 'note': 'mine'} for n in (1, 2, 3)],
                                       ['note']) == 2
            assert served.Order.store.get(3)['note'] == ''
            made = objects.bulk_create([{'units': 1}, {'units': 2, 'customer': 7}])
            assert [order.customer for order in made] == [7, 7]
            with pytest.raises(RemoteValidationError) as caught:
                objects.bulk_create([{'units': 1}, {'units': 2, 'customer': 8}])
            assert list(caught.value.error_dict) == ['record 1: customer']
            with pytest.raises(RemoteValidationError) as caught:
                objects.bulk_update([{'id': 1, 'customer': 8}], ['customer'])
            assert list(caught.value.error_dict) == ['record 0: customer']
            with request_context(user_id='8'):      # not the field's default
                order, = objects.bulk_create([{'units': 1}])
            assert order.customer == 8

    def test_a_delete_leaves_what_is_of_somebody_else(self):
        served = handler(scope={'customer': lambda: 7})
        assert served.batch('delete', {'keys': [1, 3]}) == {'count': 1}
        assert [r['id'] for r in served.store.records()] == [2, 3]


class Shop:
    """A create hook that reserves in another service and undoes it."""

    def __init__(self, stock=100):
        self.stock, self.log, self.keys, self.stored = stock, [], [], []

    def create(self, values):
        self.keys.append((attempt_key('reserve'), request_key()))
        if values['units'] > self.stock:
            raise SoldOut('not enough', left=self.stock)
        self.stock -= values['units']
        self.log.append(f"reserve {values['units']}")
        try:
            record = yield {**values, 'note': 'reserved'}
        except BaseException:
            self.stock += values['units']
            self.log.append(f"release {values['units']}")
            raise
        self.stored.append(record['id'])


class TestTheHooks:
    def test_each_record_goes_through_its_hook_around_one_write(self):
        shop = Shop()
        made = handler(hooks={'create': shop.create}).batch('create', orders(5, 6))

        assert [(r['units'], r['note']) for r in made['records']] == [
            (5, 'reserved'), (6, 'reserved')]
        assert shop.stored == [4, 5]
        assert shop.stock == 89

    def test_a_refused_record_undoes_the_hooks_before_it_and_nothing_is_written(self):
        shop = Shop(stock=10)
        with fake(Orders, seed={'Order': ROWS}, hooks={'Order': {'create': shop.create}}
                  ) as served:
            with pytest.raises(SoldOut, match='^record 2: not enough$') as caught:
                served.client().Order.objects.bulk_create([{'units': n} for n in (4, 3, 9)])
            assert served.client().Order.objects.count() == 3
        assert caught.value.left == 3
        assert shop.log == ['reserve 4', 'reserve 3', 'release 3', 'release 4']
        assert shop.stock == 10

    def test_a_write_the_store_refuses_undoes_every_hook(self):
        class Full(MemoryStore):
            def write_many(self, writes):
                raise InvalidInput({'units': ['the disk is full']})
        shop = Shop()
        with pytest.raises(InvalidInput):
            handler(Full(ORDER, ROWS), hooks={'create': shop.create}).batch(
                'create', orders(1, 2))
        assert shop.stock == 100 and shop.stored == []

    def test_each_record_has_keys_of_its_own_and_a_repeat_has_the_same(self):
        shop = Shop()
        served = handler(hooks={'create': shop.create})
        served.batch('create', orders(5, 5), 'import-1')
        (one, first), (two, second) = shop.keys

        assert one != two and first != second
        assert served._request('import-1', None, 'batch/create') not in (first, second)
        shop.keys.clear()
        # Not kept, so it runs again: the same request, other attempts.
        served.batch('create', orders(5, 5), 'import-1')
        assert [request for _, request in shop.keys] == [first, second]
        assert not {one, two} & {attempt for attempt, _ in shop.keys}

    def test_recorded_undos_run_once_for_a_batch_that_failed(self):
        undone = []

        @undo_step('release-batch', still_needed=lambda units: True)
        def release(units):
            undone.append(units)

        def hook(values):
            undo_later('release-batch', units=values['units'])
            if values['units'] == 9:
                raise InvalidInput({'units': ['too many']})
            return values
        served = handler(hooks={'create': hook})
        with pytest.raises(InvalidInput, match='record 1: units'):
            served.batch('create', orders(1, 9))
        assert undone == [9, 1]
        served.batch('create', orders(1, 2))
        assert undone == [9, 1] and journal().pending() == {}

    @pytest.mark.parametrize('undoes', [True, False])
    def test_a_batch_that_lost_a_race_decides_again_on_every_record(self, undoes):
        seen = []

        class Racing(MemoryStore):
            lost = False

            def write_many(self, writes):
                if not self.lost:
                    self.lost = True
                    self.update(2, {'units': 50})
                return super().write_many(writes)

        def undoing(record, changes):
            seen.append((record['units'], attempt_key('x')))
            yield {'units': record['units'] + changes['units']}

        def keeping(record, changes):
            seen.append((record['units'], attempt_key('x')))
            return {'units': record['units'] + changes['units']}
        served = handler(Racing(ORDER, ROWS), hooks={'update': undoing if undoes else keeping})

        assert served.batch('update', {'records': [
            {'id': 1, 'units': 1}, {'id': 2, 'units': 1}, {'id': 99, 'units': 1}]}
            ) == {'count': 2}
        assert [units for units, _ in seen] == [1, 2, 1, 50]
        assert [r['units'] for r in served.store.records()] == [2, 51, 3]
        assert len({key for _, key in seen}) == (4 if undoes else 2)

    def test_a_record_deleted_under_its_hook_is_not_written_and_the_hook_undoes(self):
        log = []

        class Racing(MemoryStore):
            def write_many(self, writes):
                self.delete(1)
                return super().write_many(writes)

        def refund(record):
            log.append(f"refund {record['id']}")
            try:
                yield
            except BaseException:
                log.append(f"charge {record['id']}")
                raise
        served = handler(Racing(ORDER, ROWS), hooks={'delete': refund})

        assert served.batch('delete', {'keys': [1, 2]}) == {'count': 1}
        assert log == ['refund 1', 'refund 2', 'charge 2', 'charge 1', 'refund 2']

    def test_a_step_with_the_write_that_fails_takes_the_whole_batch_back(self):
        ledger = []

        def hook(values):
            def step(record, connection):
                ledger.append(record['id'])
                if record['units'] == 9:
                    raise Conflict('the ledger is closed')
            with_the_write(step)
            return values
        served = handler(hooks={'create': hook})
        with pytest.raises(Conflict, match='the ledger is closed'):
            served.batch('create', orders(1, 9))
        assert ledger[:2] == [4, 5]
        assert len(served.store.records()) == 3

    def test_an_async_hook_and_store_serve_it_on_a_loop(self):
        log = []

        async def hook(values):
            await asyncio.sleep(0)
            record = yield values
            log.append(record['id'])
        served = handler(AsyncMemoryStore(ORDER, ROWS), hooks={'create': hook})

        assert 'AsyncMemoryStore.write_many' in served.asynchronous
        asyncio.run(served.abatch('create', orders(1, 2)))
        assert log == [4, 5]


class TestARepeat:
    def test_the_batch_is_answered_once(self):
        with fake(Orders, seed={'Order': ROWS}) as served:
            objects = served.client().Order.objects
            sent = [{'units': n} for n in range(1, 6)]
            first = objects.bulk_create(sent, idempotency_key='import-7')
            again = objects.bulk_create(sent, idempotency_key='import-7')

            assert [o.id for o in first] == [o.id for o in again] == [4, 5, 6, 7, 8]
            # Cut at other places it is another request: said, not run twice.
            with pytest.raises(RemoteValidationError, match='different request'):
                objects.bulk_create(sent, batch_size=2, idempotency_key='import-7')
            assert objects.count() == 8

    def test_a_write_only_value_inside_a_batch_is_not_hashed_unkeyed(self, caplog):
        served = handler(idempotency=MemoryIdempotencyStore())
        body = {'records': [{'units': 1}, {'units': 1, 'secret': 'hunter2'}]}
        served.batch('create', body, 'k')
        assert 'write-only' in caplog.text
        assert served._fingerprint(body, ('secret',)) is None
        assert served._fingerprint(orders(1), ('secret',)) is not None


class TestTheClient:
    @pytest.fixture
    def served(self):
        with fake(Orders, seed={'Order': ROWS}) as served:
            yield served

    def paths(self, served):
        return [call.path.rsplit('/v1/', 1)[1] for call in served.calls]

    def test_it_sends_as_many_together_as_the_contract_takes(self, served):
        served.client().Order.objects.bulk_create([{'units': 1}] * 7)
        assert self.paths(served) == ['orders/_batch_create/'] * 3
        served.calls.clear()
        served.client().Order.objects.bulk_create([{'units': 1}] * 3, batch_size=2)
        assert [len(call.body['records']) for call in served.calls] == [2, 1]
        with pytest.raises(ValueError, match='at least one'):
            served.client().Order.objects.bulk_create([{'units': 1}], batch_size=0)

    def test_it_splits_what_would_not_fit_in_a_body(self, served, settings):
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 1000
        made = served.client().Order.objects.bulk_create(
            [{'units': 1, 'note': 'ñ' * 60}] * 3)
        assert len(made) == 3
        assert [len(call.body['records']) for call in served.calls] == [2, 1]

    def test_a_queryset_changes_and_deletes_by_key(self, served):
        objects = served.client().Order.objects
        assert objects.filter(id__in=[1, 2]).update(note='x') == 2
        assert self.paths(served) == ['orders/', 'orders/_batch_update/']
        assert objects.filter(id__in=[]).update(note='x') == 0
        assert objects.all().update() == 0
        with pytest.raises(RemoteValidationError):
            objects.all().update(units=0)
        with pytest.raises(RemoteValidationError):
            objects.all().update(colour=1)

    def test_bulk_update_takes_records_and_writes_only_the_fields_named(self, served):
        objects = served.client().Order.objects
        records = list(objects.all())
        for record in records:
            record.note, record.units = f'n{record.id}', 77
        assert objects.bulk_update(records, ['note']) == 3
        assert [(r['note'], r['units']) for r in served.Order.store.records()] == [
            ('n1', 1), ('n2', 2), ('n3', 3)]
        with pytest.raises(ValueError, match='id says which record'):
            objects.bulk_update(records, ['id'])
        with pytest.raises(InvalidFilter, match='colour: not a field'):
            objects.bulk_update(records, ['colour'])
        assert objects.bulk_update([], ['note']) == 0

    def test_awaited(self, served):
        async def scenario():
            objects = served.async_client().Order.objects
            made = await objects.abulk_create([{'units': 1}] * 4)
            changed = await objects.filter(id__in=[1, 2]).aupdate(note='x')
            written = await objects.abulk_update([{'id': 1, 'units': 9}], ['units'])
            return len(made), changed, written
        assert asyncio.run(scenario()) == (4, 2, 1)

    def test_without_batch_each_record_is_a_request_and_the_answers_are_the_same(self):
        spec = contract_of(Catalog)
        alone = dataclasses.replace(spec, resources=[
            dataclasses.replace(spec.resources[0], batch=None, actions=())])
        with fake(alone) as served:
            objects = served.client().Product.objects
            sent = [{'sku': f'S-{n}', 'name': 'Pin', 'price': '1',
                     'created': '2024-05-01T00:00:00Z'} for n in range(3)]
            assert len(objects.bulk_create(sent)) == 3
            assert objects.all().update(stock=1) == 3
            assert objects.bulk_update([{'id': 1, 'stock': 5}, {'id': 99, 'stock': 5}],
                                       ['stock']) == 1

            async def awaited():
                again = served.async_client().Product.objects
                changed = await again.abulk_update(
                    [{'id': 2, 'stock': 6}, {'id': 99, 'stock': 6}], ['stock'])
                return changed, await again.all().aupdate(stock=2), await again.all().adelete()
            assert asyncio.run(awaited()) == (1, 3, 3)
            assert not [c for c in served.calls if '_batch_' in c.path]


class TestTheStore:
    def test_one_that_writes_one_at_a_time_cannot_serve_it(self):
        class Alone(Store):
            def update(self, pk, values, expected=None): ...

        with pytest.raises(ConfigurationError, match=r'Alone has no write_many\(\)'):
            handler(Alone())
        handler_ = ResourceHandler(dataclasses.replace(ORDER, batch=None), Alone())
        assert handler_.resource.batch is None

    def test_get_many_asks_one_by_one_unless_a_store_has_better(self):
        store = MemoryStore(ORDER, ROWS)
        assert [r['id'] for r in store.get_many([3, 99, 1])] == [3, 1]
        assert [r['id'] for r in asyncio.run(
            AsyncMemoryStore(ORDER, ROWS).get_many([3, 99, 1]))] == [3, 1]

    def test_a_missing_key_alone_is_still_a_404(self):
        with pytest.raises(NotFound):
            handler().update(99, {'units': 1}, partial=True)


def test_not_allowed_is_not_about_a_record():
    with fake(Orders, seed={'Order': ROWS},
              scopes={'Order': {'customer': lambda: None}}) as served:
        with pytest.raises(RemotePermissionDenied):
            served.client().Order.objects.bulk_create([{'units': 1}])
