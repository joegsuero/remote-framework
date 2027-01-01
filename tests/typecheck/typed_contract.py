"""A contract as a service writes one, which mypy has to read without an error.

Not a test module: ``tests/test_typing.py`` runs mypy on it. Every
kind of declaration the guide shows is here, so a change that makes mypy
read one of them wrong fails there.
"""
# An action is declared, not run, and its body is `...` (see the guide).
# mypy: disable-error-code="empty-body"

import datetime
import enum
from decimal import Decimal
from typing import Annotated, Literal, Optional

from remote_framework import DomainError, DomainEvent, Field, Message, Resource, action, service
from remote_framework.outbox import Event, Outbox


class Address(Message):
    street: str = Field(min_length=1)
    zip: Optional[str] = Field(default=None, pattern=r'^[0-9]{5}$')


class Line(Message):
    product: int = Field(ref='catalog.Product')
    quantity: int = Field(ge=1)


class Quote(Message):
    total: Decimal
    lines: list[Line]


class NotForSale(DomainError, status=409):
    """It is not for sale."""
    product: int
    until: Optional[datetime.date] = Field(default=None)


class Channel(enum.Enum):
    WEB = 'web'
    STORE = 'store'


@service(name='orders', version='v1')
class Orders:
    class Order(Resource, operations=['list', 'get', 'create'], page_size=50,
                max_page_size=200, callers=['gateway'], errors={'create': [NotForSale]}):
        id: int = Field(pk=True)
        channel: Channel = Field(filterable=True)
        lines: list[Line]
        shipping: Optional[Address] = Field(default=None)
        tags: list[str] = Field(default=[])
        total: Decimal = Field(read_only=True, orderable=True)
        status: Literal['confirmed', 'cancelled'] = Field(read_only=True, initial='confirmed')
        placed: datetime.datetime = Field(read_only=True, filterable=['gte', 'lt'])
        note: str | None

        @action(idempotent=True)
        def cancel(self, reason: Annotated[str, Field(max_length=200)] = '') -> 'Orders.Order': ...

        @action(errors=[NotForSale])
        def quote(self) -> Quote: ...

        @action(on='collection')
        def check(self, lines: Annotated[list[Line], Field(min_items=1)]) -> Quote: ...

    class OrderPlaced(DomainEvent, deprecated='read OrderAccepted'):
        order: int = Field(ref='Order')
        total: Decimal


# A record and a value, built as the generated client builds them.
order = Orders.Order(id=1, channel=Channel.WEB, lines=[Line(product=3, quantity=2)],
                     shipping=None, tags=[], total=Decimal('9.50'), status='confirmed',
                     placed=datetime.datetime(2026, 12, 18), note=None)
total: Decimal = order.total
quantity: int = Line(product=3, quantity=1).quantity
street: str = Address(street='Calle 1').street


def refuse(product: int) -> int:
    """A business error: raised with a message or without, caught with its values."""
    try:
        if product > 3:
            raise NotForSale(product=product)
        raise NotForSale('back in May', product=product, until=datetime.date(2027, 5, 1))
    except NotForSale as error:
        status: Optional[int] = error.status_code
        return error.product + len(error.message) + (status or 0)


def announce(outbox: Outbox) -> None:
    """An event of the contract, or a function of the record that gives one."""
    outbox.add(Orders.OrderPlaced(order=1, total=Decimal('9.50')))
    outbox.add(lambda record: Orders.OrderPlaced(order=record['id'], total=record['total']))
    outbox.add('order-placed', lambda record: {'order': record['id']})
    Event.now(Orders.OrderPlaced(order=1, total=Decimal('9.50')))


def receive(raw: bytes) -> Decimal:
    placed = Event.from_json(raw).read(Orders)
    if isinstance(placed, Orders.OrderPlaced):
        return placed.total
    return Decimal(0)
