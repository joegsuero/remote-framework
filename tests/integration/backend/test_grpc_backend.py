"""The gRPC backend keeps every control of the HTTP one, or refuses to build.

Real gRPC servers on loopback, real TLS handshakes with throwaway
certificates; only the retry tests swap the transport for a scripted one.
"""
import asyncio
import datetime

import pytest

pytest.importorskip('grpc')

import grpc  # noqa: E402
from django.test import override_settings  # noqa: E402

from remote_framework import Field, Resource, action, contract_of, service  # noqa: E402
from remote_framework.backends.grpc_backend import (  # noqa: E402
    GrpcBackend,
    GrpcResponse,
    GrpcTransport,
)
from remote_framework.binding.protobuf import make_lock  # noqa: E402
from remote_framework.client import client, transport_of  # noqa: E402
from remote_framework.config import RemoteSettings, ServiceSettings  # noqa: E402
from remote_framework.deadlines import current_deadline, deadline  # noqa: E402
from remote_framework.exceptions import (  # noqa: E402
    ConfigurationError,
    RemoteAuthenticationError,
    RemoteConnectionError,
    SecurityError,
)
from remote_framework.grpc_server import HEALTH_METHOD, grpc_server, health_messages  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.pipeline import TransportError  # noqa: E402
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402
from remote_framework.serving import signed  # noqa: E402
from tests.certs import Authority, write_pem  # noqa: E402


@service(name='almacen', version='v1')
class Almacen:
    class Caja(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True)
        etiqueta: str = Field(max_length=20, filterable=True)

        @action()
        def medir(self) -> 'Caja': ...  # noqa: F821


LOCK = make_lock(Almacen)
CAJA = contract_of(Almacen).resource('Caja')
SEEN = {}


def medir(record):
    active = current_deadline()
    SEEN['remaining'] = None if active is None else active.remaining()
    return None


def store():
    return MemoryStore(CAJA, [{'id': 1, 'etiqueta': 'a'}])


@pytest.fixture
def served():
    servers = []

    def start(credentials=None, **options):
        options.setdefault('anonymous', 'authenticate' not in options)
        server = grpc_server(Almacen, {'Caja': store()}, '127.0.0.1:0',
                             credentials=credentials, actions={'Caja': {'medir': medir}},
                             lock=LOCK, **options)
        servers.append(server)
        return server.port
    yield start
    for server in servers:
        server.stop(0)


def backend(url, signing_key=None, signing_key_id=None, **kwargs):
    if signing_key is not None:
        from remote_framework.signing import RequestSigner
        kwargs['signer'] = RequestSigner(signing_key, key_id=signing_key_id)
    kwargs.setdefault('auth_method', 'none')
    kwargs.setdefault('max_retries', 0)
    kwargs.setdefault('circuit_breaker', NullCircuitBreaker())
    return GrpcBackend(Almacen, base_url=url, lock=LOCK, **kwargs)


class TestChoosingTheTransport:
    def section(self, **values):
        return ServiceSettings('almacen', values, base=RemoteSettings())

    def test_the_url_scheme_chooses_it(self):
        assert transport_of(self.section(url='grpcs://almacen:9001')) == 'grpc'
        assert transport_of(self.section(url='https://almacen/api')) == 'http'

    def test_a_transport_contradicting_the_url_is_refused(self):
        with pytest.raises(ConfigurationError, match='a gRPC url is grpc://'):
            transport_of(self.section(url='https://almacen/api', transport='grpc'))

    def test_client_builds_the_grpc_backend_from_remote_services(self, settings):
        settings.REMOTE_SERVICES = {'almacen': {'url': 'grpc://127.0.0.1:1',
                                                'protobuf_lock': None}}
        with pytest.raises(ConfigurationError, match='no protobuf lock'):
            client(Almacen)      # the scheme chose gRPC; the lock is what is missing


