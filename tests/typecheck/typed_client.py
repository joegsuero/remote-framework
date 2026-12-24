"""The typed client used as the guide says, which mypy has to accept whole."""

import datetime
from typing import Literal, Optional

from remote_framework import Field, Resource, service
from remote_framework.client import client
from remote_framework.testing import fake
from tests.typecheck.orders_client import OrdersClient
from tests.typecheck.typed_contract import Line, Orders, Quote


@service(name='catalog', version='v1')
class Goods:
    class Product(Resource, operations=['list']):
        id: int = Field(pk=True, filterable=['in'])
        name: str


orders = client(OrdersClient)

order = orders.Order.get(7)
channel: Literal['web', 'store'] = order.channel
lines: list[Line] = order.lines
declared: Orders.Order = order           # a record is still one of its declaration
order.note = 'ring twice'
order.save()
cancelled: str = order.cancel(reason='late').status
quote: Quote = orders.Order.quote(7)
placed = orders.Order.create(channel='web', lines=[Line(product=3, quantity=1)],
                             idempotency_key='cart-9')
orders.Order.check(lines=(Line(product=3, quantity=1),))

recent = orders.Order.objects.filter(channel__in=['web'],
                                     placed__gte=datetime.datetime(2026, 12, 1))
notes: list[Optional[str]] = [each.note for each in recent.order_by('-total')[:10]]
first = recent.first()
total = first.total if first is not None else None
how_many: int = recent.count()
products = client(Goods).Product
beside = recent.with_related(lines__product=products).order_by('-total').first()
named: list[str] = [] if beside is None else [
    beside.related['lines__product'][line.product].name for line in beside.lines]
copies: list[int] = [each.id for each in orders.Order.objects.bulk_create(
    [orders.Order.get(7), {'channel': 'web', 'lines': []}], idempotency_key='copy-7')]


async def awaited() -> list[int]:
    one = await orders.Order.aget(7)
    await one.acancel(reason='late')
    return [each.id async for each in orders.Order.objects.filter(channel='store')]


in_a_test: OrdersClient = fake(Orders).client(OrdersClient)
