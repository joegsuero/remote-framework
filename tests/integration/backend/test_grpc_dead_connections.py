"""A connection the network drops without a word is let go of.

No FIN and no RST: a balancer that forgot the connection, a NAT, a node that went
away. A proxy on loopback does it here, by reading what it is sent and passing
none of it on. The clock is the test's; the sockets, the servers and the
timeouts are real.
"""
import asyncio
import gc
import socket
import sys
import threading
import time
from concurrent import futures

import pytest

pytest.importorskip('grpc')

import grpc  # noqa: E402

from remote_framework import Field, Resource, action, client, service  # noqa: E402
from remote_framework.backends import grpc_backend  # noqa: E402
from remote_framework.backends.grpc_backend import GrpcBackend  # noqa: E402
from remote_framework.binding.protobuf import make_lock  # noqa: E402
from remote_framework.exceptions import RemoteTimeout  # noqa: E402
from remote_framework.grpc_server import grpc_server  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402


@service(name='shop', version='v1')
class Shop:
    class Item(Resource, operations=['get']):
        id: int = Field(pk=True)
        name: str

        @action()
        def wait(self) -> 'Item': ...  # noqa: F821


LOCK = make_lock(Shop)
A, B = '127.0.0.2', '127.0.0.3'


class Proxy:
    """In front of a server, until the connections that go through it are dropped."""

    def __init__(self, server_port, address='127.0.0.1', port=0):
        self.server_port = server_port
        self.accepted = self.closed = self.dropped = 0
        self.listener = socket.create_server((address, port))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def drop(self):
        """Every connection so far goes nowhere from now on."""
        self.dropped = self.accepted

    def _accept(self):
        while True:
            try:
                near, _ = self.listener.accept()
            except OSError:
                return
            self.accepted += 1
            far = socket.create_connection(('127.0.0.1', self.server_port))
            for source, sink in ((near, far), (far, near)):
                threading.Thread(target=self._pass_on, daemon=True,
                                 args=(source, sink, self.accepted, source is near)).start()

    def _pass_on(self, source, sink, number, from_client):
        try:
            while data := source.recv(65536):
                if number > self.dropped:
                    sink.sendall(data)
        except OSError:
            pass
        if from_client:
            self.closed += 1


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1000.0
    monkeypatch.setattr(grpc_backend, '_now', lambda: Clock.now)
    return Clock


@pytest.fixture
def waiting():
    """Set to let the calls to ``wait`` be answered."""
    event = threading.Event()
    yield event
    event.set()


@pytest.fixture
def server(waiting):
    def wait(record):
        waiting.wait(10)

    server = grpc_server(Shop, {'Item': MemoryStore(Shop.Item, [{'id': 1, 'name': ''}])},
                         '127.0.0.1:0', anonymous=True, lock=LOCK,
                         actions={'Item': {'wait': wait}})
    yield server
    server.stop(0)


@pytest.fixture
def proxy(server):
    proxy = Proxy(server.port)
    yield proxy
    proxy.listener.close()


class Resolver:
    def __init__(self, *addresses):
        self.addresses = addresses

    def approve(self, url):
        return self.addresses

    def validate(self, url):
        pass

    precheck = validate


def shop(port, *addresses, timeout=0.3):
    backend = GrpcBackend(Shop, base_url=f'grpc://shop.internal:{port}', lock=LOCK,
                          auth_method='none', max_retries=0, timeout=timeout,
                          circuit_breaker=NullCircuitBreaker())
    backend._url_validator = Resolver(*(addresses or ['127.0.0.1']))
    return client(Shop, backend=backend)


def until(condition):
    limit = time.monotonic() + 5
    while not condition() and time.monotonic() < limit:
        time.sleep(0.01)
    return condition()


def blocking(remote):
    return lambda: remote.Item.get(1)


def awaited(remote):
    loop = asyncio.new_event_loop()
    return lambda: loop.run_until_complete(remote.Item.aget(1))