class TestBuildingIt:
    def test_the_url_can_follow_the_contract_positionally(self):
        # As HttpBackend('https://...'): the URL used to land on base_url twice
        # and raise "got multiple values".
        built = GrpcBackend(Almacen, 'grpc://127.0.0.1:9001', lock=LOCK, auth_method='none',
                            max_retries=0, circuit_breaker=NullCircuitBreaker())
        assert built.grpc_url == 'grpc://127.0.0.1:9001'
        assert built.base_url == 'http://127.0.0.1:9001'

    def test_anything_after_the_url_is_keyword_only(self):
        # HttpBackend's second positional is auth_method; here it would be the
        # lock. Refused by the signature rather than read as the wrong one.
        with pytest.raises(TypeError, match='positional'):
            GrpcBackend(Almacen, 'grpc://127.0.0.1:9001', LOCK)


class TestTheProfileStillDecides:
    @override_settings(REMOTE_MODEL_SECURITY_PROFILE='public')
    def test_plaintext_grpc_is_refused_where_https_is_required(self):
        # At once, and in gRPC's words: the check every request makes would
        # speak of an http URL nobody wrote.
        with pytest.raises(SecurityError, match='plaintext gRPC.*Use grpcs://'):
            backend('grpc://almacen.example:9001')

    @override_settings(REMOTE_MODEL_SECURITY_PROFILE='public')
    def test_a_plaintext_port_is_not_opened_where_https_is_required(self):
        with pytest.raises(SecurityError, match='plaintext'):
            grpc_server(Almacen, {'Caja': store()}, '127.0.0.1:0', anonymous=True,
                        actions={'Caja': {'medir': medir}}, lock=LOCK)

    @override_settings(REMOTE_MODEL_SECURITY_PROFILE='internal')
    def test_internal_wants_an_identity_and_refuses_loopback(self):
        with pytest.raises(SecurityError, match='authenticated identity'):
            backend('grpc://10.0.0.7:9001')
        signing = backend('grpc://127.0.0.1:9001', signing_key='k' * 32,
                          signing_key_id='tienda')
        with pytest.raises(SecurityError, match='loopback'):
            signing.get(_model(), 1)

    def test_unverified_tls_and_spiffe_are_refused_not_degraded(self, tmp_path):
        with pytest.raises(ConfigurationError, match='cannot be turned off'):
            backend('grpcs://localhost:9001', tls=_tls(verify=False, profile='dev'))
        ca = Authority()
        bundle = write_pem(tmp_path / 'ca.pem', certificate=ca.certificate)
        with pytest.raises(ConfigurationError, match='SPIFFE'):
            backend('grpcs://localhost:9001',
                    tls=_tls(ca_bundle=bundle, spiffe_trust_domain='example.org'))


