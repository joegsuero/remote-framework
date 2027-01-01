"""Who answers over gRPC, and the certificates that are replaced while it runs.

Real servers on loopback and real handshakes, with throwaway certificates. The
service is reached by a name that does not resolve, through the address pin.
"""
import asyncio
import datetime
import functools
import gc
import logging
import os
import ssl
import stat
import threading
from concurrent import futures

import pytest

pytest.importorskip('grpc')
pytest.importorskip('cryptography')

import grpc  # noqa: E402
from cryptography import x509  # noqa: E402

from remote_framework import Field, Resource, action, client, service  # noqa: E402
from remote_framework import grpc_server as door  # noqa: E402
from remote_framework.backends import grpc_backend  # noqa: E402
from remote_framework.backends.grpc_backend import GrpcBackend  # noqa: E402
from remote_framework.binding.protobuf import make_lock  # noqa: E402
from remote_framework.exceptions import (  # noqa: E402
    ConfigurationError,
    RemoteConnectionError,
    RemoteTimeout,
    SecurityError,
)
from remote_framework.grpc_server import grpc_handlers, server_credentials  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402
from remote_framework.tls import TLSConfig  # noqa: E402
from tests.certs import Authority, write_pem  # noqa: E402
from tests.integration.backend.test_grpc_dead_connections import (  # noqa: E402
    Proxy,
    Resolver,
    until,
)

SHOP = 'spiffe://prod.example/shop'


@service(name='shop', version='v1')
class Shop:
    class Item(Resource, operations=['list', 'get']):
        id: int = Field(pk=True)
        name: str

        @action()
        def wait(self) -> 'Item': ...  # noqa: F821


LOCK = make_lock(Shop)


class Seen(grpc.ServerInterceptor):
    """The certificate each call came with, and the connection it came on."""

    def __init__(self):
        self.calls = []

    def intercept_service(self, continuation, details):
        handler = continuation(details)

        def record(request, context):
            pem = context.auth_context().get('x509_pem_cert')
            name = x509.load_pem_x509_certificate(pem[0]).subject.rfc4514_string() if pem else None
            self.calls.append((name, context.peer()))
            return handler.unary_unary(request, context)
        return grpc.unary_unary_rpc_method_handler(
            record, handler.request_deserializer, handler.response_serializer)


class Pki:
    def __init__(self, directory):
        self.directory = directory
        self.authority, self.stranger = Authority(), Authority('stranger')
        self.ca = write_pem(directory / 'ca.pem', certificate=self.authority.certificate)

    def write(self, file, name='shop', authority=None, **names):
        """A certificate and its key, in one file, as a SPIFFE helper can leave them."""
        key, certificate = (authority or self.authority).issue(name, **names)
        return write_pem(self.directory / file, certificate=certificate, key=key)


@pytest.fixture
def pki(tmp_path):
    return Pki(tmp_path)


@pytest.fixture
def waiting():
    event = threading.Event()
    yield event
    event.set()


@pytest.fixture
def start(waiting):
    servers = []

    def start(certificate, address='127.0.0.1:0', client_ca=None, items=1):
        server = grpc.server(futures.ThreadPoolExecutor(16), interceptors=[seen := Seen()],
                             options=[('grpc.so_reuseport', 0)],
                             handlers=grpc_handlers(
                                 Shop, {'Item': MemoryStore(Shop.Item, [
                                     {'id': n + 1, 'name': 'x' * 1000} for n in range(items)])},
                                 anonymous=True, lock=LOCK,
                                 actions={'Item': {'wait': lambda record: waiting.wait(10) and None}}))
        server.port = server.add_secure_port(
            address, server_credentials(certificate, client_ca=client_ca))
        server.seen = seen
        server.start()
        servers.append(server)
        return server
    yield start
    for server in servers:
        server.stop(0)


