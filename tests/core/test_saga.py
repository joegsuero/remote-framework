"""Undo steps that outlive the process that took them (HALLAZGOS_PRODUCCION P-13, ADR-041).

An order's create reserves stock in another service, then the write fails.
The hook's own ``except`` undid the reservation in memory: when the undo
failed (the inventory down) or the process died first, the stock stayed
reserved and nothing gave it back.
"""
from __future__ import annotations

import json
import time

import pytest
from django.test import override_settings

from remote_framework import Field, Resource, contract_of, saga
from remote_framework.handler import InvalidInput, MemoryStore, ResourceHandler, attempt_key
from remote_framework.saga import (
    InMemoryUndoJournal,
    reconcile,
    undo_later,
    undo_step,
)


class Pedido(Resource, operations=['get', 'create']):
    id: int = Field(pk=True)
    sku: str = Field()
    cantidad: int = Field(ge=1)


PEDIDO = contract_of(Pedido)


class Inventory:
    """The other service: what is reserved, and whether it answers."""

    def __init__(self):
        self.reserved = 0
        self.down = False
        self.releases = []

    def reserve(self, quantity):
        self.reserved += quantity

    def release(self, quantity, key):
        if self.down:
            raise ConnectionError('inventory down')
        if key in self.releases:       # idempotent, as a keyed call is
            return
        self.releases.append(key)
        self.reserved -= quantity


INVENTORY = Inventory()
ORDERS: set = set()


@pytest.fixture(autouse=True)
def fresh():
    global INVENTORY
    INVENTORY = Inventory()
    ORDERS.clear()
    saga._JOURNALS.clear()
    saga._STEPS.clear()

    @undo_step('release-stock', still_needed=lambda order, **_: order not in ORDERS)
    def release(order, quantity, key):
        INVENTORY.release(quantity, key)
    yield
    saga._JOURNALS.clear()
    saga._STEPS.clear()


def journal():
    return saga.journal()


class FailingStore(MemoryStore):
    fails = True

    def create(self, values):
        if self.fails:
            raise InvalidInput({'pago': ['tarjeta rechazada']})
        created = super().create(values)
        ORDERS.add(created['id'])
        return created


def orders(hook, fails=True):
    store = FailingStore(PEDIDO)
    store.fails = fails
    return ResourceHandler(PEDIDO, store, hooks={'create': hook})


def reserving(values):
    undo_later('release-stock', order=1, quantity=values['cantidad'],
               key=attempt_key('release'))
    INVENTORY.reserve(values['cantidad'])
    yield values


class TestAFailedWriteUndoesWhatItRecorded:
    def test_the_recorded_undo_runs_when_the_write_fails(self):
        with pytest.raises(InvalidInput):
            orders(reserving).create({'sku': 'TRN-1', 'cantidad': 4})

        assert INVENTORY.reserved == 0
        assert journal().pending() == {}

    def test_a_committed_write_forgets_its_records_and_undoes_nothing(self):
        orders(reserving, fails=False).create({'sku': 'TRN-1', 'cantidad': 4})

        assert INVENTORY.reserved == 4
        assert journal().pending() == {}

    def test_a_hook_that_fails_after_its_step_undoes_it(self):
        def fails_after_reserving(values):
            yield from ()
            undo_later('release-stock', order=1, quantity=4, key='k')
            INVENTORY.reserve(4)
            raise InvalidInput({'pago': ['tarjeta rechazada']})
        with pytest.raises(InvalidInput):
            orders(fails_after_reserving, fails=False).create({'sku': 'TRN-1', 'cantidad': 4})

        assert INVENTORY.reserved == 0 and journal().pending() == {}

    def test_a_plain_function_hook_is_undone_too(self):
        def plain(values):
            undo_later('release-stock', order=1, quantity=4, key='k')
            INVENTORY.reserve(4)
            return values
        with pytest.raises(InvalidInput):
            orders(plain).create({'sku': 'TRN-1', 'cantidad': 4})

        assert INVENTORY.reserved == 0

    def test_steps_are_undone_last_first(self):
        undone = []

        @undo_step('note', still_needed=lambda **_: True)
        def note(name):
            undone.append(name)

        def two_steps(values):
            undo_later('note', name='first')
            undo_later('note', name='second')
            yield values
        with pytest.raises(InvalidInput):
            orders(two_steps).create({'sku': 'TRN-1', 'cantidad': 4})

        assert undone == ['second', 'first']

    def test_the_hook_handles_the_failure_before_the_recorded_undos_run(self):
        seen = []

        @undo_step('note', still_needed=lambda **_: True)
        def note(name):
            seen.append(name)

        def handles(values):
            undo_later('note', name='recorded')
            try:
                yield values
            except BaseException:
                seen.append('hook')
                raise
        with pytest.raises(InvalidInput):
            orders(handles).create({'sku': 'TRN-1', 'cantidad': 4})

        assert seen == ['hook', 'recorded']

    def test_what_fails_after_the_write_is_committed_undoes_nothing(self):
        # The order exists: releasing its stock would sell what is not there.
        def fails_after(values):
            undo_later('release-stock', order=1, quantity=4, key='k')
            INVENTORY.reserve(4)
            yield values
            raise RuntimeError('a notification failed')
        with pytest.raises(RuntimeError):
            orders(fails_after, fails=False).create({'sku': 'TRN-1', 'cantidad': 4})

        assert INVENTORY.reserved == 4 and journal().pending() == {}

    def test_the_undo_runs_with_a_budget_of_its_own(self):
        budgets = []

        @undo_step('note', still_needed=lambda **_: True)
        def note():
            from remote_framework.deadlines import remaining_time
            budgets.append(remaining_time())

        def hook(values):
            undo_later('note')
            yield values
        with override_settings(REMOTE_MODEL_COMPENSATION_GRACE=2.0), pytest.raises(InvalidInput):
            orders(hook).create({'sku': 'TRN-1', 'cantidad': 4})

        assert budgets and 0 < budgets[0] <= 2.0