class TestTheDestination:
    class Effect:
        def __init__(self, url, approved):
            self.url, self.approved = url, approved

    def test_the_channel_dials_the_approved_address_under_the_name(self):
        transport = GrpcTransport(backend('grpcs://almacen.internal:9001'))
        parts, secure, dialled, authority = transport._target(
            self.Effect('https://almacen.internal:9001/x/Y', ('10.0.0.7',)))
        assert (dialled, authority, secure) == ('10.0.0.7:9001', 'almacen.internal:9001', True)
        options = dict(transport._options(parts, secure, authority))
        # No second resolution, and the certificate is checked against the name.
        assert options['grpc.ssl_target_name_override'] == 'almacen.internal'
        assert options['grpc.enable_retries'] == 0

    def effect(self, port, *approved):
        message = backend(f'grpc://localhost:{port}').protobuf.to_message(
            'GetCajaRequest', {'pk': 1}).SerializeToString()

        class Effect:
            url = f'http://localhost:{port}/almacen.v1.Almacen/GetCaja'
            kwargs = {'headers': {}, 'data': message}
            timeout = 5
        Effect.approved = approved
        return Effect

    def test_an_approved_address_that_refuses_falls_over_to_the_next(self, served):
        # 127.0.0.2 is loopback with nothing listening on the port: refused
        # before anything is sent, as ::1 is in CI for a server on 127.0.0.1.
        port = served()
        transport = GrpcTransport(backend(f'grpc://localhost:{port}'))
        answer = transport.send(self.effect(port, '127.0.0.2', '127.0.0.1'))

        assert answer.status_code == 200
        # And the one that refuses is dialled last from then on, once it has
        # had its turn.
        transport.send(self.effect(port, '127.0.0.2', '127.0.0.1'))
        assert [transport.addresses(self.effect(port, '127.0.0.2', '127.0.0.1'))
                for _ in range(2)] == [['127.0.0.1', '127.0.0.2']] * 2

    def test_with_no_address_answering_the_last_failure_is_the_error(self, served):
        port = served()
        transport = GrpcTransport(backend(f'grpc://localhost:{port}'))
        with pytest.raises(TransportError, match='failed to connect'):
            transport.send(self.effect(port + 1 if port < 65535 else port - 1,
                                       '127.0.0.2', '127.0.0.1'))

    def test_the_asynchronous_transport_falls_over_too(self, served):
        from remote_framework.backends.grpc_backend import AsyncGrpcTransport
        port = served()

        async def main():
            transport = AsyncGrpcTransport(backend(f'grpc://localhost:{port}'))
            try:
                return await transport.send(self.effect(port, '127.0.0.2', '127.0.0.1'))
            finally:
                await transport.aclose()
        assert asyncio.run(main()).status_code == 200

    def test_a_server_that_answers_unavailable_is_asked_once(self):
        # It was reached: the request may have done its work there, so it is
        # not sent to the next address -- the policy's retry decides, by method.
        from concurrent import futures
        calls = []

        def busy(request, context):
            calls.append(request)
            context.abort(grpc.StatusCode.UNAVAILABLE, 'busy')

        class Busy(grpc.GenericRpcHandler):
            def service(self, details):
                return grpc.unary_unary_rpc_method_handler(busy)
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
        server.add_generic_rpc_handlers((Busy(),))
        # On every address, so the next one would answer as well.
        port = server.add_insecure_port('0.0.0.0:0')
        server.start()
        try:
            transport = GrpcTransport(backend(f'grpc://localhost:{port}'))
            with pytest.raises(TransportError, match='busy'):
                transport.send(self.effect(port, '127.0.0.2', '127.0.0.1'))
        finally:
            server.stop(0)
        assert len(calls) == 1

    def test_an_unavailable_after_connecting_is_not_sent_elsewhere(self):
        # A write that may have reached the server must not be sent again to
        # another address: only a failure to connect proves nothing left.
        from remote_framework.backends.grpc_backend import _never_connected

        class Failed:
            def __init__(self, details):
                self._details = details

            def code(self):
                return grpc.StatusCode.UNAVAILABLE

            def details(self):
                return self._details
        assert _never_connected(Failed('failed to connect to all addresses; last error: x'))
        assert not _never_connected(Failed('Socket closed'))

    @override_settings(REMOTE_MODEL_SECURITY_PROFILE='internal')
    def test_under_internal_the_environments_proxy_is_not_used(self):
        built = backend('grpc://10.0.0.7:9001', signing_key='k' * 32, signing_key_id='t')
        transport = GrpcTransport(built)
        parts, secure, _, authority = transport._target(
            self.Effect('http://10.0.0.7:9001/x/Y', ('10.0.0.7',)))
        assert dict(transport._options(parts, secure, authority))['grpc.enable_http_proxy'] == 0


