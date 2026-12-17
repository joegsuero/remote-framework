"""Twenty orders for one stock row at once: none gets a 409 that is not its own (P-15).

The demo sent 20 orders for the same item at once; some of them ran out of
the four attempts an action had to write it, and answered 409. Nothing was
oversold, but the shopper saw an error that was not theirs. Every loser
retried at once, so the same race was run again, and lost again. Now each
waits a random, growing moment first, and the limit is a time, not only a
count.
"""
import threading
import time

import pytest
from django.test import override_settings

from remote_framework import Field, Resource, action, contract_of, deadline
from remote_framework import handler as handling
from remote_framework.handler import Conflict, MemoryStore, ResourceHandler


class Existencia(Resource, operations=['get']):
    sku: str = Field(pk=True, read_only=False)
    cantidad: int = Field(ge=0)

    @action()
    def reservar(self, cantidad: int) -> 'Existencia': ...  # noqa: F821 -- read by name


RESOURCE = contract_of(Existencia)


class Slow(MemoryStore):
    """A store that takes as long as a database does, so requests overlap."""

    def get(self, pk):
        time.sleep(0.002)
        return super().get(pk)

    def update(self, pk, values, expected=None):
        time.sleep(0.002)
        return super().update(pk, values, expected)


def reservar(record, cantidad):
    return {'cantidad': record['cantidad'] - cantidad}


def served(store=None, **options):
    built = ResourceHandler(RESOURCE, store or Slow(RESOURCE, [{'sku': 'A', 'cantidad': 1000}]),
                            actions={'reservar': reservar})
    for name, value in options.items():
        setattr(built, name, value)
    return built


def at_once(handler, n):
    refused, ready = [], threading.Barrier(n)

    def one():
        ready.wait()
        try:
            handler.act('A', 'reservar', {'cantidad': 1})
        except Conflict:
            refused.append(1)
    threads = [threading.Thread(target=one) for _ in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return len(refused)


class TestAHotRow:
    @pytest.mark.parametrize('n', [20, 50])
    def test_every_order_gets_its_unit_and_none_a_409(self, n):
        handler = served()
        assert at_once(handler, n) == 0
        assert handler.get('A')['cantidad'] == 1000 - n

    def test_retrying_at_once_was_the_problem(self, monkeypatch):
        # Without the wait, the same twenty requests lose: this is the demo's 409.
        monkeypatch.setattr(handling, 'CONFLICT_PAUSE', (0.0, 0.0))
        handler = served(conflict_retries=3)
        assert at_once(handler, 20) > 0


class LosesEveryTime(MemoryStore):
    def update(self, pk, values, expected=None):
        if expected is not None:
            raise Conflict('changed')
        return super().update(pk, values, expected)


def always_losing(**options):
    return served(LosesEveryTime(RESOURCE, [{'sku': 'A', 'cantidad': 5}]), **options)


class TestWhenItStops:
    def test_it_waits_a_growing_random_moment_between_runs(self, monkeypatch):
        waits = []
        monkeypatch.setattr(handling, '_sleep', waits.append)
        with pytest.raises(Conflict, match='6 attempts'):
            always_losing(conflict_retries=5, conflict_patience=60).act(
                'A', 'reservar', {'cantidad': 1})

        first, longest = handling.CONFLICT_PAUSE
        assert len(waits) == 5
        assert all(0 <= wait <= min(longest, first * 2 ** i) for i, wait in enumerate(waits))

    def test_the_pause_grows_and_is_capped(self):
        first, longest = handling.CONFLICT_PAUSE
        drawn = [max(handling._conflict_pause(attempt) for _ in range(200))
                 for attempt in range(10)]
        assert drawn[0] <= first and drawn[3] > first
        assert max(drawn) <= longest

    def test_patience_bounds_it_in_time(self):
        started = time.monotonic()
        with pytest.raises(Conflict, match='nothing was written'):
            always_losing(conflict_retries=10_000, conflict_patience=0.05).act(
                'A', 'reservar', {'cantidad': 1})
        assert time.monotonic() - started < 0.5

    def test_no_patience_is_one_run(self, monkeypatch):
        monkeypatch.setattr(handling, '_sleep', lambda wait: pytest.fail('waited'))
        with pytest.raises(Conflict, match='1 attempts'):
            always_losing(conflict_patience=0).act('A', 'reservar', {'cantidad': 1})

    def test_it_never_waits_past_the_deadline(self, monkeypatch):
        waits = []
        monkeypatch.setattr(handling, '_sleep', waits.append)
        monkeypatch.setattr(handling, '_conflict_pause', lambda attempt: 5.0)
        with deadline(1.0), pytest.raises(Conflict, match='1 attempts'):
            always_losing(conflict_patience=60).act('A', 'reservar', {'cantidad': 1})
        assert waits == []

    def test_the_patience_comes_from_the_setting(self, monkeypatch):
        # Real waits of 0.1s against 0.25s of patience: two waits fit, a third does not.
        monkeypatch.setattr(handling, '_conflict_pause', lambda attempt: 0.1)
        with override_settings(REMOTE_MODEL_ACTION_CONFLICT_PATIENCE=0.25), \
                pytest.raises(Conflict, match='3 attempts'):
            always_losing().act('A', 'reservar', {'cantidad': 1})

    def test_the_default_runs_again_twenty_times(self, monkeypatch):
        monkeypatch.setattr(handling, '_sleep', lambda wait: None)
        monkeypatch.setattr(handling, '_conflict_pause', lambda attempt: 0.0)
        with pytest.raises(Conflict, match='21 attempts'):
            always_losing().act('A', 'reservar', {'cantidad': 1})
