"""A write sent twice under one ``Idempotency-Key`` runs once (task 7.1, ADR-028).

The client has always sent the key; until this, no server kept it, so a
retried reservation reserved twice. The handler is where the guarantee
lives, so every door has it; these tests drive the handler and the stores
directly, and ``tests/conformance`` drives the doors.
"""
import threading
from decimal import Decimal

import pytest

from remote_framework import Field, Resource, action, contract_of
from remote_framework.handler import (
    InvalidInput,
    KeyInUse,
    KeyReused,
    MemoryStore,
    ResourceHandler,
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

    def test_a_request_still_running_holds_its_key(self):
        entered, release = threading.Event(), threading.Event()

        def slow(record, cantidad):
            entered.set()
            release.wait(5)
            return {'reservada': record['reservada'] + cantidad}

        served = ResourceHandler(RESOURCE, MemoryStore(RESOURCE, [
            {'sku': 'TRN-1', 'cantidad': 10, 'reservada': 0}]), actions={'reservar': slow},
            idempotency=MemoryIdempotencyStore())
        first = threading.Thread(target=served.act, args=('TRN-1', 'reservar', {'cantidad': 1}),
                                 kwargs={'idempotency_key': 'k'})
        first.start()
        entered.wait(5)
        try:
            with pytest.raises(KeyInUse) as caught:
                served.act('TRN-1', 'reservar', {'cantidad': 1}, idempotency_key='k')
            assert caught.value.status == 409
        finally:
            release.set()
            first.join(5)
        assert served.act('TRN-1', 'reservar', {'cantidad': 1},
                          idempotency_key='k')['reservada'] == 1

    def test_an_answer_that_cannot_be_kept_does_not_fail_the_write(self, caplog):
        # The write happened: failing now would make the client retry it.
        class Forgetful(MemoryIdempotencyStore):
            def finish(self, key, fingerprint, result):
                raise ConnectionError('cache down')

        served = handler(idempotency=Forgetful())
        assert served.act('TRN-1', 'reservar', {'cantidad': 1},
                          idempotency_key='k')['reservada'] == 1
        assert 'could not be kept' in caplog.text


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