class TestTls:
    @pytest.fixture
    def pki(self, tmp_path):
        ca, other = Authority(), Authority('other-ca')
        key, cert = ca.issue('almacen', dns_names=['localhost'])
        client_key, client_cert = ca.issue('tienda')
        return {
            'ca': write_pem(tmp_path / 'ca.pem', certificate=ca.certificate),
            'other': write_pem(tmp_path / 'other.pem', certificate=other.certificate),
            'server_key': key, 'server_cert': cert,
            'client': write_pem(tmp_path / 'client.pem', certificate=client_cert,
                                key=client_key),
            'ca_cert': ca.certificate,
        }

    def credentials(self, pki, mutual=False):
        from cryptography.hazmat.primitives import serialization
        key = pki['server_key'].private_bytes(serialization.Encoding.PEM,
                                              serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption())
        cert = pki['server_cert'].public_bytes(serialization.Encoding.PEM)
        root = pki['ca_cert'].public_bytes(serialization.Encoding.PEM)
        return grpc.ssl_server_credentials([(key, cert)], root_certificates=root,
                                           require_client_auth=mutual)

    def test_a_trusted_server_answers(self, served, pki):
        port = served(credentials=self.credentials(pki))
        remote = backend(f'grpcs://localhost:{port}', tls=_tls(ca_bundle=pki['ca']))
        assert remote.get(_model(), 1).etiqueta == 'a'

    def test_a_server_from_another_authority_is_not_talked_to(self, served, pki):
        port = served(credentials=self.credentials(pki))
        remote = backend(f'grpcs://localhost:{port}', tls=_tls(ca_bundle=pki['other']))
        with pytest.raises(RemoteConnectionError):
            remote.get(_model(), 1)

    def test_mutual_tls_wants_the_client_certificate(self, served, pki):
        port = served(credentials=self.credentials(pki, mutual=True))
        without = backend(f'grpcs://localhost:{port}', tls=_tls(ca_bundle=pki['ca']))
        with pytest.raises(RemoteConnectionError):
            without.get(_model(), 1)
        mutual = backend(f'grpcs://localhost:{port}',
                         tls=_tls(ca_bundle=pki['ca'], client_cert=pki['client']))
        assert mutual.get(_model(), 1).id == 1


