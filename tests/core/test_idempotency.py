"""A write sent twice under one ``Idempotency-Key`` runs once.

The client has always sent the key; until this, no server kept it, so a
retried reservation reserved twice. The handler is where the guarantee
lives, so every door has it; these tests drive the handler and the stores
directly, and ``tests/conformance`` drives the doors.
"""
import dataclasses
import threading
import time
from decimal import Decimal

import pytest
from django.test import override_settings

from remote_framework import Field, Resource, action, contract_of, deadline
from remote_framework.handler import (
    InvalidInput,
    KeyInUse,
    KeyReused,
    MemoryStore,
    ResourceHandler,
    attempt_key,
)
from remote_framework.idempotency import (
    DjangoCacheIdempotencyStore,
    IdempotencyStoreFull,
    MemoryIdempotencyStore,
    store_for,
)


class Existencia(Resource, operations=['get', 'create']):
    sku: str = Field(pk=True, read_only=False)
    cantidad: int = Field(ge=0)
    reservada: int = Field(read_only=True, initial=0)

    @action()
    def reservar(self, cantidad: int) -> 'Existencia': ...  # noqa: F821 -- read by name


RESOURCE = contract_of(Existencia)


def reservar(record, cantidad):
    if record['cantidad'] - record['reservada'] < cantidad:
        raise InvalidInput({'cantidad': ['no hay tantas']})
    return {'reservada': record['reservada'] + cantidad}


def handler(idempotency=None, store=None):
    store = store or MemoryStore(RESOURCE, [{'sku': 'TRN-1', 'cantidad': 10, 'reservada': 0}])
    return ResourceHandler(RESOURCE, store, actions={'reservar': reservar},
                           idempotency=idempotency or MemoryIdempotencyStore())


class TestARepeatRunsOnce:
    def test_a_repeated_action_answers_the_first_answer_and_reserves_once(self):
        served = handler()
        first = served.act('TRN-1', 'reservar', {'cantidad': 3}, idempotency_key='k1')
        again = served.act('TRN-1', 'reservar', {'cantidad': 3}, idempotency_key='k1')

        assert first == again and first['reservada'] == 3
        assert served.get('TRN-1')['reservada'] == 3

    def test_without_a_key_every_request_runs(self):
        served = handler()
        served.act('TRN-1', 'reservar', {'cantidad': 3})
        served.act('TRN-1', 'reservar', {'cantidad': 3})

        assert served.get('TRN-1')['reservada'] == 6

    def test_a_repeated_create_creates_once(self):
        served = handler()
        body = {'sku': 'TRN-2', 'cantidad': 1}
        assert served.create(body, idempotency_key='k') == served.create(body, idempotency_key='k')

    def test_the_answer_kept_is_a_copy_the_caller_cannot_change(self):
        served = handler()
        first = served.act('TRN-1', 'reservar', {'cantidad': 1}, idempotency_key='k')
        first['reservada'] = 99
        again = served.act('TRN-1', 'reservar', {'cantidad': 1}, idempotency_key='k')
        again['reservada'] = 98
        assert served.act('TRN-1', 'reservar', {'cantidad': 1},
                          idempotency_key='k')['reservada'] == 1

    def test_a_handler_that_keeps_nothing_runs_every_time(self):
        served = ResourceHandler(RESOURCE, MemoryStore(RESOURCE, [
            {'sku': 'TRN-1', 'cantidad': 10, 'reservada': 0}]), actions={'reservar': reservar})
        served.act('TRN-1', 'reservar', {'cantidad': 2}, idempotency_key='k')
        served.act('TRN-1', 'reservar', {'cantidad': 2}, idempotency_key='k')
        assert served.get('TRN-1')['reservada'] == 4


