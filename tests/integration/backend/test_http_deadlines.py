"""Deadlines as the HTTP backend honours them.

`tests/core/test_deadlines.py` covers the budget object. What matters here is
that the budget actually binds: it clamps the socket timeout, it stops retries
that no longer fit, it refuses to send once spent, and it travels to the callee.
"""
import pytest
import responses
from django.test import override_settings
from requests.exceptions import ConnectionError as RequestsConnectionError

from remote_framework.backends.http import HttpBackend
from remote_framework.deadlines import (
    DEADLINE_HEADER,
    Deadline,
    DeadlineExceeded,
    deadline,
)
from remote_framework.exceptions import RemoteConnectionError
from remote_framework.resilience import CircuitBreaker, NullCircuitBreaker
from tests.models import FakeProduct

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'
SERVICE = 'http://testserver'
EMPTY_PAGE = {'count': 0, 'results': []}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


def build_backend(**kwargs):
    kwargs.setdefault('base_url', BASE_URL)
    kwargs.setdefault('timeout', 30)
    kwargs.setdefault('max_retries', 3)
    kwargs.setdefault('circuit_breaker', NullCircuitBreaker())
    backend = HttpBackend(**kwargs)
    backend.retry_backoff = 0
    return backend


@pytest.fixture
def backend():
    return build_backend()


@pytest.fixture
def recorded_timeouts(backend):
    """Capture the socket timeout handed to `requests` on every send."""
    seen = []
    original = backend.session.request

    def spy(method, url, **kwargs):
        seen.append(kwargs.get('timeout'))
        return original(method, url, **kwargs)

    backend.session.request = spy
    return seen


def budget(seconds, clock):
    return Deadline.after(seconds, time_source=clock)


class TestTheSocketTimeoutIsClamped:
    @responses.activate
    def test_without_a_deadline_the_configured_timeout_is_used(
            self, backend, recorded_timeouts):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert recorded_timeouts == [30]

    @responses.activate
    def test_a_tighter_deadline_wins(self, backend, recorded_timeouts, clock):
        # Without this clamp the deadline would be advisory: a 30-second
        # timeout under a 2-second budget still holds the thread for 30.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with deadline(budget(2.0, clock)):
            backend.list(FakeProduct)

        assert recorded_timeouts == [pytest.approx(2.0)]

    @responses.activate
    def test_a_looser_deadline_does_not_extend_the_timeout(
            self, backend, recorded_timeouts, clock):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with deadline(budget(600.0, clock)):
            backend.list(FakeProduct)

        assert recorded_timeouts == [30]

    @responses.activate
    def test_each_attempt_gets_what_is_left_not_the_original(
            self, backend, recorded_timeouts, clock):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with deadline(budget(10.0, clock)):
            clock.advance(4.0)
            backend.list(FakeProduct)

        assert recorded_timeouts == [pytest.approx(6.0), pytest.approx(6.0)]


class TestASpentBudgetSendsNothing:
    @responses.activate
    def test_an_expired_deadline_refuses_before_the_first_byte(
            self, backend, clock):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        d = budget(1.0, clock)
        with deadline(d):
            clock.advance(2.0)

            with pytest.raises(DeadlineExceeded):
                backend.list(FakeProduct)

        assert len(responses.calls) == 0

    @responses.activate
    def test_the_refusal_is_not_flattened_into_a_connection_error(
            self, backend, clock):
        # DeadlineExceeded promises nothing was sent. RemoteConnectionError
        # promises the opposite -- that the server may have acted.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        d = budget(1.0, clock)
        with deadline(d):
            clock.advance(2.0)

            with pytest.raises(DeadlineExceeded):
                backend.create(FakeProduct, {'name': 'x'})

    @responses.activate
    def test_it_is_never_retried(self, backend, clock):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        d = budget(1.0, clock)
        with deadline(d):
            clock.advance(2.0)
            with pytest.raises(DeadlineExceeded):
                backend.list(FakeProduct)

        assert len(responses.calls) == 0


