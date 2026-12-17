"""A 503 a service gives for its own dependency (HALLAZGOS_PRODUCCION P-19).

The service is up and answering; what failed is its Redis, or a service
behind it. Its doors mark that answer with ``X-Remote-Dependency: failed``
(trailing metadata on gRPC), and the caller's circuit breaker does not count
it against the service. Counting it kept the circuit open for its whole
reset time after the dependency came back: in the demo, ten more seconds of
503 once Redis was up again.

The server here is real, on loopback, and serves a contract whose store
fails the way a store over a dead Redis does.
"""
from __future__ import annotations

import threading
import urllib.error
import urllib.request
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest

from remote_framework import Field, Resource, contract_of, service
from remote_framework.backends.http import HttpBackend
from remote_framework.client import client
from remote_framework.config import RemoteSettings
from remote_framework.exceptions import RemoteAPIError
from remote_framework.handler import HandlerError, MemoryStore
from remote_framework.redis import SharedStoreUnavailable
from remote_framework.resilience import CLOSED, OPEN, CircuitBreaker, CircuitOpen
from remote_framework.wsgi import wsgi_app


@service(name='almacen', version='v1')
class Almacen:
    class Caja(Resource, operations=['get']):
        id: int = Field(pk=True)
        nombre: str


class Broken(HandlerError):
    """The service itself failing: no dependency to blame."""

    status = 503


class Flaky(MemoryStore):
    """Fails with ``failure`` while ``down``, like a store over a Redis that stopped."""

    down = True
    failure: type[HandlerError] = SharedStoreUnavailable

    def get(self, pk):
        if self.down:
            raise self.failure('the shared store did not answer')
        return super().get(pk)


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        """Silence."""


@pytest.fixture
def store():
    return Flaky(contract_of(Almacen).resource('Caja'), [{'id': 1, 'nombre': 'tornillos'}])


@pytest.fixture
def url(store):
    httpd = make_server('127.0.0.1', 0, wsgi_app(Almacen, {'Caja': store}, anonymous=True),
                        handler_class=Quiet)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{httpd.server_port}'
    httpd.shutdown()
    httpd.server_close()


def calling(url, breaker):
    backend = HttpBackend(base_url=url, max_retries=0, circuit_breaker=breaker,
                          config=RemoteSettings(REMOTE_MODEL_SECURITY_PROFILE='dev'))
    return client(Almacen, backend=backend)


def fail_times(almacen, times):
    for _ in range(times):
        with pytest.raises(RemoteAPIError):
            almacen.Caja.objects.get(id=1)


class TestTheAnswer:
    def test_a_dependency_failure_is_marked(self, url):
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f'{url}/v1/cajas/1/')
        assert caught.value.code == 503
        assert caught.value.headers['X-Remote-Dependency'] == 'failed'

    def test_the_service_failing_is_not(self, url, store):
        store.failure = Broken
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f'{url}/v1/cajas/1/')
        assert caught.value.code == 503
        assert caught.value.headers['X-Remote-Dependency'] is None


class TestTheBreaker:
    def test_a_dependency_failure_does_not_open_the_circuit(self, url, store):
        breaker = CircuitBreaker(failure_threshold=2, reset_timeout=60)
        almacen = calling(url, breaker)
        fail_times(almacen, 5)
        assert {state['state'] for state in breaker.snapshot().values()} <= {CLOSED}

        store.down = False      # Redis is back: the next request is served
        assert almacen.Caja.objects.get(id=1).nombre == 'tornillos'

    def test_the_service_failing_still_does(self, url, store):
        store.failure = Broken
        breaker = CircuitBreaker(failure_threshold=2, reset_timeout=60)
        almacen = calling(url, breaker)
        fail_times(almacen, 2)
        assert [state['state'] for state in breaker.snapshot().values()] == [OPEN]

        store.down = False      # back, but the circuit stays open its reset time
        with pytest.raises(CircuitOpen):
            almacen.Caja.objects.get(id=1)

    def test_a_half_open_trial_is_given_back(self, url, store):
        # Opened by real failures; the trial then meets a dependency failure:
        # neither closes nor re-opens, and the next request gets the trial.
        clock = [0.0]
        breaker = CircuitBreaker(failure_threshold=1, reset_timeout=1,
                                 time_source=lambda: clock[0])
        almacen = calling(url, breaker)
        store.failure = Broken
        fail_times(almacen, 1)
        clock[0] = 2.0
        store.failure = SharedStoreUnavailable
        fail_times(almacen, 1)
        store.down = False
        assert almacen.Caja.objects.get(id=1).nombre == 'tornillos'
        assert [state['state'] for state in breaker.snapshot().values()] == [CLOSED]


class TestTheMark:
    def test_only_the_exact_value_counts(self):
        from remote_framework.pipeline import _dependency_failed

        class Answer:
            def __init__(self, headers):
                self.headers = headers

        assert _dependency_failed(Answer({'X-Remote-Dependency': 'failed'}))
        assert _dependency_failed(Answer({'x-remote-dependency': ' Failed '}))
        assert not _dependency_failed(Answer({'X-Remote-Dependency': 'yes'}))
        assert not _dependency_failed(Answer({}))
        assert not _dependency_failed(object())

    def test_a_routes_answer_for_a_down_service_is_marked(self):
        from remote_framework.exceptions import RemoteUnavailable, RemoteValidationError
        from remote_framework.inbound import remote_error_answer

        status, _, headers = remote_error_answer(RemoteUnavailable('down', 503))
        assert status == 503 and ('X-Remote-Dependency', 'failed') in headers
        status, _, headers = remote_error_answer(RemoteValidationError({'x': ['no']}, 400))
        assert status == 400 and headers == []


class TestOverGrpc:
    def test_the_trailing_mark_is_an_answer_not_a_broken_channel(self):
        grpc = pytest.importorskip('grpc')
        from remote_framework.backends.grpc_backend import _failed

        class Error(grpc.RpcError):
            def __init__(self, code, trailing):
                self._code, self._trailing = code, trailing

            def code(self):
                return self._code

            def details(self):
                return 'a service this one depends on is unavailable'

            def trailing_metadata(self):
                return self._trailing

            def initial_metadata(self):
                return ()

        answer = _failed(Error(grpc.StatusCode.UNAVAILABLE,
                               (('x-remote-dependency', 'failed'),)), 'grpc://x')
        assert answer.status_code == 503
        assert answer.headers['x-remote-dependency'] == 'failed'

        from remote_framework.backends.grpc_backend import TransportError
        with pytest.raises(TransportError):
            _failed(Error(grpc.StatusCode.UNAVAILABLE, ()), 'grpc://x')