class TestAKeyIsScoped:
    def test_the_same_key_from_another_caller_is_another_request(self):
        # One client's key never answers another's request.
        served = handler()
        served.act('TRN-1', 'reservar', {'cantidad': 2}, idempotency_key='k', caller='pedidos')
        served.act('TRN-1', 'reservar', {'cantidad': 2}, idempotency_key='k', caller='bff')
        assert served.get('TRN-1')['reservada'] == 4

    def test_the_same_key_on_another_record_or_action_is_another_request(self):
        served = handler()
        served.create({'sku': 'TRN-2', 'cantidad': 5}, idempotency_key='k')
        served.act('TRN-1', 'reservar', {'cantidad': 2}, idempotency_key='k')
        served.act('TRN-2', 'reservar', {'cantidad': 2}, idempotency_key='k')
        assert (served.get('TRN-1')['reservada'], served.get('TRN-2')['reservada']) == (2, 2)

    def test_a_key_sent_with_another_body_is_refused(self):
        served = handler()
        served.act('TRN-1', 'reservar', {'cantidad': 2}, idempotency_key='k')
        with pytest.raises(KeyReused) as caught:
            served.act('TRN-1', 'reservar', {'cantidad': 5}, idempotency_key='k')
        assert caught.value.status == 422
        assert served.get('TRN-1')['reservada'] == 2

    @pytest.mark.parametrize('key', ['', 'x' * 256, 'con\nsalto', 'ñandú'])
    def test_a_key_that_could_not_be_one_is_refused(self, key):
        with pytest.raises(InvalidInput, match='Idempotency-Key'):
            handler().act('TRN-1', 'reservar', {'cantidad': 1}, idempotency_key=key)


class TestAFailureKeepsNothing:
    def test_a_refused_request_runs_again_when_repeated(self):
        # Only an answer is kept: a refusal is computed again, so a repeat
        # after the stock arrives succeeds.
        store = MemoryStore(RESOURCE, [{'sku': 'TRN-1', 'cantidad': 1, 'reservada': 0}])
        served = handler(store=store)
        with pytest.raises(InvalidInput, match='no hay tantas'):
            served.act('TRN-1', 'reservar', {'cantidad': 3}, idempotency_key='k')
        store.update('TRN-1', {'cantidad': 5})

        assert served.act('TRN-1', 'reservar', {'cantidad': 3},
                          idempotency_key='k')['reservada'] == 3

    def test_an_answer_that_cannot_be_kept_does_not_fail_the_write(self, caplog):
        # The write happened: failing now would make the client retry it.
        class Forgetful(MemoryIdempotencyStore):
            def finish(self, key, fingerprint, result):
                raise ConnectionError('cache down')

        served = handler(idempotency=Forgetful())
        assert served.act('TRN-1', 'reservar', {'cantidad': 1},
                          idempotency_key='k')['reservada'] == 1
        assert 'could not be kept' in caplog.text


def slow_handler(wait=None, fail=False):
    """A handler whose reservation blocks until released, and the events to drive it."""
    entered, release = threading.Event(), threading.Event()
    runs = []

    def slow(record, cantidad):
        runs.append(cantidad)
        entered.set()
        release.wait(5)
        if fail:
            raise InvalidInput({'cantidad': ['payment refused']})
        return {'reservada': record['reservada'] + cantidad}

    served = ResourceHandler(RESOURCE, MemoryStore(RESOURCE, [
        {'sku': 'TRN-1', 'cantidad': 10, 'reservada': 0}]), actions={'reservar': slow},
        idempotency=MemoryIdempotencyStore())
    served.idempotency_wait = wait
    return served, entered, release, runs


def in_background(served):
    """The first request, still running when the test sends its repeat."""
    outcome = {}

    def first():
        try:
            outcome['answer'] = served.act('TRN-1', 'reservar', {'cantidad': 1},
                                           idempotency_key='k')
        except Exception as error:
            outcome['error'] = error
    thread = threading.Thread(target=first)
    thread.start()
    return thread, outcome