@pytest.fixture
def shop():
    made = []

    def shop(port, ca, *addresses, timeout=5, certificate=None, key=None, **spiffe):
        backend = GrpcBackend(
            Shop, base_url=f'grpcs://shop.internal:{port}', lock=LOCK, auth_method='none',
            max_retries=0, timeout=timeout, circuit_breaker=NullCircuitBreaker(),
            tls=TLSConfig(ca_bundle=ca, client_cert=certificate, client_key=key, **spiffe))
        backend._url_validator = Resolver(*(addresses or ['127.0.0.1']))
        for transport in (backend.transport, backend.async_transport):
            transport.rotation._interval = 0
        made.append(backend)
        return client(Shop, backend=backend)
    yield shop
    for backend in made:
        backend.close()


def blocking(remote, pk=1):
    return remote.Item.get(pk)


def awaited(remote, pk=1):
    async def get():
        try:
            return await remote.Item.aget(pk)
        finally:
            await remote.backend.aclose()
    return asyncio.run(get())


both = pytest.mark.parametrize('get', [blocking, awaited])


class TestWhoAnswers:
    @both
    @pytest.mark.parametrize('required', [
        {'spiffe_trust_domain': 'prod.example'}, {'spiffe_allowed_ids': [SHOP]}])
    def test_the_workload_it_has_to_be(self, pki, start, shop, get, required):
        # No DNS name in it, which grpcio by itself refuses.
        server = start(pki.write('shop.pem', spiffe_id=SHOP))
        assert get(shop(server.port, pki.ca, **required)).id == 1

    @both
    @pytest.mark.parametrize('names, said', [
        ({'spiffe_id': 'spiffe://prod.example/orders'}, 'presented spiffe://prod.example/orders'),
        # Paths tell one workload from another by their case too.
        ({'spiffe_id': 'spiffe://prod.example/SHOP'}, 'not accepted'),
        ({'dns_names': ['shop.internal']}, 'no verified SPIFFE identity'),
        # The same words, but not as an identity.
        ({'dns_names': [SHOP]}, 'no verified SPIFFE identity')])
    def test_another_one_gets_nothing(self, pki, start, shop, get, names, said):
        server = start(pki.write('other.pem', **names))
        with pytest.raises(SecurityError, match=said):
            get(shop(server.port, pki.ca, spiffe_allowed_ids=[SHOP]))
        assert server.seen.calls == []

    @both
    def test_an_identity_signed_by_a_stranger_is_none(self, pki, start, shop, get):
        server = start(pki.write('fake.pem', authority=pki.stranger, spiffe_id=SHOP))
        # And it says why, where gRPC would say that the socket was closed.
        with pytest.raises(RemoteConnectionError, match='certificate verify failed'):
            get(shop(server.port, pki.ca, spiffe_allowed_ids=[SHOP]))
        assert server.seen.calls == []

    def test_it_is_asked_again_on_every_connection(self, pki, start, shop):
        server = start(pki.write('shop.pem', spiffe_id=SHOP))
        remote = shop(server.port, pki.ca, spiffe_allowed_ids=[SHOP])
        remote.Item.get(1)
        server.stop(0).wait()

        impostor = start(pki.write('orders.pem', spiffe_id='spiffe://prod.example/orders'),
                         f'127.0.0.1:{server.port}')
        # gRPC opens the connection again by itself, and the channel is the same.
        with pytest.raises(SecurityError, match='not accepted'):
            until(lambda: _refused_by_the_network(remote))
        assert impostor.seen.calls == []
        impostor.stop(0).wait()

        start(pki.write('shop.pem', spiffe_id=SHOP), f'127.0.0.1:{server.port}')
        assert until(lambda: _answers(remote))
        peer = f'127.0.0.1:{server.port}', f'shop.internal:{server.port}'
        assert remote.backend.transport._relay.refused(*peer) is None

    def test_the_next_replica_answers_for_one_that_is_down(self, pki, start, shop):
        server = start(pki.write('shop.pem', spiffe_id=SHOP), '127.0.0.3:0')
        remote = shop(server.port, pki.ca, '127.0.0.2', '127.0.0.3',
                      spiffe_allowed_ids=[SHOP])
        assert [remote.Item.get(1).id for _ in range(4)] == [1] * 4

    def test_with_nobody_there_it_says_so(self, pki, shop):
        remote = shop(1, pki.ca, spiffe_allowed_ids=[SHOP])
        with pytest.raises(RemoteConnectionError, match='[Cc]onnect call failed'):
            remote.Item.get(1)

    def test_a_server_that_does_not_speak_http2_is_told_from_an_impostor(self, pki, shop):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(pki.write('shop.pem', spiffe_id=SHOP))

        async def scenario():
            plain = await asyncio.start_server(lambda r, w: None, '127.0.0.1', 0, ssl=context)
            port = plain.sockets[0].getsockname()[1]
            remote = shop(port, pki.ca, spiffe_allowed_ids=[SHOP])
            with pytest.raises(RemoteConnectionError, match='does not speak HTTP/2'):
                await remote.Item.aget(1)
            await remote.backend.aclose()
            plain.close()
        asyncio.run(scenario())


