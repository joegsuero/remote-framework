"""A name with several addresses is a service with several replicas: the calls
go round the ones that work, over real servers on loopback."""
import asyncio
import collections

import pytest

pytest.importorskip('grpc')

import grpc  # noqa: E402

from remote_framework import Field, Resource, client, service  # noqa: E402
from remote_framework.backends import grpc_backend  # noqa: E402
from remote_framework.backends.grpc_backend import GrpcBackend  # noqa: E402
from remote_framework.binding.protobuf import make_lock  # noqa: E402
from remote_framework.exceptions import RemoteConnectionError  # noqa: E402
from remote_framework.grpc_server import grpc_server  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402


@service(name='shop', version='v1')
class Shop:
    class Item(Resource, operations=['get', 'create']):
        id: int = Field(pk=True)
        name: str = Field(default='')


LOCK = make_lock(Shop)
A, B, C = '127.0.0.2', '127.0.0.3', '127.0.0.4'


class Resolver:
    """The addresses the name has now, in the order a DNS server gives them."""

    def __init__(self, *addresses):
        self.addresses = addresses

    def approve(self, url):
        return tuple(self.addresses)

    def validate(self, url):
        pass

    precheck = validate


class Counting(MemoryStore):
    def get(self, pk):
        self.replicas.asked[self.address] += 1
        return super().get(pk)


class Replicas:
    def __init__(self):
        self.asked = collections.Counter()
        self.servers = {}
        self.port = 0

    def start(self, *addresses):
        for address in addresses:
            store = Counting(Shop.Item, [{'id': 1, 'name': ''}])
            store.replicas, store.address = self, address
            server = grpc_server(Shop, {'Item': store}, f'{address}:{self.port}',
                                 anonymous=True, lock=LOCK)
            self.port = server.port
            self.servers[address] = server

    def stop(self, address):
        self.servers.pop(address).stop(0).wait()

    def answered(self):
        asked, self.asked = dict(self.asked), collections.Counter()
        return asked


@pytest.fixture
def replicas():
    replicas = Replicas()
    yield replicas
    for address in list(replicas.servers):
        replicas.stop(address)


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1000.0
    monkeypatch.setattr(grpc_backend, '_now', lambda: Clock.now)
    return Clock


def shop(replicas, *addresses, **options):
    backend = GrpcBackend(Shop, base_url=f'grpc://shop.internal:{replicas.port}', lock=LOCK,
                          auth_method='none', max_retries=0,
                          circuit_breaker=NullCircuitBreaker(), **options)
    backend._url_validator = Resolver(*addresses)
    return client(Shop, backend=backend)


def test_every_replica_gets_its_share(replicas):
    replicas.start(A, B, C)
    remote = shop(replicas, A, B, C)
    for _ in range(9):
        remote.Item.get(1)
        # A DNS server that turns its answers round does not undo it.
        resolver = remote.backend._url_validator
        resolver.addresses = resolver.addresses[-1:] + resolver.addresses[:-1]
    assert replicas.answered() == {A: 3, B: 3, C: 3}


def test_the_asynchronous_client_too(replicas):
    replicas.start(A, B, C)
    remote = shop(replicas, A, B, C)

    async def scenario():
        await asyncio.gather(*(remote.Item.aget(1) for _ in range(9)))
    asyncio.run(scenario())
    assert replicas.answered() == {A: 3, B: 3, C: 3}


def test_the_share_of_one_that_is_down_goes_to_all_the_others(replicas, clock):
    replicas.start(A, B, C)
    remote = shop(replicas, A, B, C)
    replicas.stop(B)
    for _ in range(12):
        remote.Item.get(1)          # none fails: nothing was sent to it
    answered = replicas.answered()
    # Give or take the first call, which found it down and went to the next.
    assert sum(answered.values()) == 12 and min(answered[A], answered[C]) >= 5


def test_one_that_refuses_is_dialled_now_and_then_and_ever_less(replicas, clock, monkeypatch):
    replicas.start(A)
    remote = shop(replicas, A, B)
    dialled = []
    channel = remote.backend.transport.channel
    monkeypatch.setattr(remote.backend.transport, 'channel', lambda effect, address=None: (
        dialled.append(address), channel(effect, address))[1])

    tried = []
    for second in range(40):
        clock.now = 1000.0 + second
        dialled.clear()
        remote.Item.get(1)
        remote.Item.get(1)
        if B in dialled:
            tried.append(second)
    assert tried == [0, 5, 15, 35]


def test_one_that_comes_back_gets_its_share_again(replicas, clock):
    replicas.start(A)
    remote = shop(replicas, A, B)
    remote.Item.get(1), remote.Item.get(1)
    transport = remote.backend.transport
    (_, aside), = transport._aside.items()
    assert aside == (1005.0, 10.0)

    transport._answered(f'shop.internal:{replicas.port}', B)
    assert transport._aside == {}


@pytest.mark.parametrize('code, marked, aside', [
    (grpc.StatusCode.UNAVAILABLE, False, True), (grpc.StatusCode.DEADLINE_EXCEEDED, False, True),
    (grpc.StatusCode.UNAVAILABLE, True, False), (grpc.StatusCode.NOT_FOUND, False, False),
    (grpc.StatusCode.INTERNAL, False, False)])
def test_only_what_says_the_replica_does_not_work_sets_it_aside(replicas, code, marked, aside):
    class Error(grpc.RpcError):
        def code(self):
            return code

        def trailing_metadata(self):
            return (('x-remote-dependency', 'failed'),) if marked else None

    replicas.start(A)
    transport = shop(replicas, A, B).backend.transport
    transport._set_aside('shop.internal:1', A, Error())
    assert bool(transport._aside) is aside


def test_with_all_of_them_down_it_is_the_error_it_was(replicas):
    replicas.start(A, B)
    remote = shop(replicas, A, B)
    replicas.stop(A), replicas.stop(B)
    for _ in range(2):
        with pytest.raises(RemoteConnectionError):
            remote.Item.get(1)
    replicas.start(A)


def test_a_replica_added_later_gets_its_share_and_the_channel_of_one_gone_is_let_go(
        replicas, clock):
    replicas.start(A, B)
    remote = shop(replicas, A)
    remote.Item.get(1)
    replicas.answered()
    remote.backend._url_validator.addresses = (A, B)
    for _ in range(6):
        remote.Item.get(1)
    assert replicas.answered() == {A: 3, B: 3}

    replicas.start(C)
    remote.backend._url_validator.addresses = (B, C)
    clock.now += grpc_backend.CHANNEL_IDLE + 1
    for _ in range(4):
        remote.Item.get(1)
    transport = remote.backend.transport
    assert {key[0].split(':')[0] for key in transport._channels} == {B, C}
    assert transport._channels.keys() == transport._used.keys()


def test_processes_do_not_all_start_at_the_same_one(replicas):
    replicas.start(A, B, C)

    class Effect:
        url, approved = 'http://shop.internal:1/x', (A, B, C)
    first = {shop(replicas).backend.transport.addresses(Effect)[0] for _ in range(60)}
    assert first == {A, B, C}