class TestAnUndoThatFailsStaysRecorded:
    def test_it_is_kept_with_its_tries_and_the_write_still_answers_its_own_failure(self):
        INVENTORY.down = True
        with pytest.raises(InvalidInput):
            orders(reserving).create({'sku': 'TRN-1', 'cantidad': 4})

        (entry,) = journal().pending().values()
        assert INVENTORY.reserved == 4
        assert entry['step'] == 'release-stock' and entry['tries'] == 1

    def test_reconcile_gives_the_stock_back_once_the_service_answers(self):
        INVENTORY.down = True
        with pytest.raises(InvalidInput):
            orders(reserving).create({'sku': 'TRN-1', 'cantidad': 4})
        INVENTORY.down = False

        result = reconcile(older_than=0)

        assert (result.undone, result.failed) == (1, 0)
        assert INVENTORY.reserved == 0 and journal().pending() == {}

    def test_reconcile_counts_a_failure_and_keeps_the_record(self):
        INVENTORY.down = True
        with pytest.raises(InvalidInput):
            orders(reserving).create({'sku': 'TRN-1', 'cantidad': 4})

        result = reconcile(older_than=0)

        assert result.failed == 1
        assert next(iter(journal().pending().values()))['tries'] == 2


class TestReconcileAfterAProcessDied:
    """A dead process ran neither the undo nor the forgetting: the record is
    all that is left, and reconcile cannot tell which of the two it missed."""

    def record(self, order, age=1000.0):
        journal().add('e1', {'step': 'release-stock',
                             'arguments': {'order': order, 'quantity': 4, 'key': 'k'},
                             'recorded': time.time() - age, 'tries': 0})
        INVENTORY.reserve(4)

    def test_the_step_of_a_write_that_never_committed_is_undone(self):
        self.record(order=7)

        assert reconcile(older_than=0).undone == 1
        assert INVENTORY.reserved == 0

    def test_the_step_of_a_committed_write_is_left_alone(self):
        self.record(order=7)
        ORDERS.add(7)

        result = reconcile(older_than=0)

        assert (result.undone, result.not_needed) == (0, 1)
        assert INVENTORY.reserved == 4 and journal().pending() == {}

    def test_a_young_record_waits_it_may_belong_to_a_write_still_running(self):
        self.record(order=7, age=10)

        result = reconcile(older_than=300)

        assert (result.undone, result.waiting) == (0, 1)
        assert INVENTORY.reserved == 4

    def test_the_wait_defaults_to_the_setting(self):
        self.record(order=7, age=60)
        with override_settings(REMOTE_MODEL_UNDO_AFTER=30):
            assert reconcile().undone == 1

    def test_a_dry_run_runs_nothing(self):
        self.record(order=7)

        assert reconcile(older_than=0, dry_run=True).waiting == 1
        assert INVENTORY.reserved == 4

    def test_a_step_this_process_does_not_know_is_kept(self):
        journal().add('e1', {'step': 'unknown', 'arguments': {}, 'recorded': 0, 'tries': 0})

        assert reconcile(older_than=0).failed == 1
        assert 'e1' in journal().pending()


