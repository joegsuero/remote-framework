"""The request policy as a generator, and the driver that runs it.

The point of the split (ADR-010) is that the policy never performs I/O or
sleeps itself: it asks. These tests drive it with a fake ``perform`` that
records what was asked, which is exactly what an asynchronous driver will do.
"""
import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError

from remote_framework.backends.http import HttpBackend
from remote_framework.exceptions import RemoteConnectionError
from remote_framework.pipeline import Send, Sleep, drive
from remote_framework.resilience import NullCircuitBreaker


class Response:
    def __init__(self, status=200):
        self.status_code = status
        self.headers = {}
        self.is_redirect = False
        self.url = 'https://catalog.test/api/items/'


def backend(**kwargs):
    kwargs.setdefault('base_url', 'https://catalog.test/api')
    kwargs.setdefault('circuit_breaker', NullCircuitBreaker())
    instance = HttpBackend(**kwargs)
    instance._url_validator.approve = lambda url: ['93.184.216.34']
    return instance


def run(instance, outcomes, method='GET'):
    """Drive one request; each Send gets the next outcome (raised if an error)."""
    asked = []
    outcomes = list(outcomes)

    def perform(effect):
        asked.append(effect)
        if isinstance(effect, Sleep):
            return None
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    result = drive(instance._policy(method, 'https://catalog.test/api/items/'),
                   perform)
    return result, asked


class TestThePolicyAsksInsteadOfDoing:
    def test_a_retry_is_a_sleep_effect_not_a_real_sleep(self, monkeypatch):
        # Were the policy to call time.sleep itself, an async driver could not
        # run it without blocking the event loop.
        monkeypatch.setattr('time.sleep', lambda s: pytest.fail('slept for real'))
        instance = backend(max_retries=2)

        result, asked = run(instance, [RequestsConnectionError(),
                                       RequestsConnectionError(), Response()])

        assert result.status_code == 200
        assert [type(effect) for effect in asked] == [Send, Sleep, Send, Sleep, Send]

    def test_each_send_carries_the_approved_addresses_and_a_timeout(self):
        instance = backend(timeout=7)

        _, asked = run(instance, [Response()])

        assert asked[0].approved == ('93.184.216.34',)
        assert asked[0].timeout == 7
        assert asked[0].kwargs['allow_redirects'] is False

    def test_an_exception_reaches_the_policy_where_it_asked(self):
        # Thrown in at the yield, so the policy's own except clauses decide:
        # a POST is not retried after a network failure.
        instance = backend(max_retries=3)

        with pytest.raises(RemoteConnectionError, match='Idempotency-Key'):
            run(instance, [RequestsConnectionError()], method='POST')


class TestTheDriver:
    def test_it_returns_what_the_generator_returns(self):
        def policy():
            answer = yield 'question'
            return answer * 2

        assert drive(policy(), lambda effect: 21) == 42

    def test_a_generator_that_asks_nothing_still_returns(self):
        def policy():
            return 'done'
            yield  # pragma: no cover

        assert drive(policy(), lambda effect: None) == 'done'

    def test_the_policy_finally_runs_when_it_fails(self):
        # The span, the duration metric and the breaker's half-open trial all
        # live in finally blocks; abandoning the generator would skip them.
        ran = []

        def policy():
            try:
                yield 'send'
            finally:
                ran.append('finally')

        def perform(effect):
            raise OSError('down')

        with pytest.raises(OSError):
            drive(policy(), perform)
        assert ran == ['finally']