class TestThePolicyIsTheHttpOne:
    class Scripted:
        """Fails with a network error first, then answers."""
        rotation = None

        def __init__(self, answer):
            self.calls, self.answer = [], answer

        def send(self, effect):
            self.calls.append(effect.method)
            if len(self.calls) == 1:
                raise TransportError(OSError('connection refused'))
            return self.answer

    def test_a_read_is_retried_after_a_network_failure_and_a_create_is_not(self):
        remote = backend('grpc://127.0.0.1:1', max_retries=2)
        record = remote.protobuf.record(CAJA, {'id': 1, 'etiqueta': 'a'})
        remote.transport = self.Scripted(GrpcResponse(200, record.SerializeToString()))
        assert remote.get(_model(), 1).id == 1
        assert remote.transport.calls == ['GET', 'GET']

        remote.transport = self.Scripted(GrpcResponse(200, record.SerializeToString()))
        with pytest.raises(RemoteConnectionError, match='not retried|POST'):
            remote.create(_model(), {'etiqueta': 'b'})
        assert remote.transport.calls == ['POST']

    def test_a_create_with_the_callers_key_is_retried(self):
        # The key is the promise that the server answers a repeat.
        remote = backend('grpc://127.0.0.1:1', max_retries=2)
        record = remote.protobuf.record(CAJA, {'id': 1, 'etiqueta': 'b'})
        remote.transport = self.Scripted(GrpcResponse(200, record.SerializeToString()))
        assert remote.create(_model(), {'etiqueta': 'b'}, idempotency_key='alta-b').id == 1
        assert remote.transport.calls == ['POST', 'POST']

    def test_and_so_is_an_awaited_one(self):
        remote = backend('grpc://127.0.0.1:1', max_retries=2)
        record = remote.protobuf.record(CAJA, {'id': 1, 'etiqueta': 'b'})

        class Awaited(self.Scripted):
            async def send(self, effect):
                return super().send(effect)

        remote.async_transport = Awaited(GrpcResponse(200, record.SerializeToString()))
        created = asyncio.run(remote.acreate(_model(), {'etiqueta': 'b'},
                                             idempotency_key='alta-b'))
        assert created.id == 1 and remote.async_transport.calls == ['POST', 'POST']

    def test_the_deadline_reaches_the_server(self, served):
        port = served()
        remote = backend(f'grpc://127.0.0.1:{port}')
        with deadline(2.0):
            remote.act(_model(), 1, CAJA.action('medir'), {})
        assert 0 < SEEN['remaining'] <= 2.0

    def test_a_plain_grpc_clients_own_timeout_is_the_servers_deadline(self, served):
        # A client in another language sends no framework header: gRPC's own
        # timeout is the only budget it gives, and the server must honour it.
        port = served()
        b = backend('grpc://127.0.0.1:1')
        request = b.protobuf.to_message('MedirCajaRequest', {'pk': 1}).SerializeToString()
        channel = grpc.insecure_channel(f'127.0.0.1:{port}')
        channel.unary_unary('/almacen.v1.Almacen/MedirCaja')(request, timeout=1.5)
        channel.close()
        # gRPC rounds the timeout up when it encodes grpc-timeout, so the
        # server can see a hair more than 1.5 s; without it, None.
        assert SEEN['remaining'] is not None and 0 < SEEN['remaining'] < 1.6

    def test_a_repeated_create_under_one_key_creates_once(self, served):
        # The key travels as metadata, and the door keeps it as
        # every HTTP door does.
        port = served()
        b = backend('grpc://127.0.0.1:1')
        values = b.protobuf.to_message('CajaInput', {'etiqueta': 'nueva'})
        request = b.protobuf.message('CreateCajaRequest')(values=values, fields=['etiqueta'])
        channel = grpc.insecure_channel(f'127.0.0.1:{port}')
        create = channel.unary_unary('/almacen.v1.Almacen/CreateCaja')
        answers = [create(request.SerializeToString(),
                          metadata=(('idempotency-key', 'alta-1'),)) for _ in range(2)]
        listed = channel.unary_unary('/almacen.v1.Almacen/ListCaja')(
            b.protobuf.message('ListCajaRequest')().SerializeToString())
        channel.close()

        assert answers[0] == answers[1]
        assert b.protobuf.message('CajaPage').FromString(listed).count == 2

    def test_a_signature_is_for_one_method(self, served):
        port = served(authenticate=signed({'tienda': 'k' * 32}))
        good = backend(f'grpc://127.0.0.1:{port}', signing_key='k' * 32,
                       signing_key_id='tienda')
        assert good.get(_model(), 1).id == 1
        # Signed bytes replayed against another method of the same service.
        transport = good.transport
        message = good.protobuf.to_message('GetCajaRequest', {'pk': 1}).SerializeToString()

        class Effect:
            url = f'http://127.0.0.1:{port}/almacen.v1.Almacen/GetCaja'
            approved = ('127.0.0.1',)
            kwargs = {'headers': {}}
        metadata = transport.metadata(Effect, '/almacen.v1.Almacen/GetCaja', message)
        call = transport.channel(Effect).unary_unary('/almacen.v1.Almacen/MedirCaja')
        with pytest.raises(grpc.RpcError) as caught:
            call(message, metadata=metadata, timeout=5)
        assert caught.value.code() == grpc.StatusCode.UNAUTHENTICATED

    def test_a_nonce_store_that_cannot_answer_is_unavailable_not_a_pass(self, served):
        from remote_framework.redis import SharedStoreUnavailable

        class Down:
            def add_if_new(self, nonce, ttl):
                raise SharedStoreUnavailable('Redis did not answer (ConnectionError)')
        port = served(authenticate=signed({'tienda': 'k' * 32}, nonce_store=Down()))
        b = backend(f'grpc://127.0.0.1:{port}', signing_key='k' * 32, signing_key_id='tienda')
        message = b.protobuf.to_message('GetCajaRequest', {'pk': 1}).SerializeToString()

        class Effect:
            url = f'http://127.0.0.1:{port}/almacen.v1.Almacen/GetCaja'
            approved = ('127.0.0.1',)
            kwargs = {'headers': {}}
        metadata = b.transport.metadata(Effect, '/almacen.v1.Almacen/GetCaja', message)
        call = b.transport.channel(Effect).unary_unary('/almacen.v1.Almacen/GetCaja')
        with pytest.raises(grpc.RpcError) as caught:
            call(message, metadata=metadata, timeout=5)
        assert caught.value.code() == grpc.StatusCode.UNAVAILABLE
        assert 'Redis' in caught.value.details()

    def test_a_bad_key_is_an_authentication_error(self, served):
        port = served(authenticate=signed({'tienda': 'k' * 32}))
        with pytest.raises(RemoteAuthenticationError):
            backend(f'grpc://127.0.0.1:{port}', signing_key='x' * 32,
                    signing_key_id='tienda').get(_model(), 1)

    def test_the_standard_health_check_is_open_to_a_probe(self, served):
        port = served(authenticate=signed({'tienda': 'k' * 32}))
        request_class, response_class = health_messages()
        channel = grpc.insecure_channel(f'127.0.0.1:{port}')
        check = channel.unary_unary(HEALTH_METHOD,
                                    request_serializer=lambda m: m.SerializeToString(),
                                    response_deserializer=response_class.FromString)
        assert check(request_class(service=''), timeout=5).status == 1
        assert check(request_class(service='almacen.v1.Almacen'), timeout=5).status == 1
        with pytest.raises(grpc.RpcError) as caught:
            check(request_class(service='otro.v1.Otro'), timeout=5)
        assert caught.value.code() == grpc.StatusCode.NOT_FOUND
        channel.close()


