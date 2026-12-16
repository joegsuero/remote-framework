"""The asynchronous backend against real sockets and real TLS handshakes.

The same claims the synchronous transport's tests make, for the transport the
policy is now also driven over: the connection goes to the address the
validator approved and nowhere else, the certificate is still checked against
the name, a peer without the required workload identity never sees the
request, and nothing leaves through a proxy.
"""
import asyncio
import ipaddress
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip('httpcore')
pytest.importorskip('cryptography')

from remote_framework.backends.async_http import AsyncHttpBackend  # noqa: E402
from remote_framework.exceptions import (  # noqa: E402
    RemoteConnectionError,
    RemoteValidationError,
    SecurityError,
)
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402
from remote_framework.security import PROFILES  # noqa: E402
from remote_framework.signing import RequestSigner, SignatureVerifier  # noqa: E402
from remote_framework.tls import TLSConfig  # noqa: E402
from tests.certs import Authority, write_pem  # noqa: E402
from tests.models import FakeProduct  # noqa: E402

PINNED = 'pinned.invalid'      # never resolves: a request only arrives through the pin
TLS_HOST = 'catalog.test'
TRUST_DOMAIN = 'example.test'
SERVER_ID = f'spiffe://{TRUST_DOMAIN}/ns/default/sa/catalog'


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def _answer(self, status, body):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self.server.received.append({'path': self.path, 'headers': dict(self.headers)})
        if self.path.startswith('/api/products/'):
            offset = int(self.path.split('offset=')[1].split('&')[0]) \
                if 'offset=' in self.path else 0
            rows = [{'id': n, 'name': f'p{n}'} for n in range(offset, min(offset + 2, 5))]
            more = offset + len(rows) < 5
            return self._answer(200, {'count': 5, 'next': 'x' if more else None,
                                      'results': rows})
        return self._answer(200, {'ok': True})

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length)
        self.server.received.append({'path': self.path, 'headers': dict(self.headers),
                                     'body': body})
        if json.loads(body or b'{}').get('name') == '':
            return self._answer(400, {'name': ['may not be blank']})
        return self._answer(201, {'id': 9, **json.loads(body or b'{}')})

    def log_message(self, *args):
        """Silence."""


