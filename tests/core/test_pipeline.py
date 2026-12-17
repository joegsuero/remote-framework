"""The request policy as a generator, and the driver that runs it.

The point of the split (ADR-010) is that the policy never performs I/O or
sleeps itself: it asks. These tests drive it with a fake ``perform`` that
records what was asked, which is exactly what an asynchronous driver will do.
"""
import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError

from remote_framework.backends.http import HttpBackend
from remote_framework.exceptions import RemoteConnectionError
from remote_framework.pipeline import Send, Sleep, TransportError, TransportTimeout, drive
from remote_framework.resilience import NullCircuitBreaker


class Response:
    def __init__(self, status=200, headers=None):
        self.status_code = status
        self.headers = dict(headers or {})
        self.is_redirect = False
        self.url = 'https://catalog.test/api/items/'


def backend(**kwargs):
    kwargs.setdefault('base_url', 'https://catalog.test/api')
    kwargs.setdefault('circuit_breaker', NullCircuitBreaker())
    instance = HttpBackend(**kwargs)
    instance._url_validator.approve = lambda url: ['93.184.216.34']
    return instance


def run(instance, outcomes, method='GET', **kwargs):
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

    result = drive(instance._policy(method, 'https://catalog.test/api/items/', **kwargs),
                   perform)
    return result, asked


class TestThePolicyAsksInsteadOfDoing:
    def test_a_retry_is_a_sleep_effect_not_a_real_sleep(self, monkeypatch):
        # Were the policy to call time.sleep itself, an async driver could not
        # run it without blocking the event loop.
        monkeypatch.setattr('time.sleep', lambda s: pytest.fail('slept for real'))
        instance = backend(max_retries=2)

        result, asked = run(instance, [TransportError(RequestsConnectionError()),
                                       TransportError(RequestsConnectionError()), Response()])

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
            run(instance, [TransportError(RequestsConnectionError())], method='POST')


class TestWhatATransportRaises:
    def test_only_a_transport_error_is_retried_as_a_network_failure(self):
        # The policy knows no library: a transport translates its own errors.
        # Anything else is a bug, not a network failure, and is not retried.
        instance = backend(max_retries=3)

        with pytest.raises(RemoteConnectionError, match='Unexpected error'):
            run(instance, [KeyError('bug')])

    def test_a_timeout_stays_a_timeout_and_is_chained_to_the_original(self):
        from requests.exceptions import ReadTimeout

        from remote_framework.exceptions import RemoteTimeout
        original = ReadTimeout('read timed out')
        instance = backend(max_retries=0)

        with pytest.raises(RemoteTimeout) as excinfo:
            run(instance, [TransportTimeout(original)])

        assert excinfo.value.__cause__ is original


KEYED = {'headers': {'Idempotency-Key': 'pedido-1'}}
STILL_RUNNING = {'retry-after': '1'}


class TestAKeyStillInUse:
    """HALLAZGOS_PRODUCCION P-10 (ADR-037): a server that answers 409 with
    Retry-After to a keyed write is saying its first copy is still running.
    Asking again gets that copy's answer; giving up left a charge the user
    never saw an order for."""

    def test_a_keyed_write_asks_again_after_the_servers_retry_after(self):
        instance = backend(max_retries=2)

        result, asked = run(instance, [Response(409, STILL_RUNNING), Response(201)],
                            method='POST', **KEYED)

        assert result.status_code == 201
        assert [type(e) for e in asked] == [Send, Sleep, Send]
        assert asked[1].seconds == 1

    def test_a_write_without_a_key_gets_the_409(self):
        result, asked = run(backend(max_retries=2), [Response(409, STILL_RUNNING)],
                            method='POST')
        assert result.status_code == 409 and len(asked) == 1

    def test_a_conflict_without_retry_after_is_not_asked_again(self):
        # The record changed: waiting changes nothing, and repeating it would
        # only hide the conflict for a while.
        result, asked = run(backend(max_retries=2), [Response(409)], method='POST', **KEYED)
        assert result.status_code == 409 and len(asked) == 1

    def test_it_asks_no_more_times_than_the_retry_budget(self):
        result, asked = run(backend(max_retries=1),
                            [Response(409, STILL_RUNNING), Response(409, STILL_RUNNING)],
                            method='POST', **KEYED)
        assert result.status_code == 409
        assert [type(e) for e in asked] == [Send, Sleep, Send]

    def test_it_does_not_wait_past_the_deadline(self):
        from remote_framework import deadline
        with deadline(0.5):
            result, asked = run(backend(max_retries=3), [Response(409, STILL_RUNNING)],
                                method='POST', **KEYED)
        assert result.status_code == 409 and len(asked) == 1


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


def test_the_policy_does_not_import_requests():
    # The point of the split: an async transport on httpx must be able to
    # use the policy without requests in the process.
    import subprocess
    import sys
    code = ("import sys\n"
            "sys.modules['requests'] = None\n"
            "sys.modules['urllib3'] = None\n"
            "import remote_framework.pipeline\n"
            "print('ok')\n")
    result = subprocess.run([sys.executable, '-c', code], capture_output=True,
                            text=True, timeout=60)

    assert result.returncode == 0, result.stderr
