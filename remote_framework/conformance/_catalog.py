"""The contract, the rows and the actions every certified implementation serves.

One small service that still touches every kind of field the contract has: a
decimal, a nullable integer, a boolean, a date-time, an enumeration, a list of
scalars and a message, writes in batches, three actions on a record, one of them with a business
error of its own, and one on the collection, bounds and a page smaller than the data, so that a read crosses pages.

It is fixed on purpose. A suite whose contract the implementation under test
chooses certifies only what that implementation chose to show.
"""
# An action is declared, not run: its body is `...`, which mypy calls a
# missing return. Everything else here is what mypy reads as written.
# mypy: disable-error-code="empty-body"
#
# No `from __future__ import annotations`, as in config.py and fastapi.py:
# the contract reads these annotations at import time.

import datetime
import typing as t
from decimal import Decimal
from typing import Any

from ..contract import (
    DomainError,
    Field,
    Message,
    Resource,
    ResourceSpec,
    action,
    contract_of,
    service,
)
from ..handler import InvalidInput

UTC = datetime.timezone.utc


class Address(Message):
    """A structure without identity, kept whole by the store."""
    street: str = Field(min_length=1)
    zip: str | None = Field(default=None, pattern=r'^[0-9]{5}$')


class Tally(Message):
    """What the action on the collection answers."""
    lines: int


class OutOfStock(DomainError, status=409):
    """There are not enough units left."""
    available: int = Field(ge=0)
    price: Decimal


@service(name='catalog', version='v1')
class Catalog:
    """The service every implementation under test serves."""

    class Product(Resource, operations=['list', 'get', 'create', 'update', 'delete'],
                   page_size=2, max_page_size=3, batch=4):
        id: int = Field(pk=True, filterable=['in'], orderable=True)
        sku: str = Field(max_length=20, filterable=['exact', 'in', 'startswith'],
                         orderable=True)
        name: str = Field(max_length=100, filterable=['icontains'], searchable=True)
        price: Decimal = Field(filterable=['lt', 'gte'], orderable=True)
        stock: int | None = Field(ge=0, filterable=['gt', 'isnull'], orderable=True)
        active: bool = Field(default=True, filterable=True)
        created: datetime.datetime = Field(filterable=['gte'])
        status: t.Literal['open', 'closed'] = Field(default='open', filterable=True)
        tags: list[str] = Field(default=[])
        address: Address | None = Field(default=None)

        @action(idempotent=True)
        def close(self, reason: str) -> 'Catalog.Product': ...

        @action(batch=4)
        def destination(self) -> Address: ...

        @action(errors=[OutOfStock], batch=4)
        def sell(self, units: t.Annotated[int, Field(ge=1)]) -> 'Catalog.Product': ...

        @action(on='collection')
        def tally(self, skus: t.Annotated[list[str], Field(min_items=1)]) -> Tally: ...


#: The resource's contract, which is what a :class:`~remote_framework.handler.Store`
#: is built for.
PRODUCT: ResourceSpec = contract_of(Catalog.Product)


def close(record: dict[str, Any], reason: str) -> dict[str, Any]:
    """Closes a product: returns the changes, and refuses one already closed."""
    if record['status'] == 'closed':
        raise InvalidInput({'status': ['is already closed']})
    return {'status': 'closed'}


def destination(record: dict[str, Any]) -> Any:
    """An answer that is a message, not the record."""
    return record['address'] or Address(street='Store pickup')


def sell(record: dict[str, Any], units: int) -> dict[str, Any]:
    """Takes units off the stock, or raises the error its contract declares."""
    if units > (record['stock'] or 0):
        raise OutOfStock(f"only {record['stock'] or 0} left", available=record['stock'] or 0,
                         price=record['price'])
    return {'stock': record['stock'] - units}


def tally(skus: list[str]) -> Tally:
    """An action on the collection: no record, only its parameters."""
    return Tally(lines=len(skus))


#: What a server takes as ``actions=``: one implementation for every server
#: and store, so that a difference in the answer is the server's.
ACTIONS: dict[str, dict[str, Any]] = {'Product': {'close': close, 'destination': destination,
                                                  'sell': sell, 'tally': tally}}


def at(day: int) -> datetime.datetime:
    return datetime.datetime(2024, 1, 1, 10, tzinfo=UTC) + datetime.timedelta(days=day)


def rows() -> list[dict[str, Any]]:
    """The five products every store starts with, as a store keeps them.

    A fresh list each call: a store may keep the dicts it is given.
    """
    return [
        {'id': 1, 'sku': 'A-1', 'name': 'Screw', 'price': Decimal('9.99'),
         'stock': 10, 'active': True, 'created': at(0), 'status': 'closed',
         'tags': ['steel', 'm8'], 'address': {'street': '1 Main St', 'zip': '28001'}},
        {'id': 2, 'sku': 'A-2', 'name': 'Nut', 'price': Decimal('0.50'),
         'stock': None, 'active': False, 'created': at(1), 'status': 'open',
         'tags': [], 'address': None},
        {'id': 3, 'sku': 'B-1', 'name': 'Large washer', 'price': Decimal('0.10'),
         'stock': 0, 'active': True, 'created': at(2), 'status': 'closed',
         'tags': ['zinc'], 'address': None},
        {'id': 4, 'sku': 'B-2', 'name': 'Cap nut', 'price': Decimal('0.75'),
         'stock': 3, 'active': True, 'created': at(3), 'status': 'open',
         'tags': [], 'address': None},
        {'id': 5, 'sku': 'C-1', 'name': 'Nail', 'price': Decimal('0.05'),
         'stock': 100, 'active': False, 'created': at(4), 'status': 'open',
         'tags': ['steel'], 'address': None},
    ]