def _answers(remote):
    try:
        return remote.Item.get(1).id == 1
    except (RemoteConnectionError, SecurityError):
        return False


def _refused_by_the_network(remote):
    try:
        remote.Item.get(1)
    except RemoteConnectionError:
        return False


class TestTheConnectionUnderneath:
    """What the relay must not change for who is called through it."""

    def remote(self, pki, start, shop, **options):
        server = start(pki.write('shop.pem', spiffe_id=SHOP), client_ca=pki.ca,
                       items=options.pop('items', 1))
        mine = pki.write('mine.pem', 'orders', spiffe_id='spiffe://prod.example/orders')
        return server, shop(server.port, pki.ca, certificate=mine,
                            spiffe_allowed_ids=[SHOP], **options)

    def test_this_sides_certificate_is_presented(self, pki, start, shop):
        server, remote = self.remote(pki, start, shop)
        remote.Item.get(1), remote.Item.get(1)
        assert [name for name, _ in server.seen.calls] == ['CN=orders'] * 2
        assert len({peer for _, peer in server.seen.calls}) == 1

    def test_a_service_that_wants_another_certificate_says_no(self, pki, start, shop):
        server = start(pki.write('shop.pem', spiffe_id=SHOP), client_ca=pki.ca)
        strange = pki.write('strange.pem', authority=pki.stranger)
        remote = shop(server.port, pki.ca, certificate=strange, spiffe_allowed_ids=[SHOP])
        with pytest.raises(RemoteConnectionError):
            remote.Item.get(1)
        assert server.seen.calls == []

    def test_large_answers_and_many_calls_at_once(self, pki, start, shop):
        _, remote = self.remote(pki, start, shop, items=3000)
        with futures.ThreadPoolExecutor(8) as pool:
            sizes = list(pool.map(lambda _: len(list(remote.Item.objects.all())), range(8)))
            ids = list(pool.map(lambda n: remote.Item.get(n).id, range(1, 200)))
        assert sizes == [3000] * 8 and ids == list(range(1, 200))

    def test_a_connection_the_network_drops_is_replaced_too(
            self, pki, start, shop, monkeypatch):
        class Clock:
            now = 1000.0
        monkeypatch.setattr(grpc_backend, '_now', lambda: Clock.now)
        server = start(pki.write('shop.pem', spiffe_id=SHOP))
        proxy = Proxy(server.port)
        remote = shop(proxy.port, pki.ca, timeout=0.5, spiffe_allowed_ids=[SHOP])
        remote.Item.get(1)
        proxy.drop()
        with pytest.raises(RemoteTimeout):
            remote.Item.get(1)
        Clock.now += 20
        assert remote.Item.get(1).id == 1
        assert proxy.accepted == 2
        proxy.listener.close()

    def test_the_connection_ends_when_grpc_ends_its_own(self, pki, start, shop):
        server = start(pki.write('shop.pem', spiffe_id=SHOP))
        proxy = Proxy(server.port)
        remote = shop(proxy.port, pki.ca, spiffe_allowed_ids=[SHOP])
        remote.Item.get(1)
        remote.backend.transport._channels.clear()
        assert until(lambda: gc.collect() is not None and proxy.closed == 1)
        proxy.listener.close()

    def test_its_socket_is_this_users_alone_and_goes_with_the_client(self, pki, start, shop):
        _, remote = self.remote(pki, start, shop)
        remote.Item.get(1)
        relay = remote.backend.transport._relay
        directory = relay._directory
        assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
        remote.backend.close()
        assert not os.path.exists(directory)
        assert until(lambda: not _relays())
        # And it can be used again, as any other client after close().
        assert remote.Item.get(1).id == 1

    def test_one_nobody_closed_goes_with_the_client_as_well(self, pki, start):
        server = start(pki.write('shop.pem', spiffe_id=SHOP))
        backend = GrpcBackend(
            Shop, base_url=f'grpcs://shop.internal:{server.port}', lock=LOCK,
            auth_method='none', max_retries=0, circuit_breaker=NullCircuitBreaker(),
            tls=TLSConfig(ca_bundle=pki.ca, spiffe_allowed_ids=[SHOP]))
        backend._url_validator = Resolver('127.0.0.1')
        client(Shop, backend=backend).Item.get(1)
        directory = backend.transport._relay._directory
        del backend
        assert until(lambda: gc.collect() is not None and not os.path.exists(directory))
        assert until(lambda: not _relays())

    def test_a_replica_that_went_away_leaves_no_socket(self, pki, start, shop, monkeypatch):
        class Clock:
            now = 1000.0
        monkeypatch.setattr(grpc_backend, '_now', lambda: Clock.now)
        certificate = pki.write('shop.pem', spiffe_id=SHOP)
        first = start(certificate, '127.0.0.2:0')
        start(certificate, f'127.0.0.3:{first.port}')
        remote = shop(first.port, pki.ca, '127.0.0.2', spiffe_allowed_ids=[SHOP])
        remote.Item.get(1)
        remote.backend._url_validator.addresses = ('127.0.0.3',)
        Clock.now += grpc_backend.CHANNEL_IDLE + 1
        remote.Item.get(1)
        relay = remote.backend.transport._relay
        assert [dialled for dialled, _ in relay._sockets] == [f'127.0.0.3:{first.port}']
        assert len(os.listdir(relay._directory)) == 1


