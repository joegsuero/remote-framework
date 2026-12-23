"""The members of a contract's own ``Enum``, wherever a caller gives a value.

A write took ``Channel.WEB`` and sent ``web``; a filter sent the text
``Channel.WEB``, and the service answered that it knows no such value. So did
the key of a record, and a scope that answered a member hid every record.
"""
import enum

import pytest

pytest.importorskip('grpc')

from remote_framework import Field, Resource, action, client, service  # noqa: E402
from remote_framework.backends.grpc_backend import GrpcBackend  # noqa: E402
from remote_framework.binding.protobuf import make_lock  # noqa: E402
from remote_framework.exceptions import RemoteNotFound  # noqa: E402
from remote_framework.grpc_server import grpc_server  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402
from remote_framework.testing import fake  # noqa: E402


class Channel(enum.Enum):
    WEB = 'web'
    STORE = 'store'


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


@service(name='shop', version='v1')
class Shop:
    class Order(Resource, operations=['list', 'get']):
        id: int = Field(pk=True)
        channel: Channel = Field(filterable=['exact', 'in'])
        level: Level = Field(filterable=['exact'])

    class Setting(Resource, operations=['list', 'get', 'create', 'update', 'delete']):
        channel: Channel = Field(pk=True, read_only=False)
        quota: int

        @action()
        def raise_by(self, extra: int) -> 'Shop.Setting': ...


ORDERS = [{'id': 1, 'channel': 'web', 'level': 1}, {'id': 2, 'channel': 'store', 'level': 2}]
SETTINGS = [{'channel': 'web', 'quota': 10}]


def raise_by(record, extra):
    return {'quota': record['quota'] + extra}


@pytest.fixture(params=['http', 'grpc'])
def shop(request):
    if request.param == 'http':
        with fake(Shop, seed={'Order': ORDERS, 'Setting': SETTINGS},
                  actions={'Setting': {'raise_by': raise_by}}) as served:
            yield served.client()
        return
    lock = make_lock(Shop)
    server = grpc_server(
        Shop, {'Order': MemoryStore(Shop.Order, ORDERS),
               'Setting': MemoryStore(Shop.Setting, SETTINGS)},
        '127.0.0.1:0', anonymous=True, actions={'Setting': {'raise_by': raise_by}}, lock=lock)
    backend = GrpcBackend(Shop, base_url=f'grpc://127.0.0.1:{server.port}', lock=lock,
                          auth_method='none', max_retries=0,
                          circuit_breaker=NullCircuitBreaker())
    yield client(Shop, backend=backend)
    backend.close()
    server.stop(0)


def ids(records):
    return sorted(record.id for record in records)


def test_a_filter_takes_a_member(shop):
    orders = shop.Order.objects

    assert ids(orders.filter(channel=Channel.WEB)) == [1]
    assert ids(orders.exclude(channel=Channel.WEB)) == [2]
    assert ids(orders.filter(channel__in=[Channel.WEB, 'store'])) == [1, 2]
    assert ids(orders.filter(level=Level.HIGH)) == [2]


def test_so_does_the_key_of_a_record(shop):
    settings = shop.Setting

    assert settings.get(Channel.WEB).quota == 10
    assert settings.update(Channel.WEB, quota=20).quota == 20
    assert settings.raise_by(Channel.WEB, extra=5).quota == 25
    settings.delete(Channel.WEB)
    with pytest.raises(RemoteNotFound):
        settings.get('web')


def test_and_a_scope():
    with fake(Shop, seed={'Order': ORDERS}, actions={'Setting': {'raise_by': raise_by}},
              scopes={'Order': {'channel': lambda: Channel.WEB}}) as served:
        assert ids(served.client().Order.objects.all()) == [1]