class TestRetriesRespectTheBudget:
    @responses.activate
    def test_a_backoff_that_does_not_fit_ends_the_retries(self, clock):
        # Sleeping out the remainder of a budget only to fail is worse than
        # failing now: the caller could have been doing something else.
        backend = build_backend(max_retries=5)
        # Pinned, not just configured high: full jitter draws the delay from
        # [0, base], so a real backoff would occasionally fit inside the
        # budget and this would pass or fail on the dice.
        backend._retry_delay = lambda attempt: 10.0
        for _ in range(6):
            responses.add(responses.GET, LIST_URL,
                          body=RequestsConnectionError())

        with deadline(budget(0.5, clock)), pytest.raises(RemoteConnectionError,
                                                        match='deadline'):
            backend.list(FakeProduct)

        assert len(responses.calls) == 1

    @responses.activate
    def test_retries_still_happen_when_there_is_room(self, clock):
        backend = build_backend(max_retries=2)
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with deadline(budget(60.0, clock)):
            assert backend.list(FakeProduct)['count'] == 0

        assert len(responses.calls) == 2

    @responses.activate
    def test_cutting_retries_short_keeps_the_transport_error_type(self, clock):
        # Something *was* sent, so whether the server acted is unknown -- and
        # that ambiguity is exactly what the connection-error family means.
        backend = build_backend(max_retries=5)
        # Pinned, not just configured high: full jitter draws the delay from
        # [0, base], so a real backoff would occasionally fit inside the
        # budget and this would pass or fail on the dice.
        backend._retry_delay = lambda attempt: 10.0
        for _ in range(6):
            responses.add(responses.GET, LIST_URL,
                          body=RequestsConnectionError())

        with deadline(budget(0.5, clock)):
            with pytest.raises(RemoteConnectionError) as exc_info:
                backend.list(FakeProduct)

        assert not isinstance(exc_info.value, DeadlineExceeded)


class TestPropagation:
    @responses.activate
    def test_the_remaining_budget_goes_on_the_wire(self, backend, clock):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with deadline(budget(2.5, clock)):
            backend.list(FakeProduct)

        assert responses.calls[0].request.headers[DEADLINE_HEADER] == '2500'

    @responses.activate
    def test_the_callee_is_told_what_is_left_not_what_was_asked_for(
            self, backend, clock):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with deadline(budget(10.0, clock)):
            clock.advance(7.0)
            backend.list(FakeProduct)

        assert responses.calls[0].request.headers[DEADLINE_HEADER] == '3000'

    @responses.activate
    def test_nothing_is_sent_when_there_is_no_deadline(self, backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert DEADLINE_HEADER not in responses.calls[0].request.headers

    @responses.activate
    @override_settings(REMOTE_MODEL_PROPAGATE_DEADLINE=False)
    def test_propagation_can_be_switched_off(self, clock):
        # For a callee that rejects unknown headers.
        backend = build_backend()
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with deadline(budget(2.0, clock)):
            backend.list(FakeProduct)

        assert DEADLINE_HEADER not in responses.calls[0].request.headers

    @responses.activate
    @override_settings(REMOTE_MODEL_DEADLINE_HEADER='grpc-timeout-ms')
    def test_the_header_name_is_configurable(self, clock):
        backend = build_backend()
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with deadline(budget(2.0, clock)):
            backend.list(FakeProduct)

        assert responses.calls[0].request.headers['grpc-timeout-ms'] == '2000'

    @responses.activate
    def test_each_retry_carries_a_fresh_value(self, clock):
        # The callee must be told what is left now, not what was left when the
        # first attempt went out and failed.
        backend = build_backend(max_retries=1)
        original = backend.session.request

        def slow(method, url, **kwargs):
            clock.advance(1.5)
            return original(method, url, **kwargs)

        backend.session.request = slow
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with deadline(budget(10.0, clock)):
            backend.list(FakeProduct)

        sent = [call.request.headers[DEADLINE_HEADER]
                for call in responses.calls]
        assert sent == ['10000', '8500']

    @responses.activate
    def test_the_header_does_not_leak_into_later_requests(
            self, backend, clock):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with deadline(budget(2.0, clock)):
            backend.list(FakeProduct)
        backend.list(FakeProduct)

        assert DEADLINE_HEADER in responses.calls[0].request.headers
        assert DEADLINE_HEADER not in responses.calls[1].request.headers


class TestTheBreakerIsNotBlamed:
    @responses.activate
    def test_a_spent_budget_does_not_count_as_the_service_failing(self, clock):
        breaker = CircuitBreaker(failure_threshold=2, reset_timeout=30.0)
        backend = build_backend(circuit_breaker=breaker)

        d = budget(1.0, clock)
        with deadline(d):
            clock.advance(2.0)
            for _ in range(5):
                with pytest.raises(DeadlineExceeded):
                    backend.list(FakeProduct)

        # The breaker never even hears about the service: the budget is checked
        # before the gate, so a request that was never sent leaves no opinion
        # about whether the host is healthy.
        assert breaker.snapshot() == {}

    @responses.activate
    def test_a_spent_budget_does_not_burn_the_half_open_trial(self, clock):
        # The trial is the one chance a recovering service gets. Losing it to
        # a caller who ran out of time leaves the circuit half-open forever.
        breaker_clock = FakeClock()
        breaker = CircuitBreaker(failure_threshold=1, reset_timeout=30.0,
                                 time_source=breaker_clock)
        backend = build_backend(circuit_breaker=breaker)
        breaker.record_failure(SERVICE, 'boom')
        breaker_clock.advance(30)

        spent = budget(1.0, clock)
        with deadline(spent):
            clock.advance(2.0)
            with pytest.raises(DeadlineExceeded):
                backend.list(FakeProduct)

        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        assert backend.list(FakeProduct)['count'] == 0
