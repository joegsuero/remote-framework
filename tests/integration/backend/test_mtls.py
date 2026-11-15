"""Mutual TLS and workload identity, against a real handshake.

Every certificate here is generated for the test session and every connection
is a real TLS connection to a real server. A TLS feature that only passes
against a mock is a TLS feature that proves nothing: the failures worth
catching — a certificate that is never presented, a chain nobody verifies, an
identity read from an unverified peer — all look like success to a fake.

The server is reached by ``catalog.test``, a name reserved by RFC 6761 that
does not resolve. It gets there through the address pin, which is deliberate:
the pin substitutes the TCP destination, and if it also substituted the name
the certificate is checked against, every test in this file would fail.
"""
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from django.test import override_settings

pytest.importorskip('cryptography')

from remote_framework.backends.http import HttpBackend  # noqa: E402
from remote_framework.exceptions import (  # noqa: E402
    RemoteConnectionError,
    SecurityError,
)
from remote_framework.tls import RotationWatcher, TLSConfig  # noqa: E402
from tests.certs import Authority, write_pem  # noqa: E402

SERVER_HOST = 'catalog.test'
TRUST_DOMAIN = 'example.test'
SERVER_ID = f'spiffe://{TRUST_DOMAIN}/ns/default/sa/catalog'
CLIENT_ID = f'spiffe://{TRUST_DOMAIN}/ns/default/sa/orders'


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_GET(self):
        self.server.received.append({
            'path': self.path,
            'peer_cert': self.connection.getpeercert(),
            # A reused connection keeps its source port; a new one cannot.
            # This is how the pool reset after a rotation becomes visible.
            'source_port': self.client_address[1],
        })
        body = json.dumps({'ok': True}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Silence."""


@pytest.fixture(scope='session')
def authority():
    return Authority('remote-framework-test-ca')


@pytest.fixture(scope='session')
def other_authority():
    """A CA nobody in these tests trusts."""
    return Authority('an-unrelated-ca')


@pytest.fixture
def pki(authority, other_authority, tmp_path):
    """Certificates on disk, in the shapes these tests need."""
    ca_path = write_pem(tmp_path / 'ca.pem', certificate=authority.certificate)
    other_ca_path = write_pem(tmp_path / 'other-ca.pem',
                              certificate=other_authority.certificate)

    # A conventional server certificate: the name is in a DNS SAN.
    key, cert = authority.issue('catalog', dns_names=[SERVER_HOST])
    named = write_pem(tmp_path / 'server.pem', certificate=cert, key=key)

    # A workload certificate: the identity is in a URI SAN and there is no
    # DNS SAN at all, which is what a SPIFFE SVID normally looks like.
    key, cert = authority.issue('catalog', spiffe_id=SERVER_ID)
    workload = write_pem(tmp_path / 'server-svid.pem',
                         certificate=cert, key=key)

    # One issued by a CA the client does not trust.
    key, cert = other_authority.issue('catalog', dns_names=[SERVER_HOST])
    untrusted = write_pem(tmp_path / 'server-untrusted.pem',
                          certificate=cert, key=key)

    key, cert = authority.issue('orders', spiffe_id=CLIENT_ID)
    client = write_pem(tmp_path / 'client.pem', certificate=cert, key=key)

    return {'ca': ca_path, 'other_ca': other_ca_path, 'named': named,
            'workload': workload, 'untrusted': untrusted, 'client': client,
            'dir': tmp_path}


@pytest.fixture
def tls_server():
    """Start a TLS server. Returns a factory; everything is torn down after."""
    running = []

    def start(certfile, client_ca=None):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile)
        if client_ca is not None:
            context.verify_mode = ssl.CERT_REQUIRED
            context.load_verify_locations(client_ca)

        httpd = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        httpd.received = []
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


@pytest.fixture
def resolves_to_loopback(monkeypatch):
    """Point the validator at loopback for ``catalog.test``.

    Only the validator's resolver. The name still does not resolve for
    anything else, so the connection can only be made through the pin.
    """
    import ipaddress
    monkeypatch.setattr(
        'remote_framework.security.resolve_hostname',
        lambda hostname, use_cache=True: [ipaddress.ip_address('127.0.0.1')])


def build_backend(server, **kwargs):
    port = server.server_address[1]
    kwargs.setdefault('base_url', f'https://{SERVER_HOST}:{port}/api')
    kwargs.setdefault('max_retries', 0)
    return HttpBackend(**kwargs)


def tls(**kwargs):
    from remote_framework.security import PROFILES
    kwargs.setdefault('profile', PROFILES['dev'])
    return TLSConfig(**kwargs)


class TestVerifyingTheServer:
    def test_a_private_ca_is_trusted_when_configured(
            self, pki, tls_server, resolves_to_loopback):
        server = tls_server(pki['named'])
        backend = build_backend(server, tls=tls(ca_bundle=pki['ca']))

        assert backend.request('GET', 'ping') == {'ok': True}

    def test_an_unknown_ca_is_refused(self, pki, tls_server,
                                      resolves_to_loopback):
        # The default trust store does not contain a CA invented ten
        # milliseconds ago, and neither does the bundle we pointed at.
        server = tls_server(pki['untrusted'])
        backend = build_backend(server, tls=tls(ca_bundle=pki['ca']))

        with pytest.raises(RemoteConnectionError):
            backend.request('GET', 'ping')

        assert server.received == []

    def test_a_ca_bundle_in_the_environment_does_not_replace_the_configured_one(
            self, pki, tls_server, resolves_to_loopback, monkeypatch):
        # requests reads REQUESTS_CA_BUNDLE on every call and let it override
        # session.verify, so the private CA was ignored wherever the variable
        # was set -- common in corporate images and CI containers.
        monkeypatch.setenv('REQUESTS_CA_BUNDLE', str(pki['other_ca']))
        server = tls_server(pki['named'])
        backend = build_backend(server, tls=tls(ca_bundle=pki['ca']))

        assert backend.request('GET', 'ping') == {'ok': True}

    def test_the_environment_cannot_widen_the_configured_trust(
            self, pki, tls_server, resolves_to_loopback, monkeypatch):
        # The direction that matters for security: the configured CA does not
        # vouch for this server, and a bundle in the environment that does
        # must not get it accepted.
        monkeypatch.setenv('REQUESTS_CA_BUNDLE', str(pki['ca']))
        server = tls_server(pki['named'])
        backend = build_backend(server, tls=tls(ca_bundle=pki['other_ca']))

        with pytest.raises(RemoteConnectionError):
            backend.request('GET', 'ping')

        assert server.received == []

    def test_with_no_bundle_configured_the_environment_still_counts(
            self, pki, tls_server, resolves_to_loopback, monkeypatch):
        # There it stands in for the system trust store, which is how a
        # corporate CA is usually installed.
        monkeypatch.setenv('REQUESTS_CA_BUNDLE', str(pki['ca']))
        server = tls_server(pki['named'])
        backend = build_backend(server, tls=tls())

        assert backend.request('GET', 'ping') == {'ok': True}

    def test_the_hostname_still_has_to_match(self, pki, tls_server,
                                             resolves_to_loopback):
        # The pin changed where the socket went, not what the certificate is
        # checked against. A certificate with no matching name is refused.
        server = tls_server(pki['workload'])
        backend = build_backend(server, tls=tls(ca_bundle=pki['ca']))

        with pytest.raises(RemoteConnectionError):
            backend.request('GET', 'ping')


class TestPresentingAClientCertificate:
    def test_the_server_receives_the_client_identity(
            self, pki, tls_server, resolves_to_loopback):
        server = tls_server(pki['named'], client_ca=pki['ca'])
        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], client_cert=pki['client']))

        backend.request('GET', 'ping')

        peer = server.received[0]['peer_cert']
        assert ('URI', CLIENT_ID) in peer['subjectAltName']

    def test_without_one_the_server_refuses(self, pki, tls_server,
                                            resolves_to_loopback):
        server = tls_server(pki['named'], client_ca=pki['ca'])
        backend = build_backend(server, tls=tls(ca_bundle=pki['ca']))

        with pytest.raises(RemoteConnectionError):
            backend.request('GET', 'ping')

    def test_the_certificate_reaches_the_session(self, pki, tls_server,
                                                 resolves_to_loopback):
        server = tls_server(pki['named'], client_ca=pki['ca'])

        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], client_cert=pki['client']))

        assert backend.session.cert == pki['client']
        assert backend.session.verify == pki['ca']


class TestWorkloadIdentity:
    """A SPIFFE SVID has no DNS SAN, so the name check cannot be the check."""

    def test_a_peer_from_the_trust_domain_is_accepted(
            self, pki, tls_server, resolves_to_loopback):
        server = tls_server(pki['workload'])
        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], spiffe_trust_domain=TRUST_DOMAIN))

        assert backend.request('GET', 'ping') == {'ok': True}

    def test_an_exact_identity_is_accepted(self, pki, tls_server,
                                           resolves_to_loopback):
        server = tls_server(pki['workload'])
        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], spiffe_allowed_ids=[SERVER_ID]))

        assert backend.request('GET', 'ping') == {'ok': True}

    def test_another_trust_domain_is_refused(self, pki, tls_server,
                                             resolves_to_loopback):
        server = tls_server(pki['workload'])
        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], spiffe_trust_domain='somewhere.else'))

        with pytest.raises(SecurityError, match='not accepted'):
            backend.request('GET', 'ping')

    def test_the_wrong_identity_is_refused_by_name(self, pki, tls_server,
                                                   resolves_to_loopback):
        server = tls_server(pki['workload'])
        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], spiffe_allowed_ids=[CLIENT_ID]))

        with pytest.raises(SecurityError) as caught:
            backend.request('GET', 'ping')

        assert SERVER_ID in str(caught.value)
        assert CLIENT_ID in str(caught.value)

    def test_the_request_never_reaches_a_refused_peer(
            self, pki, tls_server, resolves_to_loopback):
        # The identity is checked on the handshake, before anything is sent.
        # A peer that fails it must not see the request at all.
        server = tls_server(pki['workload'])
        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], spiffe_trust_domain='somewhere.else'))

        with pytest.raises(SecurityError):
            backend.request('GET', 'ping')

        assert server.received == []

    def test_a_server_without_an_svid_is_refused(self, pki, tls_server,
                                                 resolves_to_loopback):
        # The conventional certificate verifies fine and matches the hostname;
        # it simply carries no identity, and an identity was required.
        server = tls_server(pki['named'])
        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], spiffe_trust_domain=TRUST_DOMAIN))

        with pytest.raises(SecurityError, match='no verified SPIFFE identity'):
            backend.request('GET', 'ping')

    def test_it_is_a_full_mtls_handshake(self, pki, tls_server,
                                         resolves_to_loopback):
        # Both directions at once: the server checks the client's certificate,
        # the client checks the server's identity.
        server = tls_server(pki['workload'], client_ca=pki['ca'])
        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], client_cert=pki['client'],
            spiffe_trust_domain=TRUST_DOMAIN))

        backend.request('GET', 'ping')

        peer = server.received[0]['peer_cert']
        assert ('URI', CLIENT_ID) in peer['subjectAltName']


class TestRotation:
    def test_connections_are_reused_until_the_material_changes(
            self, pki, tls_server, resolves_to_loopback):
        server = tls_server(pki['named'], client_ca=pki['ca'])
        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], client_cert=pki['client']))

        backend.request('GET', 'ping')
        backend.request('GET', 'ping')

        ports = {call['source_port'] for call in server.received}
        assert len(ports) == 1, 'the pool should have reused the connection'

    def test_a_rotated_certificate_reopens_the_connection(
            self, pki, tls_server, resolves_to_loopback, authority):
        # Without this, the pooled connection goes on presenting the old
        # certificate until it expires -- with the file on disk perfectly
        # fresh and nothing in the configuration changed.
        server = tls_server(pki['named'], client_ca=pki['ca'])
        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], client_cert=pki['client']))
        # The real watcher only looks every few seconds; the test asks it to
        # look every time, which is the only thing being short-circuited here.
        backend._rotation = RotationWatcher(
            backend.tls.material_paths(), interval=0)

        backend.request('GET', 'ping')
        key, cert = authority.issue('orders', spiffe_id=CLIENT_ID)
        write_pem(pki['dir'] / 'client.pem', certificate=cert, key=key)
        backend.request('GET', 'ping')

        ports = {call['source_port'] for call in server.received}
        assert len(ports) == 2, 'the pool should have been dropped'

    def test_the_new_certificate_is_the_one_presented(
            self, pki, tls_server, resolves_to_loopback, authority):
        server = tls_server(pki['named'], client_ca=pki['ca'])
        backend = build_backend(server, tls=tls(
            ca_bundle=pki['ca'], client_cert=pki['client']))
        backend._rotation = RotationWatcher(
            backend.tls.material_paths(), interval=0)

        backend.request('GET', 'ping')
        rotated_id = f'spiffe://{TRUST_DOMAIN}/ns/default/sa/orders-v2'
        key, cert = authority.issue('orders', spiffe_id=rotated_id)
        write_pem(pki['dir'] / 'client.pem', certificate=cert, key=key)
        backend.request('GET', 'ping')

        presented = [dict(call['peer_cert'])['subjectAltName']
                     for call in server.received]
        assert ('URI', CLIENT_ID) in presented[0]
        assert ('URI', rotated_id) in presented[1]

    def test_no_client_material_means_no_watcher(self, pki, tls_server):
        # Nothing to rotate, so the request path should not pay a stat for it.
        server = tls_server(pki['named'])
        backend = build_backend(server, tls=tls(ca_bundle=pki['ca']))

        assert backend._rotation is not None  # the CA bundle can rotate too

        plain = build_backend(server, tls=tls())
        assert plain._rotation is None


class TestTheInternalProfileAcceptsACertificate:
    def test_a_client_certificate_is_an_identity(self, pki):
        # It is a better one than a header: it proves possession of a private
        # key that never left the process.
        with override_settings(REMOTE_MODEL_SECURITY_PROFILE='internal',
                               REMOTE_MODEL_AUTH_METHOD='none'):
            backend = HttpBackend(
                base_url='https://catalog.test/api',
                tls=TLSConfig(client_cert=pki['client']))

        assert backend.tls.presents_identity

    def test_without_one_it_still_refuses(self):
        with override_settings(REMOTE_MODEL_SECURITY_PROFILE='internal',
                               REMOTE_MODEL_AUTH_METHOD='none'):
            with pytest.raises(SecurityError, match='REMOTE_MODEL_TLS_CLIENT_CERT'):
                HttpBackend(base_url='https://catalog.test/api')


class TestTheSettingsPath:
    def test_the_posture_comes_from_settings(self, pki, tls_server,
                                             resolves_to_loopback):
        server = tls_server(pki['named'], client_ca=pki['ca'])
        port = server.server_address[1]

        with override_settings(REMOTE_MODEL_TLS_CA_BUNDLE=pki['ca'],
                               REMOTE_MODEL_TLS_CLIENT_CERT=pki['client']):
            backend = HttpBackend(
                base_url=f'https://{SERVER_HOST}:{port}/api', max_retries=0)

            assert backend.request('GET', 'ping') == {'ok': True}