class TestMistakesShowOnTheFirstRequest:
    def test_undo_later_outside_a_hook_is_refused(self):
        with pytest.raises(RuntimeError, match='no hook is running'):
            undo_later('release-stock', order=1, quantity=1, key='k')

    def test_an_unknown_step_is_refused_before_the_step_is_taken(self):
        def hook(values):
            undo_later('nope')
            INVENTORY.reserve(4)
            yield values
        with pytest.raises(LookupError):
            orders(hook, fails=False).create({'sku': 'TRN-1', 'cantidad': 4})
        assert INVENTORY.reserved == 0

    def test_arguments_that_are_not_json_are_refused(self):
        def hook(values):
            undo_later('release-stock', order=object(), quantity=1, key='k')
            yield values
        with pytest.raises(TypeError, match='JSON'):
            orders(hook, fails=False).create({'sku': 'TRN-1', 'cantidad': 4})

    def test_an_argument_may_be_called_name(self):
        undone = []

        @undo_step('note', still_needed=lambda **_: True)
        def note(name):
            undone.append(name)

        def hook(values):
            undo_later('note', name='x')
            yield values
        with pytest.raises(InvalidInput):
            orders(hook).create({'sku': 'TRN-1', 'cantidad': 4})
        assert undone == ['x']

    def test_an_undo_step_needs_still_needed(self):
        with pytest.raises(TypeError, match='still_needed'):
            undo_step('x', still_needed=None)  # type: ignore[arg-type]

    def test_a_journal_that_cannot_be_written_refuses_before_the_step(self):
        class Down(InMemoryUndoJournal):
            def add(self, entry_id, data):
                raise ConnectionError('journal down')
        saga._JOURNALS[''] = Down()

        with pytest.raises(ConnectionError):
            orders(reserving, fails=False).create({'sku': 'TRN-1', 'cantidad': 4})
        assert INVENTORY.reserved == 0


class TestTheJournalSetting:
    def test_it_names_the_journal_once_per_process(self):
        with override_settings(
                REMOTE_MODEL_UNDO_JOURNAL='remote_framework.saga.InMemoryUndoJournal'):
            first = saga.journal()
            assert saga.journal() is first and isinstance(first, InMemoryUndoJournal)
            assert first is not saga._JOURNALS.get('')


class TestRedisJournal:
    @pytest.fixture
    def journal(self):
        fakeredis = pytest.importorskip('fakeredis')
        from remote_framework.redis import RedisUndoJournal
        return RedisUndoJournal(client=fakeredis.FakeRedis())

    def test_it_keeps_records_in_one_hash_under_the_prefix(self, journal):
        journal.add('e1', {'step': 's', 'arguments': {'a': 1}})

        assert journal.key == 'remote_framework:undo'
        assert journal.pending() == {'e1': {'step': 's', 'arguments': {'a': 1}}}
        assert json.loads(journal.cache.redis.hget('remote_framework:undo', 'e1'))['step'] == 's'

    def test_an_update_does_not_bring_back_a_removed_record(self, journal):
        journal.add('e1', {'tries': 0})
        journal.remove('e1')
        journal.update('e1', {'tries': 1})

        assert journal.pending() == {}

    def test_reconcile_runs_against_it(self, journal):
        journal.add('e1', {'step': 'release-stock', 'recorded': 0, 'tries': 0,
                           'arguments': {'order': 3, 'quantity': 2, 'key': 'k'}})
        INVENTORY.reserve(2)

        assert reconcile(older_than=0, store=journal).undone == 1
        assert journal.pending() == {} and INVENTORY.reserved == 0

    def test_a_redis_that_does_not_answer_refuses(self):
        pytest.importorskip('fakeredis')
        import redis

        from remote_framework.redis import RedisUndoJournal, SharedStoreUnavailable
        down = RedisUndoJournal(client=redis.Redis.from_url(
            'redis://127.0.0.1:1/0', socket_connect_timeout=0.2, socket_timeout=0.2))

        with pytest.raises(SharedStoreUnavailable):
            down.add('e1', {})