def _relays():
    return [thread for thread in threading.enumerate() if thread.name == 'remote-grpc-tls']


def _not_allowed(*paths):
    raise PermissionError('not yet')


@pytest.mark.parametrize('spiffe', [{}, {'spiffe_allowed_ids': [SHOP]}],
                         ids=['tls by grpcio', 'tls by the relay'])
class TestACertificateReplacedOnDisk:
    @pytest.fixture
    def called(self, pki, start, shop, spiffe):
        server = start(pki.write('shop.pem', dns_names=['shop.internal'], spiffe_id=SHOP),
                       client_ca=pki.ca)
        remote = shop(server.port, pki.ca, certificate=pki.write('mine.pem', 'first'), **spiffe)
        return server, remote

    def test_is_presented_without_a_restart(self, pki, called, caplog):
        caplog.set_level(logging.INFO)
        server, remote = called
        remote.Item.get(1), remote.Item.get(1)
        pki.write('mine.pem', 'second')
        remote.Item.get(1), remote.Item.get(1)
        assert [name for name, _ in server.seen.calls] == [
            'CN=first', 'CN=first', 'CN=second', 'CN=second']
        # One connection for each, and not one for each call.
        assert len({peer for _, peer in server.seen.calls}) == 2
        assert caplog.text.count('TLS material rotated') == 1

    def test_by_the_blocking_and_the_awaited_calls_of_one_client(self, pki, called):
        server, remote = called

        async def scenario():
            remote.Item.get(1)
            await remote.Item.aget(1)
            pki.write('mine.pem', 'second')
            remote.Item.get(1)
            await remote.Item.aget(1)
            await remote.backend.aclose()
        asyncio.run(scenario())
        assert [name for name, _ in server.seen.calls] == [
            'CN=first', 'CN=first', 'CN=second', 'CN=second']

    def test_while_a_call_underway_ends_on_the_old_one(self, pki, called, waiting):
        server, remote = called
        with futures.ThreadPoolExecutor(1) as pool:
            running = pool.submit(remote.Item.wait, 1)
            assert until(lambda: server.seen.calls)
            pki.write('mine.pem', 'second')
            remote.Item.get(1)
            waiting.set()
            assert running.result().id == 1
        assert [name for name, _ in server.seen.calls] == ['CN=first', 'CN=second']

    def test_half_replaced_it_waits_for_the_other_half(self, pki, start, shop, spiffe, caplog):
        server = start(pki.write('shop.pem', dns_names=['shop.internal'], spiffe_id=SHOP),
                       client_ca=pki.ca)
        key, certificate = pki.authority.issue('first')
        mine = write_pem(pki.directory / 'mine.crt', certificate=certificate)
        its_key = write_pem(pki.directory / 'mine.key', key=key)
        remote = shop(server.port, pki.ca, certificate=mine, key=its_key, **spiffe)
        remote.Item.get(1)

        key, certificate = pki.authority.issue('second')
        write_pem(pki.directory / 'mine.crt', certificate=certificate)
        for _ in range(3):
            remote.Item.get(1)
        assert 'it cannot be used yet' in caplog.text
        write_pem(pki.directory / 'mine.key', key=key)
        remote.Item.get(1)
        assert [name for name, _ in server.seen.calls] == ['CN=first'] * 4 + ['CN=second']

    def test_one_that_cannot_be_read_yet_is_tried_again(self, pki, called, monkeypatch):
        # Written by another user and handed over after: what it says of itself on
        # disk, its size and its time, does not change any more.
        server, remote = called
        remote.Item.get(1)
        pki.write('mine.pem', 'second')
        with monkeypatch.context() as patch:
            patch.setattr(grpc_backend, 'read_material', _not_allowed)
            remote.Item.get(1)
        remote.Item.get(1)
        assert [name for name, _ in server.seen.calls] == ['CN=first', 'CN=first', 'CN=second']

    def test_a_new_authority_is_believed_and_the_old_one_no_longer(
            self, pki, start, shop, spiffe):
        names = {'dns_names': ['shop.internal'], 'spiffe_id': SHOP}
        server = start(pki.write('shop.pem', **names))
        bundle = write_pem(pki.directory / 'bundle.pem', certificate=pki.authority.certificate)
        remote = shop(server.port, bundle, **spiffe)
        remote.Item.get(1)
        write_pem(pki.directory / 'bundle.pem', certificate=pki.stranger.certificate)
        with pytest.raises(RemoteConnectionError):
            remote.Item.get(1)

    def test_files_that_never_belonged_together_are_named_at_the_first_call(
            self, pki, shop, spiffe):
        mine = pki.write('mine.pem', 'first')
        key = write_pem(pki.directory / 'other.key', key=pki.authority.issue('second')[0])
        remote = shop(1, pki.ca, certificate=mine, key=key, **spiffe)
        with pytest.raises(ConfigurationError, match='must belong together'):
            remote.Item.get(1)