def awaited_by_someone_in_a_hurry(remote):
    loop = asyncio.new_event_loop()

    def call():
        try:
            return loop.run_until_complete(asyncio.wait_for(remote.Item.aget(1), 0.3))
        except asyncio.TimeoutError:
            raise RemoteTimeout('gave up') from None
    return call


@pytest.mark.parametrize('calling, timeout', [
    (blocking, 0.3), (awaited, 0.3),
    # Cancelled from outside, so that gRPC never says the time is up.
    (awaited_by_someone_in_a_hurry, 30)])
def test_it_is_replaced_once_it_has_been_silent_for_a_while(
        proxy, clock, caplog, calling, timeout):
    get = calling(shop(proxy.port, timeout=timeout))
    get()
    proxy.drop()
    for second in (0, 5, 19):
        clock.now = 1000.0 + second
        with pytest.raises(RemoteTimeout):
            get()
        assert proxy.accepted == 1
    clock.now = 1000.0 + 20
    assert get().id == 1
    assert proxy.accepted == 2
    assert 'has answered no call for 20 s; opening another' in caplog.text
    # The one left is closed, not kept beside the new one, once nothing holds the
    # calls it failed: the log records caplog keeps do, and so may their cycles.
    caplog.clear()
    assert until(lambda: gc.collect() is not None and proxy.closed == 1)


def test_one_long_timeout_is_silence_enough(proxy, clock):
    # The default timeout is 30 seconds: the next call does not wait for it again.
    remote = shop(proxy.port)
    remote.Item.get(1)
    proxy.drop()
    with futures.ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(remote.Item.get, 1)
        time.sleep(0.1)
        clock.now += 30
        with pytest.raises(RemoteTimeout):
            waiting.result()
    assert remote.Item.get(1).id == 1


def test_the_replica_behind_it_gets_its_share_again(server, clock):
    first = Proxy(server.port, A)
    second = Proxy(server.port, B, first.port)
    try:
        remote = shop(first.port, A, B)
        remote.Item.get(1), remote.Item.get(1)
        assert (first.accepted, second.accepted) == (1, 1)
        second.drop()
        failed = []
        for tick in range(60):
            clock.now = 1000.0 + tick
            for _ in range(2):
                try:
                    remote.Item.get(1)
                except RemoteTimeout:
                    failed.append(tick)
        # Dialled last for 5, 10 and 20 seconds, and then over a new connection,
        # where it used to fail for as long as the old one lasted.
        assert failed == [0, 5, 15] and second.accepted == 2
        assert remote.backend.transport._aside == {}
    finally:
        first.listener.close(), second.listener.close()


def test_the_new_one_is_its_own_while_a_call_still_waits_on_the_old(proxy, clock):
    # gRPC shares one connection among the channels a process has to an address:
    # a second client, or a call that still waits, would bring the dead one back.
    other, remote = shop(proxy.port), shop(proxy.port)
    other.Item.get(1), remote.Item.get(1)
    assert proxy.accepted == 1
    proxy.drop()
    with pytest.raises(RemoteTimeout):
        remote.Item.get(1)
    clock.now += 20
    assert remote.Item.get(1).id == 1
    assert proxy.accepted == 2


@pytest.mark.parametrize('answered_first', [True, False])
def test_one_that_answers_the_others_is_kept_however_slow_a_call_is(
        server, proxy, clock, answered_first):
    remote = shop(proxy.port)
    remote.Item.get(1)
    channel, = remote.backend.transport._channels.values()
    started = clock.now
    clock.now += 1
    if answered_first:
        remote.Item.get(1)
        remote.backend.transport._unanswered_on(channel, started)
    else:
        remote.backend.transport._unanswered_on(channel, started)
        remote.Item.get(1)
    clock.now += 60
    remote.Item.get(1)
    assert proxy.accepted == 1


def test_a_service_that_took_the_call_and_is_slow_is_not_a_dead_connection(
        proxy, clock, waiting):
    # Its first metadata came back at once, and says that it is there.
    remote = shop(proxy.port)
    for _ in range(3):
        with pytest.raises(RemoteTimeout):
            remote.Item.wait(1)
        clock.now += 30
    assert proxy.accepted == 1


