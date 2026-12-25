"""Who uses what is deprecated, noted alike at every door and shared in Redis."""
import dataclasses
import os
import threading
import time
import uuid
from urllib.parse import urlsplit

import pytest

from remote_framework import Field, Resource, client, service
from remote_framework.backends.http import HttpBackend
from remote_framework.conformance import Catalog, rows
from remote_framework.handler import MemoryStore
from remote_framework.redis import RedisUsageStore
from remote_framework.resilience import NullCircuitBreaker
from remote_framework.serving import signed
from remote_framework.signing import RequestSigner
from remote_framework.usage import _READ, READS_HEADER, MemoryUsageStore, report
from tests.conformance.test_servers import DOORS
from tests.integration.test_related import Quiet, make_server

KEYS = {'reports': 'r' * 40, 'gateway': 'g' * 40}
TABLE = MemoryUsageStore()


def shared_table():
    return TABLE


@pytest.fixture(autouse=True)
def one_table(settings):
    TABLE._rows.clear()
    _READ.clear()
    settings.REMOTE_MODEL_USAGE_STORE = f'{__name__}.shared_table'
    yield
    _READ.clear()


@service(name='orders', version='v1')
class Orders:
    class Order(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True)
        note: str = Field(default='', filterable=True, deprecated='use memo')
        memo: str = Field(default='')


@pytest.mark.parametrize('door', DOORS, ids=lambda door: door.__name__)
def test_every_door_notes_it(door, db, settings, monkeypatch):
    # The conformance catalogue, with one of its fields on the way out.
    settings.USE_TZ = True
    spec = Catalog.__remote_contract__
    product = spec.resource('Product')
    old = dataclasses.replace(product, fields=[
        dataclasses.replace(field, deprecated='use label') if field.name == 'name' else field
        for field in product.fields])
    monkeypatch.setattr(Catalog.Product, '__remote_contract__', old)
    monkeypatch.setattr(Catalog, '__remote_contract__', dataclasses.replace(
        spec, resources=[old if r.name == 'Product' else r for r in spec.resources]))
    row = door()
    row.settings = settings
    call = row._calls(rows())[0]
    path = urlsplit(f'{row.base_url}/v1/products/').path

    status, _, _ = call('GET', path, 'name__icontains=nut', {READS_HEADER: 'Product.name'}, b'')
    assert status == 200
    call('GET', path + '1/', '', {}, b'')

    assert {(item, how) for item, how, _ in TABLE.read('catalog.v1')} == {
        ('Product.name', 'since'), ('Product.name', 'filtered'), ('Product.name', 'read'),
        ('Product', 'silent')}


def test_each_caller_from_its_own_process_to_the_report():
    from remote_framework.wsgi import wsgi_app
    app = wsgi_app(Orders, {'Order': MemoryStore(Orders.Order)}, authenticate=signed(KEYS))
    server = make_server('127.0.0.1', 0, app, handler_class=Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def orders(who):
        return client(Orders, backend=HttpBackend(
            base_url=f'http://127.0.0.1:{server.server_port}', auth_method='none',
            signer=RequestSigner(KEYS[who], key_id=who),
            circuit_breaker=NullCircuitBreaker())).Order
    try:
        orders('gateway').create(memo='x')
        assert orders('reports').get(1).note == ''
        orders('reports').get(1)
    finally:
        server.shutdown()
        server.server_close()
    [use] = report(Orders)

    assert [(how, who) for how, who, _ in use.uses] == [('read', 'reports')]


def test_over_grpc():
    pytest.importorskip('grpc')
    from remote_framework.backends.grpc_backend import GrpcBackend
    from remote_framework.binding.protobuf import make_lock
    from remote_framework.grpc_server import grpc_server
    lock = make_lock(Orders)
    server = grpc_server(Orders, {'Order': MemoryStore(Orders.Order)}, '127.0.0.1:0',
                         lock=lock, authenticate=signed(KEYS))
    backend = GrpcBackend(Orders, base_url=f'grpc://127.0.0.1:{server.port}', lock=lock,
                          auth_method='none', circuit_breaker=NullCircuitBreaker(),
                          signer=RequestSigner(KEYS['reports'], key_id='reports'))
    try:
        orders = client(Orders, backend=backend).Order
        assert orders.create(note='x').note == 'x'
        orders.get(1)
    finally:
        backend.close()
        server.stop(0)
    [use] = report(Orders)

    assert {(how, who) for how, who, _ in use.uses} == {('written', 'reports'),
                                                        ('read', 'reports')}


class TestInRedis:
    @pytest.fixture(params=['fake', 'real'])
    def redis(self, request):
        if request.param == 'fake':
            return pytest.importorskip('fakeredis').FakeRedis()
        url = os.environ.get('REMOTE_TEST_REDIS_URL')
        if not url:
            pytest.skip('REMOTE_TEST_REDIS_URL names no Redis')
        return pytest.importorskip('redis').Redis.from_url(url)

    def test_two_workers_write_one_table(self, redis):
        prefix = f'test-{uuid.uuid4().hex}:'
        now = time.time()
        first, second = (RedisUsageStore(client=redis, prefix=prefix) for _ in range(2))
        since = ('Order.note', 'since', '')
        first.record('orders.v1', {('Order.note', 'read', 'web'): now - 50}, {since: now - 100})
        # A caller's name is its own business: nothing in it can pass for another row.
        second.record('orders.v1', {('Order.note', 'read', 'web'): now,
                                    ('Order.note', 'read', 'a|b","since'): now}, {since: now})
        found = first.read('orders.v1')

        assert found == {since: now - 100, ('Order.note', 'read', 'web'): now,
                         ('Order.note', 'read', 'a|b","since'): now}
        assert 0 < redis.ttl(f'{prefix}orders.v1') <= RedisUsageStore.KEPT
        assert second.read('orders.v2') == {}
        redis.delete(f'{prefix}orders.v1')