class TestTheServersOwnCertificate:
    @pytest.fixture(autouse=True)
    def at_once(self, monkeypatch):
        monkeypatch.setattr(door, 'RotationWatcher',
                            functools.partial(door.RotationWatcher, interval=0))

    def presented(self, server):
        pem = ssl.get_server_certificate(('127.0.0.1', server.port))
        return x509.load_pem_x509_certificate(pem.encode()).subject.rfc4514_string()

    def test_a_replaced_one_is_presented_to_the_next_connection(self, pki, start, shop):
        server = start(pki.write('shop.pem', 'first', dns_names=['shop.internal']))
        remote = shop(server.port, pki.ca)
        remote.Item.get(1)
        assert self.presented(server) == 'CN=first'
        pki.write('shop.pem', 'second', dns_names=['shop.internal'])
        assert self.presented(server) == 'CN=second'
        # Who was connected stays so.
        remote.Item.get(1)
        assert len({peer for _, peer in server.seen.calls}) == 1

    def test_half_replaced_the_old_one_is_presented(self, pki, caplog):
        key, certificate = pki.authority.issue('first')
        crt = write_pem(pki.directory / 'shop.crt', certificate=certificate)
        its_key = write_pem(pki.directory / 'shop.key', key=key)
        server = grpc.server(futures.ThreadPoolExecutor(1))
        server.port = server.add_secure_port('127.0.0.1:0', server_credentials(crt, its_key))
        server.start()
        try:
            key, certificate = pki.authority.issue('second')
            write_pem(pki.directory / 'shop.crt', certificate=certificate)
            assert self.presented(server) == self.presented(server) == 'CN=first'
            assert 'it cannot be used yet' in caplog.text
            write_pem(pki.directory / 'shop.key', key=key)
            assert self.presented(server) == 'CN=second'
        finally:
            server.stop(0)

    def test_one_that_cannot_be_read_yet_is_tried_again(self, pki, start, monkeypatch):
        server = start(pki.write('shop.pem', 'first'))
        pki.write('shop.pem', 'second')
        with monkeypatch.context() as patch:
            patch.setattr(door, 'read_material', _not_allowed)
            assert self.presented(server) == 'CN=first'
        assert self.presented(server) == 'CN=second'

    def test_a_replaced_authority_decides_who_may_call(self, pki, start, shop):
        callers = write_pem(pki.directory / 'callers.pem',
                            certificate=pki.stranger.certificate)
        server = start(pki.write('shop.pem', dns_names=['shop.internal']), client_ca=callers)
        mine = pki.write('mine.pem', 'orders')
        with pytest.raises(RemoteConnectionError):
            shop(server.port, pki.ca, certificate=mine).Item.get(1)
        write_pem(pki.directory / 'callers.pem', certificate=pki.authority.certificate)
        assert shop(server.port, pki.ca, certificate=mine).Item.get(1).id == 1

    def test_without_a_certificate_nobody_calls_a_port_that_wants_one(self, pki, start, shop):
        server = start(pki.write('shop.pem', dns_names=['shop.internal']), client_ca=pki.ca)
        with pytest.raises(RemoteConnectionError):
            shop(server.port, pki.ca).Item.get(1)

    def test_files_that_do_not_belong_together_stop_it_from_starting(self, pki):
        certificate = pki.write('shop.pem')
        key = write_pem(pki.directory / 'other.key', key=pki.authority.issue('other')[0])
        with pytest.raises(ConfigurationError, match='must belong together'):
            server_credentials(certificate, key)


