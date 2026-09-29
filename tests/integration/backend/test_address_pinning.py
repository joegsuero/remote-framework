"""Pinning, against a real socket.

The whole feature is a claim about what happens between validating a name and
opening a connection, so mocking the transport would test nothing. These tests
run a real HTTP server on loopback and connect to it by a name that **does not
resolve at all** -- ``pinned.invalid`` is reserved by RFC 2606 precisely so it
never will.

That is the proof, and it is worth stating plainly: the request can only arrive
if the connection used the address the validator approved. A second lookup
would fail, which is exactly what happens in the test that turns pinning off.
It is also the shape of a DNS rebinding attack, with the second answer being
harmless here instead of ``169.254.169.254``.
"""
import ipaddress
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from django.test import override_settings
from urllib3.exceptions import HTTPError

from remote_framework.backends.http import HttpBackend
from remote_framework.exceptions import RemoteConnectionError
from remote_framework.transport import (
    PinnedHTTPAdapter,
    _PinnedHTTPConnection,
    pinned_to,
)
from tests.models import FakeProduct

#: Reserved by RFC 2606. Guaranteed never to resolve, which is the point.
PINNED_HOST = 'pinned.invalid'

#: Seconds. Every connection here is to loopback and either succeeds at
#: once or is meant to fail; on Windows a refused ``::1`` can otherwise sit
#: in TCP retry for seconds.
CONNECT_TIMEOUT = 0.5


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_GET(self):
        self.server.received.append(
            {'path': self.path, 'headers': dict(self.headers)})
        body = b'{"count": 0, "results": []}'
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Silence. The test output is not a web server log."""


@pytest.fixture
def server():
    """A real HTTP server on loopback, on a port the OS picks."""
    httpd = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    httpd.received = []
    thread = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': 0.05},
                              daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


@pytest.fixture
def resolves_to_the_server(server, monkeypatch):
    """Make ``pinned.invalid`` resolve to the test server, for the validator.

    Only the validator's resolver is replaced. Nothing teaches the *socket*
    layer this name, so anything that reaches a real lookup fails -- which is
    what makes these tests mean something.
    """
    address = ipaddress.ip_address('127.0.0.1')
    calls = []

    def resolver(hostname, use_cache=True):
        calls.append(hostname)
        return [address]

    monkeypatch.setattr('remote_framework.security.resolve_hostname', resolver)
    return calls


def build_backend(server, **kwargs):
    port = server.server_address[1]
    kwargs.setdefault('base_url', f'http://{PINNED_HOST}:{port}/api')
    kwargs.setdefault('max_retries', 1)
    return HttpBackend(**kwargs)


class TestTheConnectionDialsThePin:
    """At the socket, with no HTTP and no `requests` in the way."""

    def test_it_connects_to_the_pinned_address(self, server):
        connection = _PinnedHTTPConnection(
            PINNED_HOST, port=server.server_address[1], timeout=CONNECT_TIMEOUT)

        with pinned_to(PINNED_HOST, ['127.0.0.1']):
            sock = connection._new_conn()

        assert sock.getpeername()[0] == '127.0.0.1'
        sock.close()

    def test_the_hostname_survives_the_connection(self, server):
        # Only the TCP destination is substituted. `host` is what builds the
        # `Host` header and, over TLS, what the certificate is checked
        # against -- pinning must not turn that into an IP address.
        connection = _PinnedHTTPConnection(
            PINNED_HOST, port=server.server_address[1], timeout=CONNECT_TIMEOUT)

        with pinned_to(PINNED_HOST, ['127.0.0.1']):
            sock = connection._new_conn()
            assert connection.host == PINNED_HOST

        sock.close()

    def test_without_a_pin_the_name_is_resolved_and_fails(self, server):
        connection = _PinnedHTTPConnection(
            PINNED_HOST, port=server.server_address[1], timeout=CONNECT_TIMEOUT)

        with pytest.raises(HTTPError):
            connection._new_conn()

    def test_a_pin_for_another_host_does_not_apply(self, server):
        connection = _PinnedHTTPConnection(
            PINNED_HOST, port=server.server_address[1], timeout=CONNECT_TIMEOUT)

        with pinned_to('somewhere.else.invalid', ['127.0.0.1']):
            with pytest.raises(HTTPError):
                connection._new_conn()

    def test_it_falls_over_to_the_next_address(self, server):
        # A name with several records keeps its failover. Losing it silently
        # would break the headless services this library is aimed at: `::1`
        # here has nothing listening (or no IPv6 at all), and the connection
        # is expected to land on the second address regardless.
        connection = _PinnedHTTPConnection(
            PINNED_HOST, port=server.server_address[1], timeout=CONNECT_TIMEOUT)

        with pinned_to(PINNED_HOST, ['::1', '127.0.0.1']):
            sock = connection._new_conn()

        assert sock.getpeername()[0] == '127.0.0.1'
        sock.close()

    def test_when_every_address_fails_the_error_surfaces(self, server):
        connection = _PinnedHTTPConnection(
            PINNED_HOST, port=server.server_address[1], timeout=CONNECT_TIMEOUT)

        with pinned_to(PINNED_HOST, ['::1', '::1']):
            with pytest.raises(HTTPError):
                connection._new_conn()


class TestTheRequestArrives:
    def test_a_request_reaches_a_server_the_dns_never_pointed_at(
            self, server, resolves_to_the_server):
        backend = build_backend(server)

        result = backend.list(FakeProduct)

        assert result == {'results': [], 'count': 0}
        assert len(server.received) == 1

    def test_the_host_header_carries_the_name_not_the_address(
            self, server, resolves_to_the_server):
        # The callee routes on `Host`. Sending it an IP address would break
        # every virtual host and every ingress in front of it.
        backend = build_backend(server)

        backend.list(FakeProduct)

        port = server.server_address[1]
        assert server.received[0]['headers']['Host'] == f'{PINNED_HOST}:{port}'

    def test_the_path_is_untouched(self, server, resolves_to_the_server):
        backend = build_backend(server)

        backend.list(FakeProduct)

        assert server.received[0]['path'].startswith('/api/products/')

    @override_settings(REMOTE_MODEL_PIN_ADDRESS=False)
    def test_without_pinning_the_second_lookup_is_what_decides(
            self, server, resolves_to_the_server):
        # The contrast that gives the feature its meaning. Validation passes
        # exactly as before -- the validator's resolver still answers -- and
        # then the socket layer resolves the name again and gets something
        # else. Here "something else" is a failure; under an attacker's
        # nameserver it is an address of their choosing.
        backend = build_backend(server)

        with pytest.raises(RemoteConnectionError):
            backend.list(FakeProduct)

        assert server.received == []


class TestTheBackendWiring:
    def test_the_pinning_adapter_is_mounted(self, server):
        backend = build_backend(server)

        assert isinstance(
            backend.session.get_adapter('https://x/'), PinnedHTTPAdapter)

    @override_settings(REMOTE_MODEL_PIN_ADDRESS=False)
    def test_it_can_be_turned_off(self, server):
        backend = build_backend(server)

        assert not isinstance(
            backend.session.get_adapter('https://x/'), PinnedHTTPAdapter)

    def test_the_pin_does_not_outlive_the_request(
            self, server, resolves_to_the_server):
        from remote_framework.transport import current_pin
        backend = build_backend(server)

        backend.list(FakeProduct)

        assert current_pin(PINNED_HOST) == ()
