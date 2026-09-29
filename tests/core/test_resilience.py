"""Circuit breaker state machine, tested without a clock or a network.

Time is injected so the OPEN -> HALF_OPEN transition can be asserted exactly
rather than waited for.
"""
import threading

import pytest

from remote_framework.resilience import (
    CLOSED,
    HALF_OPEN,
    OPEN,
    CircuitBreaker,
    CircuitOpen,
    NullCircuitBreaker,
    get_shared_breaker,
    reset_shared_breaker,
    service_key,
)

SERVICE = 'https://catalog.internal'
OTHER_SERVICE = 'https://billing.internal'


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
    return CircuitBreaker(failure_threshold=3, reset_timeout=30.0,
                          time_source=clock)


def fail(breaker, times, service=SERVICE):
    for _ in range(times):
        breaker.record_failure(service, 'boom')


class TestServiceKey:
    @pytest.mark.parametrize('url,expected', [
        ('https://catalog.internal/api/v1/products/', 'https://catalog.internal'),
        ('http://catalog.internal:8000/x', 'http://catalog.internal:8000'),
        ('https://catalog.internal/other/path', 'https://catalog.internal'),
    ])
    def test_the_key_is_scheme_host_and_port(self, url, expected):
        assert service_key(url) == expected

    def test_two_paths_on_one_host_share_a_circuit(self):
        assert (service_key('https://a.internal/products/')
                == service_key('https://a.internal/orders/'))

    def test_a_different_port_is_a_different_service(self):
        assert (service_key('https://a.internal:8000/x')
                != service_key('https://a.internal:9000/x'))


class TestClosedState:
    def test_a_fresh_circuit_is_closed(self, breaker):
        assert breaker.state(SERVICE) == CLOSED

    def test_requests_pass_while_closed(self, breaker):
        breaker.before_request(SERVICE)  # must not raise

    def test_failures_below_the_threshold_keep_it_closed(self, breaker):
        fail(breaker, 2)

        assert breaker.state(SERVICE) == CLOSED
        breaker.before_request(SERVICE)

    def test_a_success_resets_the_failure_count(self, breaker):
        fail(breaker, 2)
        breaker.record_success(SERVICE)
        fail(breaker, 2)

        # Threshold counts *consecutive* failures, so 2 + 2 is not 4.
        assert breaker.state(SERVICE) == CLOSED


class TestOpening:
    def test_it_opens_at_the_threshold(self, breaker):
        fail(breaker, 3)

        assert breaker.state(SERVICE) == OPEN

    def test_an_open_circuit_rejects_without_sending(self, breaker):
        fail(breaker, 3)

        with pytest.raises(CircuitOpen):
            breaker.before_request(SERVICE)

    def test_the_rejection_names_the_service_and_the_last_error(self, breaker):
        fail(breaker, 2)
        breaker.record_failure(SERVICE, 'connection refused')

        with pytest.raises(CircuitOpen, match='connection refused') as exc_info:
            breaker.before_request(SERVICE)

        assert exc_info.value.service == SERVICE

    def test_the_rejection_says_how_long_to_wait(self, breaker, clock):
        fail(breaker, 3)
        clock.advance(10)

        with pytest.raises(CircuitOpen) as exc_info:
            breaker.before_request(SERVICE)

        assert exc_info.value.retry_after == pytest.approx(20.0)

    def test_circuits_are_independent_per_service(self, breaker):
        fail(breaker, 3, service=SERVICE)

        assert breaker.state(SERVICE) == OPEN
        assert breaker.state(OTHER_SERVICE) == CLOSED
        breaker.before_request(OTHER_SERVICE)