@pytest.fixture
def server():
    running = []

    def start(certfile=None):
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        httpd.received = []
        if certfile is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certfile)
            httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
        thread = threading.Thread(target=httpd.serve_forever,
                                  kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        running.append((httpd, thread))
        return httpd

    yield start
    for httpd, thread in running:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture(autouse=True)
def loopback_for_the_validator(monkeypatch):
    """Only the validator learns these names; the socket layer never does."""
    monkeypatch.setattr(
        'remote_framework.security.resolve_hostname',
        lambda hostname, use_cache=True: [ipaddress.ip_address('127.0.0.1')])


@pytest.fixture(scope='module')
def pki(tmp_path_factory):
    authority, stranger = Authority('async-ca'), Authority('a-stranger')
    folder = tmp_path_factory.mktemp('pki')
    key, cert = authority.issue('catalog', dns_names=[TLS_HOST])
    named = write_pem(folder / 'named.pem', certificate=cert, key=key)
    key, cert = authority.issue('catalog', spiffe_id=SERVER_ID)
    workload = write_pem(folder / 'svid.pem', certificate=cert, key=key)
    key, cert = stranger.issue('catalog', dns_names=[TLS_HOST])
    untrusted = write_pem(folder / 'untrusted.pem', certificate=cert, key=key)
    return {'ca': write_pem(folder / 'ca.pem', certificate=authority.certificate),
            'named': named, 'workload': workload, 'untrusted': untrusted}


def backend(base_url, **kwargs):
    kwargs.setdefault('max_retries', 0)
    kwargs.setdefault('circuit_breaker', NullCircuitBreaker())
    return AsyncHttpBackend(base_url=base_url, **kwargs)


def run(coroutine):
    return asyncio.run(coroutine)


class TestTheConnectionGoesWhereItWasApproved:
    def test_a_request_reaches_a_server_the_dns_never_pointed_at(self, server):
        httpd = server()
        remote = backend(f'http://{PINNED}:{httpd.server_address[1]}/api')

        assert run(remote.arequest('GET', 'ping')) == {'ok': True}
        assert httpd.received[0]['headers']['Host'].startswith(PINNED)

    def test_it_follows_pages_like_the_sync_backend(self, server):
        httpd = server()
        remote = backend(f'http://{PINNED}:{httpd.server_address[1]}/api')

        result = run(remote.alist(FakeProduct))

        assert [row['id'] for row in result['results']] == [0, 1, 2, 3, 4]
        assert len(httpd.received) == 3

    def test_an_environment_proxy_is_never_used(self, server, monkeypatch):
        proxy = server()
        httpd = server()
        monkeypatch.setenv('HTTP_PROXY', f'http://127.0.0.1:{proxy.server_address[1]}')
        remote = backend(f'http://{PINNED}:{httpd.server_address[1]}/api')

        run(remote.arequest('GET', 'ping'))

        assert proxy.received == [] and len(httpd.received) == 1

    def test_an_explicit_proxy_is_refused(self, server):
        httpd = server()
        remote = backend(f'http://{PINNED}:{httpd.server_address[1]}/api')

        with pytest.raises(Exception, match='never uses one'):
            run(remote.arequest('GET', 'ping', proxies={'http': 'http://127.0.0.1:9'}))
        assert httpd.received == []


class TestWritesErrorsAndRetries:
    def test_a_create_is_encoded_like_the_sync_backend(self, server):
        from decimal import Decimal
        httpd = server()
        remote = backend(f'http://{PINNED}:{httpd.server_address[1]}/api')

        created = run(remote.acreate(FakeProduct, {'name': 'x', 'price': Decimal('1.10')}))

        assert created.name == 'x'
        assert json.loads(httpd.received[0]['body'])['price'] == '1.10'

    def test_a_refusal_is_the_same_typed_error(self, server):
        httpd = server()
        remote = backend(f'http://{PINNED}:{httpd.server_address[1]}/api')

        with pytest.raises(RemoteValidationError):
            run(remote.acreate(FakeProduct, {'name': ''}))

    def test_a_refused_connection_is_retried_with_an_awaited_backoff(self):
        # Port 9 on loopback refuses; the policy asks for Sleep effects, which
        # the async driver awaits instead of blocking the loop.
        remote = backend(f'http://{PINNED}:9/api', max_retries=2)
        remote.retry_backoff = 0

        with pytest.raises(RemoteConnectionError, match='after 3 attempts'):
            run(remote.arequest('GET', 'ping'))

    def test_the_backoff_is_awaited_and_never_blocks_the_loop(self):
        # Two properties at once: the delay is really waited out, and while it
        # is, other tasks keep running. time.sleep would fail the second, a
        # skipped sleep the first.
        import time
        remote = backend(f'http://{PINNED}:9/api', max_retries=1)
        remote._retry_delay = lambda attempt: 0.3
        ticks = []

        async def scenario():
            async def ticker():
                while True:
                    ticks.append(1)
                    await asyncio.sleep(0.05)
            task = asyncio.ensure_future(ticker())
            started = time.monotonic()
            with pytest.raises(RemoteConnectionError):
                await remote.arequest('GET', 'ping')
            task.cancel()
            return time.monotonic() - started

        assert run(scenario()) >= 0.3
        assert len(ticks) >= 4

    def test_a_signed_request_verifies_on_the_other_side(self, server):
        httpd = server()
        remote = backend(f'http://{PINNED}:{httpd.server_address[1]}/api',
                         signer=RequestSigner('s3cret', key_id='orders'))

        run(remote.acreate(FakeProduct, {'name': 'firmado'}))

        seen = httpd.received[0]
        assert SignatureVerifier({'orders': 's3cret'}).verify(
            'POST', seen['path'], seen['headers'], seen['body']) == 'orders'


class TestTLS:
    def tls(self, **kwargs):
        kwargs.setdefault('profile', PROFILES['dev'])
        return TLSConfig(**kwargs)

    def test_a_private_ca_is_trusted_and_the_name_is_checked(self, server, pki):
        httpd = server(pki['named'])
        remote = backend(f'https://{TLS_HOST}:{httpd.server_address[1]}/api',
                         tls=self.tls(ca_bundle=pki['ca']))

        assert run(remote.arequest('GET', 'ping')) == {'ok': True}

    def test_an_unknown_ca_is_refused_before_anything_is_sent(self, server, pki):
        httpd = server(pki['untrusted'])
        remote = backend(f'https://{TLS_HOST}:{httpd.server_address[1]}/api',
                         tls=self.tls(ca_bundle=pki['ca']))

        with pytest.raises(RemoteConnectionError):
            run(remote.arequest('GET', 'ping'))
        assert httpd.received == []

    def test_a_certificate_without_the_name_is_refused(self, server, pki):
        # The pin replaced where the socket went, not what the certificate is
        # checked against.
        httpd = server(pki['workload'])
        remote = backend(f'https://{TLS_HOST}:{httpd.server_address[1]}/api',
                         tls=self.tls(ca_bundle=pki['ca']))

        with pytest.raises(RemoteConnectionError):
            run(remote.arequest('GET', 'ping'))
        assert httpd.received == []

    def test_a_peer_from_the_trust_domain_is_accepted(self, server, pki):
        httpd = server(pki['workload'])
        remote = backend(f'https://{TLS_HOST}:{httpd.server_address[1]}/api',
                         tls=self.tls(ca_bundle=pki['ca'],
                                      spiffe_trust_domain=TRUST_DOMAIN))

        assert run(remote.arequest('GET', 'ping')) == {'ok': True}

    def test_the_wrong_identity_never_sees_the_request(self, server, pki):
        httpd = server(pki['workload'])
        remote = backend(f'https://{TLS_HOST}:{httpd.server_address[1]}/api',
                         tls=self.tls(ca_bundle=pki['ca'],
                                      spiffe_allowed_ids=['spiffe://example.test/other']))

        with pytest.raises(SecurityError, match='not accepted'):
            run(remote.arequest('GET', 'ping'))
        assert httpd.received == []


def test_a_list_parameter_is_repeated_as_requests_repeats_it():
    # H-17: a member of an `in` with a comma travels as repeated parameters,
    # and the async transport has to encode them as the sync one does.
    from requests.models import RequestEncodingMixin

    from remote_framework.backends.async_http import AsyncHttpBackend, _query_string
    from remote_framework.pipeline import Send
    params = {'sku__in': ['G,1', 'A-1'], 'limit': 5, 'nombre': 'año'}
    assert _query_string(params) == RequestEncodingMixin._encode_params(params)

    backend = AsyncHttpBackend(base_url='http://127.0.0.1:9/', auth_method='none')
    url = backend.async_transport._prepare(
        Send('GET', 'http://127.0.0.1:9/v1/x/', (), None, {'params': params}))[0]
    assert url.endswith('?' + RequestEncodingMixin._encode_params(params))
