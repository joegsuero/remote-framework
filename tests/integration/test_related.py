"""``with_related()`` between two real servers, one over gRPC and one over HTTP."""
import asyncio
import threading
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest

pytest.importorskip('grpc')

from remote_framework import Field, Message, Resource, client, service  # noqa: E402
from remote_framework.backends.async_http import AsyncHttpBackend  # noqa: E402
from remote_framework.backends.grpc_backend import GrpcBackend  # noqa: E402
from remote_framework.backends.http import HttpBackend  # noqa: E402
from remote_framework.binding.protobuf import make_lock  # noqa: E402
from remote_framework.grpc_server import grpc_server  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.wsgi import wsgi_app  # noqa: E402


@service(name='catalog', version='v1')
class Catalog:
    class Product(Resource, operations=['list', 'get']):
        sku: str = Field(pk=True, read_only=False, filterable=['in'])
        name: str


class Line(Message):
    product: str = Field(ref='catalog.Product')


@service(name='shop', version='v1')
class Shop:
    class Order(Resource, operations=['list', 'get']):
        id: int = Field(pk=True)
        product: str | None = Field(ref='catalog.Product')
        lines: list[Line]


PRODUCTS = [{'sku': 'a b', 'name': 'Drill'}, {'sku': 'ñ,1', 'name': 'Saw'}]
ORDERS = [{'id': 1, 'product': 'a b', 'lines': []},
          {'id': 2, 'product': 'ñ,1', 'lines': [{'product': 'a b'}, {'product': 'gone'}]},
          {'id': 3, 'product': None, 'lines': []}]


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def over_grpc(contract, name, records):
    lock = make_lock(contract)
    server = grpc_server(contract, {name: MemoryStore(getattr(contract, name), records)},
                         '127.0.0.1:0', anonymous=True, lock=lock)
    backend = GrpcBackend(contract, base_url=f'grpc://127.0.0.1:{server.port}', lock=lock,
                          auth_method='none')
    return (client(contract, backend=backend),) * 2, lambda: (backend.close(), server.stop(0))


def over_http(contract, name, records):
    app = wsgi_app(contract, {name: MemoryStore(getattr(contract, name), records)},
                   anonymous=True)
    server = make_server('127.0.0.1', 0, app, handler_class=Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_port}'
    options = {'base_url': url, 'auth_method': 'none'}
    return ((client(contract, backend=HttpBackend(**options)),
             client(contract, backend=AsyncHttpBackend(**options))),
            lambda: (server.shutdown(), server.server_close()))


@pytest.mark.parametrize('shop_over, catalog_over', [(over_http, over_grpc),
                                                     (over_grpc, over_http)])
def test_the_records_of_one_come_with_those_of_the_other(shop_over, catalog_over):
    (shop, ashop), stop_shop = shop_over(Shop, 'Order', ORDERS)
    (catalog, acatalog), stop_catalog = catalog_over(Catalog, 'Product', PRODUCTS)

    def read(orders):
        return [(o.related['product'] and o.related['product'].name,
                 {key: p.name for key, p in o.related['lines__product'].items()})
                for o in orders]

    async def awaited():
        return read([o async for o in ashop.Order.objects.with_related(
            product=acatalog.Product, lines__product=acatalog.Product)])

    try:
        expected = [('Drill', {}), ('Saw', {'a b': 'Drill'}), (None, {})]
        assert read(shop.Order.objects.with_related(
            product=catalog.Product, lines__product=catalog.Product)) == expected
        assert asyncio.run(awaited()) == expected
    finally:
        stop_shop()
        stop_catalog()
