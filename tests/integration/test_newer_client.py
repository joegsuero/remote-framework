"""A client deployed before its service: what it sends that the service lacks.

Adding an optional field, a filter or a parameter is a compatible change, so
the two can be apart by one deploy. Whatever only the newer side knows has to
be refused, by either transport: ignored, a value is lost and a filter answers
every record, both without an error.
"""
from typing import Annotated

import pytest

pytest.importorskip('grpc')

from remote_framework import Field, Message, Resource, action, client, service  # noqa: E402
from remote_framework.backends.grpc_backend import GrpcBackend  # noqa: E402
from remote_framework.binding.protobuf import make_lock  # noqa: E402
from remote_framework.exceptions import RemoteValidationError  # noqa: E402
from remote_framework.grpc_server import grpc_server  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402
from remote_framework.testing import fake  # noqa: E402


class Line(Message):
    sku: str


class LineWithNote(Message):
    sku: str
    note: str | None = Field(default=None)


@service(name='shop', version='v1')
class Shop:
    class Order(Resource, operations=['list', 'get', 'create', 'update']):
        id: int = Field(pk=True)
        code: str = Field(filterable=['exact'])
        lines: list[Line] = Field(default=[])

        @action()
        def close(self, reason: str) -> None: ...


@service(name='shop', version='v1')
class NewerShop:
    class Order(Resource, operations=['list', 'get', 'create', 'update']):
        id: int = Field(pk=True)
        code: str = Field(filterable=['exact'])
        lines: list[LineWithNote] = Field(default=[])
        gift: str | None = Field(filterable=['exact'])

        @action()
        def close(self, reason: str, notify: Annotated[bool, Field(default=False)]) -> None: ...


CLOSED = []
ACTIONS = {'Order': {'close': lambda record, reason: CLOSED.append(reason)}}
ROWS = [{'id': 1, 'code': 'A', 'lines': []}, {'id': 2, 'code': 'B', 'lines': []}]


@pytest.fixture(params=['http', 'grpc'])
def shop(request):
    """The client of the newer contract, calling the service of the older one."""
    CLOSED.clear()
    if request.param == 'http':
        with fake(Shop, seed={'Order': ROWS}, actions=ACTIONS) as served:
            yield client(NewerShop, backend=served.client().backend)
        return
    lock = make_lock(Shop)
    server = grpc_server(Shop, {'Order': MemoryStore(Shop.Order, ROWS)}, '127.0.0.1:0',
                         anonymous=True, actions=ACTIONS, lock=lock)
    backend = GrpcBackend(NewerShop, base_url=f'grpc://127.0.0.1:{server.port}',
                          lock=make_lock(NewerShop, lock), auth_method='none', max_retries=0,
                          circuit_breaker=NullCircuitBreaker())
    yield client(NewerShop, backend=backend)
    backend.close()
    server.stop(0)


NEWER = {
    'a field of a create': lambda c: c.Order.create(code='C', gift='red'),
    'a field of an update': lambda c: c.Order.update(1, gift='red'),
    'a null, which would clear it': lambda c: c.Order.update(1, gift=None),
    'a field inside a message': lambda c: c.Order.update(
        1, lines=[LineWithNote(sku='x', note='fragile')]),
    'a parameter of an action': lambda c: c.Order.close(1, reason='x', notify=True),
    'a filter': lambda c: list(c.Order.objects.filter(gift='red')),
}


@pytest.mark.parametrize('call', NEWER.values(), ids=NEWER)
def test_what_only_the_client_knows_is_refused(shop, call):
    with pytest.raises(RemoteValidationError) as caught:
        call(shop)

    assert caught.value.status_code == 400
    assert [o.code for o in shop.Order.objects.order_by()] == ['A', 'B']
    assert CLOSED == []


def test_what_both_know_works_meanwhile(shop):
    assert shop.Order.create(code='C').code == 'C'
    assert shop.Order.update(1, code='Z').code == 'Z'
    assert [o.id for o in shop.Order.objects.filter(code='B')] == [2]
    # An answer without the new field gives it as null.
    assert shop.Order.get(1).gift is None
    # A parameter not given is not sent.
    shop.Order.close(1, reason='done')
    assert CLOSED == ['done']


def test_grpc_names_the_field_or_the_message_it_is_in(shop):
    if not isinstance(shop.backend, GrpcBackend):
        pytest.skip('over HTTP the body has the names')
    with pytest.raises(RemoteValidationError) as caught:
        shop.Order.update(1, gift='red')
    assert caught.value.error_dict == {'gift': ['not a field of Order in this service']}
    with pytest.raises(RemoteValidationError, match='deploy the service first') as caught:
        list(shop.Order.objects.filter(gift='red'))
    assert 'ListOrderRequest field' in caught.value.error_dict['non_field_errors'][0]


def test_a_typo_inside_a_message_never_leaves(shop):
    with pytest.raises(RemoteValidationError, match='sko: not a field of LineWithNote') as caught:
        shop.Order.update(1, lines=[{'sku': 'x'}, {'sku': 'y', 'sko': 1}])

    assert caught.value.status_code is None