class TestHalfOpen:
    def test_it_half_opens_once_the_reset_timeout_elapses(self, breaker, clock):
        fail(breaker, 3)
        clock.advance(30)

        assert breaker.state(SERVICE) == HALF_OPEN

    def test_it_stays_open_before_the_timeout(self, breaker, clock):
        fail(breaker, 3)
        clock.advance(29.9)

        assert breaker.state(SERVICE) == OPEN

    def test_exactly_one_trial_request_is_admitted(self, breaker, clock):
        fail(breaker, 3)
        clock.advance(30)

        breaker.before_request(SERVICE)  # the trial

        # Letting the whole backlog through is how a service that just
        # recovered goes straight back down.
        with pytest.raises(CircuitOpen):
            breaker.before_request(SERVICE)

    def test_a_successful_trial_closes_the_circuit(self, breaker, clock):
        fail(breaker, 3)
        clock.advance(30)
        breaker.before_request(SERVICE)
        breaker.record_success(SERVICE)

        assert breaker.state(SERVICE) == CLOSED
        breaker.before_request(SERVICE)

    def test_a_failed_trial_reopens_immediately(self, breaker, clock):
        fail(breaker, 3)
        clock.advance(30)
        breaker.before_request(SERVICE)
        breaker.record_failure(SERVICE, 'still down')

        # One success closes it; one failure reopens it. Asymmetric on purpose.
        assert breaker.state(SERVICE) == OPEN

    def test_a_failed_trial_restarts_the_reset_timeout(self, breaker, clock):
        fail(breaker, 3)
        clock.advance(30)
        breaker.before_request(SERVICE)
        breaker.record_failure(SERVICE, 'still down')
        clock.advance(29)

        assert breaker.state(SERVICE) == OPEN

    def test_success_threshold_above_one_needs_several_trials(self, clock):
        breaker = CircuitBreaker(failure_threshold=2, reset_timeout=10,
                                 success_threshold=2, time_source=clock)
        fail(breaker, 2)
        clock.advance(10)

        breaker.before_request(SERVICE)
        breaker.record_success(SERVICE)
        assert breaker.state(SERVICE) == HALF_OPEN

        breaker.before_request(SERVICE)
        breaker.record_success(SERVICE)
        assert breaker.state(SERVICE) == CLOSED


class TestIntrospection:
    def test_snapshot_reports_every_known_service(self, breaker):
        fail(breaker, 3, service=SERVICE)
        breaker.record_success(OTHER_SERVICE)

        snapshot = breaker.snapshot()

        assert snapshot[SERVICE]['state'] == OPEN
        assert snapshot[SERVICE]['failures'] == 3
        assert snapshot[OTHER_SERVICE]['state'] == CLOSED

    def test_reset_clears_one_service(self, breaker):
        fail(breaker, 3, service=SERVICE)
        fail(breaker, 3, service=OTHER_SERVICE)

        breaker.reset(SERVICE)

        assert breaker.state(SERVICE) == CLOSED
        assert breaker.state(OTHER_SERVICE) == OPEN

    def test_reset_clears_everything(self, breaker):
        fail(breaker, 3, service=SERVICE)
        fail(breaker, 3, service=OTHER_SERVICE)

        breaker.reset()

        assert breaker.snapshot() == {}


class TestConfiguration:
    def test_a_threshold_below_one_is_rejected(self):
        # It would mean "open before anything failed".
        with pytest.raises(ValueError, match='at least 1'):
            CircuitBreaker(failure_threshold=0)


class TestNullBreaker:
    def test_it_never_trips(self):
        breaker = NullCircuitBreaker()
        for _ in range(100):
            breaker.record_failure(SERVICE, 'boom')

        breaker.before_request(SERVICE)  # must not raise
        assert breaker.state(SERVICE) == CLOSED
        assert breaker.snapshot() == {}


class TestSharedBreaker:
    def test_the_same_instance_comes_back(self):
        reset_shared_breaker()
        try:
            assert get_shared_breaker() is get_shared_breaker()
        finally:
            reset_shared_breaker()

    def test_reset_creates_a_new_one(self):
        first = get_shared_breaker()
        reset_shared_breaker()

        assert get_shared_breaker() is not first


class TestThreadSafety:
    def test_concurrent_failures_are_all_counted(self, clock):
        breaker = CircuitBreaker(failure_threshold=1000, reset_timeout=1,
                                 time_source=clock)

        def hammer():
            for _ in range(100):
                breaker.record_failure(SERVICE, 'boom')

        threads = [threading.Thread(target=hammer) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert breaker.snapshot()[SERVICE]['failures'] == 800