class TestARepeatWhileTheFirstRuns:
    """A client that timed out retries with its key
    while the first request is still running. A 409 then left a charge with no
    order the user could see; the repeat now waits for the first answer."""

    def test_the_repeat_waits_and_gets_the_first_answer_without_running_again(self):
        served, entered, release, runs = slow_handler(wait=5)
        thread, outcome = in_background(served)
        entered.wait(5)
        threading.Timer(0.2, release.set).start()

        again = served.act('TRN-1', 'reservar', {'cantidad': 1}, idempotency_key='k')

        thread.join(5)
        assert again == outcome['answer'] and again['reservada'] == 1
        assert runs == [1]

    def test_the_repeat_runs_itself_when_the_first_fails_while_it_waits(self):
        # A failure keeps nothing: the key is free again, and the repeat is
        # served as a request that never had a first copy would be.
        served, entered, release, runs = slow_handler(wait=5, fail=True)
        thread, outcome = in_background(served)
        entered.wait(5)
        threading.Timer(0.2, release.set).start()

        with pytest.raises(InvalidInput, match='payment refused'):
            served.act('TRN-1', 'reservar', {'cantidad': 1}, idempotency_key='k')
        thread.join(5)
        assert runs == [1, 1]
        assert isinstance(outcome['error'], InvalidInput)

    def test_once_the_wait_runs_out_it_is_a_409_that_says_when_to_ask_again(self):
        served, entered, release, _ = slow_handler(wait=0.1)
        thread, _ = in_background(served)
        entered.wait(5)
        try:
            with pytest.raises(KeyInUse) as caught:
                served.act('TRN-1', 'reservar', {'cantidad': 1}, idempotency_key='k')
            assert caught.value.status == 409
            assert caught.value.retry_after == 1
        finally:
            release.set()
            thread.join(5)
        assert served.act('TRN-1', 'reservar', {'cantidad': 1},
                          idempotency_key='k')['reservada'] == 1

    def test_the_wait_never_outlives_the_callers_deadline(self):
        served, entered, release, _ = slow_handler(wait=30)
        thread, _ = in_background(served)
        entered.wait(5)
        started = time.monotonic()
        try:
            with deadline(0.3), pytest.raises(KeyInUse):
                served.act('TRN-1', 'reservar', {'cantidad': 1}, idempotency_key='k')
            assert time.monotonic() - started < 2
        finally:
            release.set()
            thread.join(5)

    def test_a_wait_of_zero_answers_at_once(self):
        served, entered, release, _ = slow_handler()
        thread, _ = in_background(served)
        entered.wait(5)
        started = time.monotonic()
        try:
            with override_settings(REMOTE_MODEL_IDEMPOTENCY_WAIT=0), \
                    pytest.raises(KeyInUse):
                served.act('TRN-1', 'reservar', {'cantidad': 1}, idempotency_key='k')
            assert time.monotonic() - started < 1
        finally:
            release.set()
            thread.join(5)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class TestTheMemoryStore:
    def test_an_answer_is_kept_for_its_ttl(self):
        clock = Clock()
        kept = MemoryIdempotencyStore(ttl=10, clock=clock)
        assert kept.begin('a', 'f') == ('new', None)
        kept.finish('a', 'f', {'ok': 1})
        clock.now += 9
        assert kept.begin('a', 'f') == ('done', {'ok': 1})
        clock.now += 2
        assert kept.begin('a', 'f') == ('new', None)

    def test_a_request_that_died_frees_its_key_after_the_lease(self):
        clock = Clock()
        kept = MemoryIdempotencyStore(lease=5, clock=clock)
        kept.begin('a', 'f')
        assert kept.begin('a', 'f') == ('running', None)
        clock.now += 6
        assert kept.begin('a', 'f') == ('new', None)

    def test_a_full_store_refuses_a_new_key_rather_than_forget_an_answer(self):
        kept = MemoryIdempotencyStore(max_entries=1)
        kept.begin('a', 'f')
        kept.finish('a', 'f', None)
        with pytest.raises(IdempotencyStoreFull) as caught:
            kept.begin('b', 'f')
        assert caught.value.status == 503
        assert kept.begin('a', 'f') == ('done', None)


