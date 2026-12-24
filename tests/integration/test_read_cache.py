"""``cache=`` over real transports: the same answers from what each keeps."""
import asyncio

import pytest

pytest.importorskip('grpc')

from remote_framework import Field, Message, Resource, request_context, service  # noqa: E402
from tests.integration.test_related import over_grpc, over_http  # noqa: E402


class Size(Message):
    wide: int


@service(name='catalog', version='v1')
class Catalog:
    class Product(Resource, operations=['list', 'get', 'update'], cache=60, page_size=2):
        id: int = Field(pk=True, filterable=['in'])
        name: str
        size: Size


ROWS = [{'id': n, 'name': f'p{n}', 'size': {'wide': n}} for n in (1, 2, 3)]


@pytest.mark.parametrize('over', [over_http, over_grpc])
def test_what_was_read_is_good_until_this_client_writes(over):
    (one, awaited), stop = over(Catalog, 'Product', ROWS)
    products = one.Product

    def everything(products):
        return [(p.id, p.name, p.size.wide) for p in products.objects.all()]

    async def awaiting():
        products = awaited.Product
        before = (await products.aget(1)).name, [p.name async for p in products.objects.all()]
        with request_context(user_id='8'):
            assert (await products.aget(1)).name == before[0]
        again = (await products.aget(1)).name, [p.name async for p in products.objects.all()]
        assert before == again
        await products.aupdate(1, name='awaited')
        assert (await products.aget(1)).name == 'awaited'
    try:
        kept = products._backend.read_cache
        first = everything(products)
        assert first == everything(products) == [(1, 'p1', 1), (2, 'p2', 2), (3, 'p3', 3)]
        assert len(kept._kept) == 2         # the two pages
        assert products.get(1).size.wide == products.get(1).size.wide == 1
        assert len(kept._kept) == 3
        with request_context(user_id='8'):
            products.get(1)
        assert len(kept._kept) == 4
        products.update(1, name='new')
        assert not kept._kept
        assert products.get(1).name == 'new' and everything(products)[0][1] == 'new'
        asyncio.run(awaiting())
    finally:
        stop()
