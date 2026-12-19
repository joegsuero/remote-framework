"""A contract as a service writes one, which mypy has to read without an error.

Not a test module: ``tests/test_typing.py`` runs mypy on it (ADR-052). Every
kind of declaration the guide shows is here, so a change that makes mypy
read one of them wrong fails there.
"""
# An action is declared, not run, and its body is `...` (see the guide).
# mypy: disable-error-code="empty-body"

import datetime
import enum
from decimal import Decimal
from typing import Annotated, Literal, Optional

from remote_framework import Field, Message, Resource, action, service


class Address(Message):
    street: str = Field(min_length=1)
    postcode: Optional[str] = Field(default=None, pattern=r'^[0-9]{5}$')


class Line(Message):
    product: int = Field(ref='catalog.Product')
    quantity: int = Field(ge=1)


class Quote(Message):
    total: Decimal
    lines: list[Line]


class Channel(enum.Enum):
    WEB = 'web'
    STORE = 'store'


@service(name='orders', version='v1')
class Orders:
    class Order(Resource, operations=['list', 'get', 'create'], page_size=50,
                max_page_size=200, callers=['gateway']):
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

        @action()
        def quote(self) -> Quote: ...

        @action(on='collection')
        def check(self, lines: Annotated[list[Line], Field(min_items=1)]) -> Quote: ...


# A record and a value, built as the generated client builds them.
order = Orders.Order(id=1, channel=Channel.WEB, lines=[Line(product=3, quantity=2)],
                     shipping=None, tags=[], total=Decimal('9.50'), status='confirmed',
                     placed=datetime.datetime(2026, 12, 18), note=None)
total: Decimal = order.total
quantity: int = Line(product=3, quantity=1).quantity
street: str = Address(street='Calle 1').street