class TestTheDjangoCacheStore:
    @pytest.fixture
    def kept(self):
        from django.core.cache.backends.locmem import LocMemCache
        return DjangoCacheIdempotencyStore(cache=LocMemCache('idempotency', {}))

    def test_it_answers_as_the_memory_store_does(self, kept):
        assert kept.begin('a', 'f') == ('new', None)
        assert kept.begin('a', 'f') == ('running', None)
        assert kept.begin('a', 'g') == ('reused', None)
        kept.finish('a', 'f', {'reservada': Decimal('1')})
        assert kept.begin('a', 'f') == ('done', {'reservada': Decimal('1')})
        kept.abandon('a')
        assert kept.begin('a', 'f') == ('new', None)

    def test_a_key_that_expires_between_add_and_get_is_claimed_again(self, kept):
        class Racing:
            def __init__(self):
                self.adds = 0

            def add(self, key, value, timeout):
                self.adds += 1
                return self.adds > 1

            def get(self, key):
                return None

        kept._cache = Racing()
        assert kept.begin('a', 'f') == ('new', None)

    def test_it_serves_a_handler(self, kept):
        served = handler(idempotency=kept)
        served.act('TRN-1', 'reservar', {'cantidad': 4}, idempotency_key='k')
        served.act('TRN-1', 'reservar', {'cantidad': 4}, idempotency_key='k')
        assert served.get('TRN-1')['reservada'] == 4


class TestADoorsOption:
    def test_true_is_this_processs_store_and_false_is_none(self):
        assert isinstance(store_for(True), MemoryIdempotencyStore)
        assert store_for(False) is None

    def test_anything_else_has_to_be_a_store(self):
        with pytest.raises(TypeError, match='begin'):
            store_for('redis://cache')


class Pedido(Resource, operations=['get', 'create']):
    id: int = Field(pk=True)
    sku: str = Field()
    cantidad: int = Field(ge=1)


PEDIDO = contract_of(Pedido)


class Almacen(Resource, operations=['get']):
    sku: str = Field(pk=True, read_only=False)
    cantidad: int = Field(ge=0)
    reservada: int = Field(read_only=True, initial=0)

    @action()
    def reservar(self, cantidad: int) -> 'Almacen': ...  # noqa: F821 -- read by name

    @action()
    def liberar(self, cantidad: int) -> 'Almacen': ...  # noqa: F821 -- read by name


ALMACEN = contract_of(Almacen)


class Saga:
    """An order whose create reserves stock in another handler, then charges;
    a refused charge releases the reservation. The inventory keeps answers by
    key, as a real one behind HTTP does."""

    def __init__(self, key_for):
        self.inventory = ResourceHandler(
            ALMACEN, MemoryStore(ALMACEN, [{'sku': 'TRN-1', 'cantidad': 10, 'reservada': 0}]),
            actions={'reservar': reservar, 'liberar': lambda record, cantidad: {
                'reservada': record['reservada'] - cantidad}},
            idempotency=MemoryIdempotencyStore())
        self.charge_fails = True
        self.key_for = key_for

        def al_crear(values):
            self.inventory.act(values['sku'], 'reservar', {'cantidad': values['cantidad']},
                               idempotency_key=self.key_for('reservar'))
            try:
                if self.charge_fails:
                    raise InvalidInput({'pago': ['tarjeta rechazada']})
                yield values
            except BaseException:
                self.inventory.act(values['sku'], 'liberar', {'cantidad': values['cantidad']},
                                   idempotency_key=self.key_for('liberar'))
                raise

        self.orders = ResourceHandler(PEDIDO, MemoryStore(PEDIDO), hooks={'create': al_crear},
                                      idempotency=MemoryIdempotencyStore())

    def order(self):
        return self.orders.create({'sku': 'TRN-1', 'cantidad': 4}, idempotency_key='pedido-1')

    def reserved(self):
        return self.inventory.get('TRN-1')['reservada']


class TestAStepAHookUndoes:
    """A create that failed and was compensated,
    repeated under its key, got back the released reservation's answer and
    confirmed an order with no stock."""

    def test_a_key_derived_from_the_order_confirms_the_repeat_without_stock(self):
        # Why attempt_key exists: this is the trap, kept as a test so that the
        # guide's warning stays true.
        saga = Saga(lambda step: f'pedido-1-{step}')
        with pytest.raises(InvalidInput):
            saga.order()
        saga.charge_fails = False
        saga.order()
        assert saga.reserved() == 0

    def test_attempt_key_makes_the_repeat_reserve_again(self):
        saga = Saga(attempt_key)
        with pytest.raises(InvalidInput):
            saga.order()
        assert saga.reserved() == 0
        saga.charge_fails = False

        saga.order()

        assert saga.reserved() == 4

    def test_a_repeat_of_a_write_that_succeeded_does_not_run_its_steps_again(self):
        saga = Saga(attempt_key)
        saga.charge_fails = False
        assert saga.order() == saga.order()
        assert saga.reserved() == 4


