"""Concurrent calls, and the request's context carried into threads and queues."""
import asyncio
import json
import threading
import time

import pytest

from remote_framework.concurrency import capture, fan_out, gather, restore
from remote_framework.context import current_context, request_context
from remote_framework.deadlines import current_deadline, deadline
from remote_framework.observability import TraceContext, current_trace, reset_trace, set_trace


def seen():
    """What a call running now would see."""
    budget = current_deadline()
    return {'tenant': current_context().tenant,
            'deadline': None if budget is None else round(budget.remaining()),
            'trace': None if current_trace() is None else current_trace().trace_id}


class TestFanOut:
    def test_every_call_runs_under_the_caller_context(self):
        trace = TraceContext.start()
        token = set_trace(trace)
        try:
            with request_context(tenant='acme'), deadline(30):
                results = fan_out(seen, seen, seen)
        finally:
            reset_trace(token)

        assert results == [{'tenant': 'acme', 'deadline': 30,
                            'trace': trace.trace_id}] * 3

    def test_a_plain_thread_pool_would_have_lost_it(self):
        # The trap this module exists for, pinned so nobody "simplifies" it.
        from concurrent.futures import ThreadPoolExecutor
        with request_context(tenant='acme'), ThreadPoolExecutor() as pool:
            assert pool.submit(seen).result()['tenant'] is None

    def test_the_calls_run_at_the_same_time(self):
        started = time.monotonic()
        fan_out(*[lambda: time.sleep(0.2)] * 4)

        assert time.monotonic() - started < 0.6

    def test_results_come_back_in_order_and_the_first_error_wins(self):
        assert fan_out(lambda: 1, lambda: 2) == [1, 2]

        finished = []

        def slow_ok():
            time.sleep(0.1)
            finished.append('ok')

        with pytest.raises(KeyError):
            fan_out(lambda: {}['x'], slow_ok, lambda: [][1])
        assert finished == ['ok']        # nothing left running behind the caller

    def test_nothing_to_do_is_no_threads(self):
        before = threading.active_count()
        assert fan_out() == [] and threading.active_count() == before


def test_gather_reads_alike_for_coroutines():
    async def one(value):
        await asyncio.sleep(0)
        return value, current_context().tenant

    async def scenario():
        with request_context(tenant='acme'):
            return await gather(one(1), one(2))

    assert asyncio.run(scenario()) == [(1, 'acme'), (2, 'acme')]


class TestAcrossAQueue:
    def test_capture_and_restore_round_trip_through_json(self):
        trace = TraceContext.start()
        token = set_trace(trace)
        try:
            with request_context(tenant='acme', user_id='7', correlation_id='abc'), \
                    deadline(20):
                message = json.dumps(capture())
        finally:
            reset_trace(token)

        with restore(json.loads(message)):
            assert current_context().tenant == 'acme'
            assert current_context().correlation_id == 'abc'
            assert current_trace().trace_id == trace.trace_id
            assert 0 < current_deadline().remaining() <= 20
        assert current_context().tenant is None and current_deadline() is None

    def test_credentials_in_the_context_never_reach_the_message(self):
        # Backend overrides and extra headers can hold tokens; a queue's
        # storage is no place for them.
        with request_context(tenant='acme', headers={'Authorization': 'Bearer sk-1'},
                             backend={'auth_config': {'token': 'sk-2'}}):
            message = json.dumps(capture())

        assert 'sk-1' not in message and 'sk-2' not in message

    def test_nothing_captured_restores_nothing(self):
        with restore(None):
            assert current_context().tenant is None and current_deadline() is None

    def test_a_spent_deadline_stays_spent(self):
        with restore({'deadline_ms': -500}):
            assert current_deadline().expired


class TestDeferredWork:
    """HALLAZGOS_PRODUCCION P-11: ``capture()`` always took the request's
    deadline, so deferred work started out of time and the app deleted
    ``deadline_ms`` by hand (ADR-044)."""

    def test_by_default_the_task_keeps_the_time_the_request_had_left(self):
        with deadline(5):
            assert 0 < capture()['deadline_ms'] <= 5000

    def test_deadline_false_leaves_the_requests_deadline_behind(self):
        with request_context(tenant='acme'), deadline(0.001):
            time.sleep(0.01)
            message = json.loads(json.dumps(capture(deadline=False)))

        assert 'deadline_ms' not in message and message['tenant'] == 'acme'
        with restore(message):
            assert current_deadline() is None

    def test_a_number_gives_the_task_a_budget_of_its_own(self):
        with deadline(0.001):
            time.sleep(0.01)
            message = capture(deadline=300)

        assert message['deadline_ms'] == 300_000
        with restore(message):
            assert 299 < current_deadline().remaining() <= 300

    def test_a_number_needs_no_deadline_in_the_request(self):
        assert capture(deadline=1.5)['deadline_ms'] == 1500

    @pytest.mark.parametrize('wrong', [0, -1, float('inf'), float('nan'), '30', None])
    def test_anything_else_is_refused(self, wrong):
        with pytest.raises(ValueError, match='True, False or a positive number'):
            capture(deadline=wrong)
