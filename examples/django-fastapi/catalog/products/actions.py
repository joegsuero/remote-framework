"""What the catalog's actions do. Each gets the record and its parameters,
already checked against the contract, and returns what to change."""

from __future__ import annotations

from typing import Any

from products.models import Order
from remote_framework.handler import InvalidInput


def reserve(record: dict[str, Any], quantity: int) -> dict[str, Any]:
    if record['status'] != 'active':
        raise InvalidInput({'status': ['this product is retired and no longer sold']})
    if record['stock'] < quantity:
        raise InvalidInput({'quantity': [f"only {record['stock']} left"]})
    # Written only if the record is still what this function saw: two orders
    # racing for the last unit cannot both get it.
    return {'stock': record['stock'] - quantity}


def release(record: dict[str, Any], quantity: int) -> dict[str, Any]:
    return {'stock': record['stock'] + quantity}


def retire(record: dict[str, Any]) -> dict[str, Any]:
    # Django calling FastAPI: a count over the orders service, filtered by
    # fields its contract declares filterable, inside what is left of the
    # caller's deadline.
    placed = Order.objects.filter(product=record['id'], status='placed').count()
    if placed:
        raise InvalidInput({'status': [
            f'{placed} placed order(s) still hold this product; cancel or ship them first']})
    return {'status': 'retired'}


ACTIONS = {'Product': {'reserve': reserve, 'release': release, 'retire': retire}}