class TestAttemptKey:
    def test_it_is_the_same_within_one_run_and_new_on_the_next(self):
        seen = []

        def remember(record, cantidad):
            seen.append(attempt_key('paso'))
            return {'reservada': record['reservada'] + cantidad}
        served = ResourceHandler(RESOURCE, MemoryStore(RESOURCE, [
            {'sku': 'TRN-1', 'cantidad': 10, 'reservada': 0}]), actions={'reservar': remember})

        served.act('TRN-1', 'reservar', {'cantidad': 1})
        served.act('TRN-1', 'reservar', {'cantidad': 1})

        assert len(set(seen)) == 2 and all(key.endswith('-paso') for key in seen)

    def test_it_stays_the_same_when_a_conflict_runs_the_action_again(self):
        # The cycle re-runs the action on a fresh record; a step it
        # already took must be answered, not taken twice.
        seen = []

        class Racing(MemoryStore):
            lost = False

            def update(self, pk, values, expected=None):
                if expected and not Racing.lost:
                    Racing.lost = True
                    super().update(pk, {'cantidad': 9})
                return super().update(pk, values, expected)

        def remember(record, cantidad):
            seen.append(attempt_key('paso'))
            return {'reservada': record['reservada'] + cantidad}
        served = ResourceHandler(RESOURCE, Racing(RESOURCE, [
            {'sku': 'TRN-1', 'cantidad': 10, 'reservada': 0}]), actions={'reservar': remember})

        served.act('TRN-1', 'reservar', {'cantidad': 1})

        assert len(seen) == 2 and seen[0] == seen[1]

    @pytest.mark.parametrize('undoes', [True, False])
    def test_an_update_that_undid_its_steps_takes_them_again_under_new_keys(self, undoes):
        # The hook lost a race and released what it had reserved: under the same
        # key the second reservation is answered with the first, released one.
        # A hook that undoes nothing must be answered, not reserve twice.
        seen = []

        class Racing(MemoryStore):
            lost = False

            def update(self, pk, values, expected=None):
                if expected and not self.lost:
                    self.lost = True
                    super().update(pk, {'reservada': 1})
                return super().update(pk, values, expected)

        def undoing(record, changes):
            seen.append(attempt_key('paso'))
            yield changes

        def keeping(record, changes):
            seen.append(attempt_key('paso'))
            return changes
        updatable = dataclasses.replace(RESOURCE, operations=['update'])
        served = ResourceHandler(updatable, Racing(updatable, [
            {'sku': 'TRN-1', 'cantidad': 10, 'reservada': 0}]),
            actions={'reservar': lambda record, cantidad: None},
            hooks={'update': undoing if undoes else keeping})

        assert served.update('TRN-1', {'cantidad': 9}, partial=True)['cantidad'] == 9
        assert len(seen) == 2 and (seen[0] != seen[1]) is undoes

    def test_two_steps_of_one_run_get_two_keys(self):
        keys = []

        def two(record, cantidad):
            keys.extend([attempt_key('a'), attempt_key('b')])
        served = ResourceHandler(RESOURCE, MemoryStore(RESOURCE, [
            {'sku': 'TRN-1', 'cantidad': 10, 'reservada': 0}]), actions={'reservar': two})
        served.act('TRN-1', 'reservar', {'cantidad': 1})
        assert keys[0] != keys[1]

    def test_outside_a_write_it_says_where_it_belongs(self):
        with pytest.raises(RuntimeError, match='from a hook or an action'):
            attempt_key('paso')

    def test_it_needs_the_name_of_the_step(self):
        with pytest.raises(TypeError, match='name of the step'):
            attempt_key('')

    def test_it_is_public(self):
        import remote_framework
        assert remote_framework.attempt_key is attempt_key