def _model():
    return client(Almacen, backend=object.__new__(GrpcBackend)).Caja._model


@service(name='despacho', version='v1')
class Despacho:
    class Envio(Resource, operations=['list', 'get'], callers=['tienda']):
        id: int = Field(pk=True)


@pytest.mark.parametrize('key_id, refused', [('tienda', None), ('otro', 'denied'),
                                             (None, 'unauthenticated')])
def test_over_grpc_the_key_id_that_signed_is_the_caller(key_id, refused):
    from remote_framework.exceptions import RemoteAuthenticationError, RemotePermissionDenied
    lock = make_lock(Despacho)
    keys = {'tienda': 't' * 32, 'otro': 'o' * 32}
    if key_id is None:
        server = grpc_server(Despacho, {'Envio': MemoryStore(
            contract_of(Despacho).resource('Envio'), [{'id': 1}])}, '127.0.0.1:0',
            anonymous=True, lock=lock)
    else:
        server = grpc_server(Despacho, {'Envio': MemoryStore(
            contract_of(Despacho).resource('Envio'), [{'id': 1}])}, '127.0.0.1:0',
            authenticate=signed(keys), lock=lock)
    try:
        options = {}
        if key_id is not None:
            from remote_framework.signing import RequestSigner
            options['signer'] = RequestSigner(keys[key_id], key_id=key_id)
        remote = client(Despacho, backend=GrpcBackend(
            Despacho, base_url=f'grpc://127.0.0.1:{server.port}', lock=lock,
            auth_method='none', max_retries=0, circuit_breaker=NullCircuitBreaker(),
            **options)).Envio
        if refused is None:
            assert remote.get(1).id == 1
        else:
            expected = (RemotePermissionDenied if refused == 'denied'
                        else RemoteAuthenticationError)
            with pytest.raises(expected):
                remote.get(1)
    finally:
        server.stop(0)


def _tls(profile='dev', **values):
    from remote_framework.security import get_profile
    from remote_framework.tls import TLSConfig
    return TLSConfig(profile=get_profile(profile), **values)


def test_timestamps_survive_a_real_round_trip(served):
    # Covered value by value in the conformance row; here only the unit:
    # whole seconds and microseconds both survive.
    moment = datetime.datetime(2024, 2, 29, 23, 59, 59, 123456, tzinfo=datetime.timezone.utc)
    from remote_framework.binding.protobuf import ProtobufBinding

    @service(name='reloj', version='v1')
    class Reloj:
        class Marca(Resource, operations=['get']):
            id: int = Field(pk=True)
            cuando: datetime.datetime

    b = ProtobufBinding(Reloj, make_lock(Reloj))
    marca = contract_of(Reloj).resource('Marca')
    message = b.record(marca, {'id': 1, 'cuando': moment.isoformat()})
    back = b.record_values(marca, b.message('Marca').FromString(message.SerializeToString()))
    assert datetime.datetime.fromisoformat(back['cuando']) == moment

