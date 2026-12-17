"""A stopped service: its name does not resolve (HALLAZGOS_PRODUCCION P-08).

In a container network a stopped service's name leaves DNS with it. That used
to be a SecurityError -- not retried, not counted by the circuit breaker, and
a 500 "unhandled error" in whatever service was calling it. It is a
connection failure: nothing was sent, so asking again is safe for any method,
and it counts for the breaker like a refused connection does.

The server is real and on loopback; only the validator's resolver is
replaced, so it can say "no such name" a given number of times and then
point at the server, as a service coming back would.
"""
from __future__ import annotations

import ipaddress
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from remote_framework.backends.http import HttpBackend
from remote_framework.exceptions import (
    RemoteConnectionError,
    SecurityError,
    UnresolvableHost,
)
from remote_framework.resilience import CircuitBreaker, service_key
from remote_framework.security import PROFILES, SecurityProfile, URLValidator
from tests.models import FakeProduct

HOST = 'parado.invalid'


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def _answer(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.received.append(('GET', self.path))
        self._answer(200, {'count': 0, 'results': []})

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        self.rfile.read(length)
        self.server.received.append(('POST', self.path))
        self._answer(201, {'id': 1, 'name': 'Clavo', 'price': '1.00'})

    def log_message(self, *args):
        """Silence."""


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    httpd.received = []
    thread = threading.Thread(target=httpd.serve_forever,
                              kwargs={'poll_interval': 0.05}, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


class Dns:
    """Says the name does not exist ``down`` times, then points at loopback."""

    def __init__(self, down: int) -> None:
        self.down = down
        self.asked = 0

    def __call__(self, hostname, use_cache=True):
        self.asked += 1
        if self.asked <= self.down:
            raise UnresolvableHost(f"Could not resolve host '{hostname}'")
        return [ipaddress.ip_address('127.0.0.1')]


@pytest.fixture
def dns(monkeypatch):
    def install(down):
        resolver = Dns(down)
        monkeypatch.setattr('remote_framework.security.resolve_hostname', resolver)
        return resolver
    return install


def internal_on_loopback() -> SecurityProfile:
    internal = PROFILES['internal']
    return SecurityProfile(
        name='internal', require_https=internal.require_https,
        allow_private=internal.allow_private, allow_loopback=True,
        require_identity=internal.require_identity,
        block_unresolvable=internal.block_unresolvable,
        trust_env_proxies=internal.trust_env_proxies,
        description=internal.description)


def backend(server, **kwargs):
    from django.test import override_settings
    with override_settings(REMOTE_MODEL_SECURITY_PROFILE=internal_on_loopback(),
                           REMOTE_MODEL_AUTH_METHOD='token',
                           REMOTE_MODEL_AUTH_CONFIG={'token': 't'},
                           REMOTE_MODEL_RETRY_BACKOFF=0.01):
        kwargs.setdefault('max_retries', 2)
        return HttpBackend(base_url=f'http://{HOST}:{server.server_address[1]}/api',
                           **kwargs)


class TestAStoppedService:
    def test_it_is_a_connection_error_not_a_security_one(self, server, dns):
        dns(down=99)
        with pytest.raises(RemoteConnectionError) as caught:
            backend(server).list(FakeProduct)
        assert isinstance(caught.value, UnresolvableHost)
        assert not isinstance(caught.value, SecurityError)
        assert server.received == []

    def test_a_service_that_comes_back_is_reached_on_a_later_try(self, server, dns):
        # The first answer goes to the check made as the URL is built, which
        # leaves an unresolvable name to the send; the next is the first try.
        resolver = dns(down=2)
        assert backend(server).list(FakeProduct)['results'] == []
        assert resolver.asked == 3
        assert server.received == [('GET', '/api/products/')]

    def test_a_write_is_tried_again_too_since_nothing_was_sent(self, server, dns):
        dns(down=2)
        backend(server).create(FakeProduct, {'name': 'Clavo', 'price': '1.00'})
        assert server.received == [('POST', '/api/products/')]

    def test_it_counts_for_the_circuit_breaker(self, server, dns):
        dns(down=99)
        breaker = CircuitBreaker(failure_threshold=2, reset_timeout=60)
        built = backend(server, circuit_breaker=breaker, max_retries=0)
        for _ in range(2):
            with pytest.raises(UnresolvableHost):
                built.list(FakeProduct)
        assert breaker.state(service_key(built.base_url)) == 'open'


class TestTheValidator:
    def test_a_name_that_does_not_resolve_is_unresolvable_not_insecure(self, dns):
        dns(down=99)
        with pytest.raises(UnresolvableHost):
            URLValidator(profile='internal').validate(f'http://{HOST}/api/')

    def test_the_check_made_while_building_a_url_lets_it_through(self, dns):
        dns(down=99)
        URLValidator(profile='internal').precheck(f'http://{HOST}/api/')

    def test_the_check_made_while_building_a_url_still_refuses_a_forbidden_address(
            self, monkeypatch):
        monkeypatch.setattr('remote_framework.security.resolve_hostname',
                            lambda hostname, use_cache=True:
                            [ipaddress.ip_address('169.254.169.254')])
        with pytest.raises(SecurityError):
            URLValidator(profile='internal').precheck(f'http://{HOST}/api/')

    def test_dev_still_lets_an_unresolvable_name_through(self, dns):
        dns(down=99)
        assert URLValidator(profile='dev').approve(f'http://{HOST}/api/') == ()