def test_a_call_still_running_on_the_one_replaced_ends_well(monkeypatch, clock):
    """Over a server that says nothing until it has the answer, as most do."""
    release = threading.Event()

    class Slow(grpc.GenericRpcHandler):
        def service(self, details):
            def answer(request, context):
                if request == b'slow':
                    release.wait(10)
                return request
            return grpc.unary_unary_rpc_method_handler(answer)

    server = grpc.server(futures.ThreadPoolExecutor(4), handlers=(Slow(),))
    proxy = Proxy(server.add_insecure_port('127.0.0.1:0'))
    server.start()
    transport = shop(proxy.port).backend.transport

    def call(body, timeout):
        class Effect:
            url, approved = f'http://shop.internal:{proxy.port}/x/Y', ['127.0.0.1']
            kwargs = {'data': body}
        Effect.timeout = timeout
        return transport.send(Effect)
    try:
        with futures.ThreadPoolExecutor(1) as pool:
            running = pool.submit(call, b'slow', 10)
            assert until(lambda: proxy.accepted == 1)
            with pytest.raises(grpc_backend.TransportTimeout):
                call(b'slow', 0.2)
            clock.now += 20
            assert call(b'quick', 5).content == b'quick'
            assert proxy.accepted == 2
            release.set()
            assert running.result().content == b'slow'
    finally:
        release.set()
        server.stop(0)
        proxy.listener.close()


class Refusal(grpc.RpcError):
    def __init__(self, code, initial=(), trailing=()):
        self._said = code, initial, trailing

    def code(self):
        return self._said[0]

    def initial_metadata(self):
        return self._said[1]

    def trailing_metadata(self):
        return self._said[2]


@pytest.mark.parametrize('error, heard, silent', [
    (Refusal(grpc.StatusCode.DEADLINE_EXCEEDED), False, True),
    (Refusal(grpc.StatusCode.DEADLINE_EXCEEDED, initial=(('a', 'b'),)), True, False),
    (Refusal(grpc.StatusCode.DEADLINE_EXCEEDED, trailing=(('a', 'b'),)), True, False),
    (Refusal(grpc.StatusCode.UNAVAILABLE), False, False),
    (Refusal(grpc.StatusCode.UNAVAILABLE, trailing=(('a', 'b'),)), True, False),
    (Refusal(grpc.StatusCode.NOT_FOUND), True, False)])
def test_what_an_error_says_of_the_connection(clock, error, heard, silent):
    transport = shop(1).backend.transport

    class Channel:
        pass
    channel = Channel()
    transport._failed_on(channel, 1000.0, error)
    assert (channel in transport._heard, channel in transport._silent) == (heard, silent)


def test_the_pings_are_ones_any_server_allows():
    transport = shop(1).backend.transport
    options = dict(transport._options(grpc_backend.urlsplit('http://shop:1/x'), False, 'shop:1'))
    # gRPC's own minimum between two pings with no data is five minutes, here and
    # in Go and Java. Pings with no call waiting are refused: gRPC sends none unless
    # asked to.
    assert options['grpc.keepalive_time_ms'] > 5 * 60 * 1000
    assert options['grpc.keepalive_timeout_ms'] == 20_000
    assert 'grpc.keepalive_permit_without_calls' not in options


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='a Linux socket option')
def test_the_kernel_gives_up_on_packets_nobody_acknowledges(proxy):
    """What ends a call with no timeout, and the ones underway, in seconds."""
    import os
    shop(proxy.port).Item.get(1)
    limits = []
    for name in os.listdir('/proc/self/fd'):
        try:
            copy = socket.socket(fileno=os.dup(int(name)))
        except OSError:
            continue
        with copy:
            try:
                if copy.getpeername()[1] == proxy.port:
                    limits.append(copy.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT))
            except (OSError, IndexError):
                continue
    assert limits == [20_000]