def test_files_changing_under_the_reading_are_not_taken(pki, monkeypatch):
    from remote_framework import tls
    path = pki.write('mine.pem', 'first')
    load = ssl.SSLContext.load_cert_chain

    def replaced_meanwhile(self, *args, **kwargs):
        load(self, *args, **kwargs)
        pki.write('mine.pem', 'second')
    with monkeypatch.context() as patch:
        patch.setattr(ssl.SSLContext, 'load_cert_chain', replaced_meanwhile)
        with pytest.raises(OSError, match='while they were being read'):
            tls.read_material(path, None, pki.ca)
    assert tls.read_material(path, None, pki.ca)[0]


def test_reading_them_does_not_judge_the_key(pki, tmp_path):
    """A short one may be all an old authority signs, and grpcio takes it."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import rsa

    from remote_framework import tls
    key, now = rsa.generate_private_key(65537, 1024), datetime.datetime.now(datetime.timezone.utc)
    name = x509.Name([])
    certificate = x509.CertificateBuilder(
        name, name, key.public_key(), x509.random_serial_number(), now,
        now + datetime.timedelta(days=1)).sign(key, hashes.SHA256())
    path = write_pem(tmp_path / 'short.pem', certificate=certificate, key=key)
    assert tls.read_material(path, None, None)[0] == tls.read_material(path, None, None)[1]
