"""The circuit breaker as the HTTP backend uses it.

`tests/core/test_resilience.py` covers the state machine. What matters here is
the policy: which HTTP outcomes count as the service failing, and which are the
service working correctly and saying no.
"""
import pytest
import responses
from django.test import override_settings
from requests.exceptions import ConnectionError as RequestsConnectionError

from remote_framework.backends.http import HttpBackend
from remote_framework.resilience import (
    CLOSED,
    OPEN,
    CircuitBreaker,
    CircuitOpen,
    NullCircuitBreaker,
)
from tests.models import FakeProduct

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'
SERVICE = 'http://testserver'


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


@pytest.fixture
def breaker(clock):
    return CircuitBreaker(failure_threshold=2, reset_timeout=30.0,
                          time_source=clock)


@pytest.fixture
def backend(breaker):
    backend = HttpBackend(base_url=BASE_URL, max_retries=0,
                          circuit_breaker=breaker)
    backend.retry_backoff = 0
    return backend


def swallow(callable_):
    """Run ``callable_``, ignoring whatever it raises."""
    try:
        callable_()
    except Exception:
        pass


class TestWhatCountsAsAFailure:
    @responses.activate
    def test_a_transport_failure_counts(self, backend, breaker):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())

        swallow(lambda: backend.list(FakeProduct))
        swallow(lambda: backend.list(FakeProduct))

        assert breaker.state(SERVICE) == OPEN

    @responses.activate
    def test_a_5xx_counts(self, backend, breaker):
        responses.add(responses.GET, LIST_URL, json={}, status=500)
        responses.add(responses.GET, LIST_URL, json={}, status=503)

        swallow(lambda: backend.list(FakeProduct))
        swallow(lambda: backend.list(FakeProduct))

        assert breaker.state(SERVICE) == OPEN

    @pytest.mark.parametrize('status', [400, 401, 403, 404, 409, 422, 429])
    @responses.activate
    def test_a_4xx_does_not_count(self, backend, breaker, status):
        # A 4xx is the service working and refusing. Counting it would let one
        # client sending bad input take a healthy service offline for everyone.
        for _ in range(5):
            responses.add(responses.GET, LIST_URL, json={}, status=status)
            swallow(lambda: backend.list(FakeProduct))

        assert breaker.state(SERVICE) == CLOSED

    @responses.activate
    def test_a_success_does_not_count(self, backend, breaker):
        for _ in range(5):
            responses.add(responses.GET, LIST_URL,
                          json={'count': 0, 'results': []}, status=200)
            backend.list(FakeProduct)

        assert breaker.state(SERVICE) == CLOSED

    @responses.activate
    def test_a_success_after_failures_resets_the_count(self, backend, breaker):
        responses.add(responses.GET, LIST_URL, json={}, status=500)
        swallow(lambda: backend.list(FakeProduct))
        responses.add(responses.GET, LIST_URL,
                      json={'count': 0, 'results': []}, status=200)
        backend.list(FakeProduct)
        responses.add(responses.GET, LIST_URL, json={}, status=500)
        swallow(lambda: backend.list(FakeProduct))

        assert breaker.state(SERVICE) == CLOSED


class TestOpenCircuitStopsTraffic:
    @responses.activate
    def test_an_open_circuit_sends_nothing(self, backend, breaker):
        responses.add(responses.GET, LIST_URL, json={}, status=500)
        responses.add(responses.GET, LIST_URL, json={}, status=500)
        swallow(lambda: backend.list(FakeProduct))
        swallow(lambda: backend.list(FakeProduct))
        calls_before = len(responses.calls)

        with pytest.raises(CircuitOpen):
            backend.list(FakeProduct)

        assert len(responses.calls) == calls_before

    @responses.activate
    def test_it_recovers_after_the_reset_timeout(self, backend, breaker, clock):
        responses.add(responses.GET, LIST_URL, json={}, status=500)
        responses.add(responses.GET, LIST_URL, json={}, status=500)
        swallow(lambda: backend.list(FakeProduct))
        swallow(lambda: backend.list(FakeProduct))

        clock.advance(30)
        responses.add(responses.GET, LIST_URL,
                      json={'count': 0, 'results': []}, status=200)

        assert backend.list(FakeProduct)['count'] == 0
        assert breaker.state(SERVICE) == CLOSED


class TestRetriesAndTheBreakerAreSeparateBudgets:
    @responses.activate
    def test_retries_do_not_multiply_the_failure_count(self, breaker, clock):
        # Three attempts of one logical request are one failure, not three.
        # Otherwise the circuit trips at threshold/max_retries.
        backend = HttpBackend(base_url=BASE_URL, max_retries=2,
                              circuit_breaker=breaker)
        backend.retry_backoff = 0
        for _ in range(3):
            responses.add(responses.GET, LIST_URL,
                          body=RequestsConnectionError())

        swallow(lambda: backend.list(FakeProduct))

        assert len(responses.calls) == 3           # the retries did happen
        assert breaker.snapshot()[SERVICE]['failures'] == 1
        assert breaker.state(SERVICE) == CLOSED

    @responses.activate
    def test_a_circuit_open_rejection_is_never_retried(self, backend, breaker):
        responses.add(responses.GET, LIST_URL, json={}, status=500)
        responses.add(responses.GET, LIST_URL, json={}, status=500)
        swallow(lambda: backend.list(FakeProduct))
        swallow(lambda: backend.list(FakeProduct))
        calls_before = len(responses.calls)

        with pytest.raises(CircuitOpen):
            backend.list(FakeProduct)

        assert len(responses.calls) == calls_before


class TestConfiguration:
    @override_settings(REMOTE_MODEL_CIRCUIT_BREAKER=False)
    def test_it_can_be_switched_off(self):
        backend = HttpBackend(base_url=BASE_URL)

        assert isinstance(backend.circuit_breaker, NullCircuitBreaker)

    @override_settings(REMOTE_MODEL_CIRCUIT_BREAKER=True,
                       REMOTE_MODEL_CIRCUIT_FAILURE_THRESHOLD=7,
                       REMOTE_MODEL_CIRCUIT_RESET_TIMEOUT=90.0)
    def test_thresholds_come_from_settings(self):
        backend = HttpBackend(base_url=BASE_URL)

        assert backend.circuit_breaker.failure_threshold == 7
        assert backend.circuit_breaker.reset_timeout == 90.0

    def test_backends_share_one_breaker_per_process(self):
        # Django builds a manager, and so a backend, per model. Whether the
        # catalog service is answering is a fact about the service, so ten
        # models pointing at one host have to trip together.
        first = HttpBackend(base_url=BASE_URL)
        second = HttpBackend(base_url=BASE_URL)

        assert first.circuit_breaker is second.circuit_breaker
