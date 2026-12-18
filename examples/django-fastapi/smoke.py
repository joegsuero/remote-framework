"""Walk through the example against the running services, as a third service would.

    python smoke.py                 # services at localhost:8001 (catalog) and :8002 (orders)

It signs as ``shop`` with the keys compose gives the services, stocks a
product in the Django catalog, orders it through FastAPI (which calls the
catalog to price and reserve it), shows the catalog refusing to retire a
product that still has orders (which calls orders), cancels, retires, and
prints what each step answered. Exits non-zero at the first step that does
not do what it should. CI runs it against ``docker compose up``.
"""

from __future__ import annotations

import os
import sys
import uuid
from decimal import Decimal
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent / 'shared'))

from shop_contracts import Catalog, Orders  # noqa: E402

from remote_framework import configure, request_context  # noqa: E402
from remote_framework.client import client  # noqa: E402
from remote_framework.exceptions import RemoteValidationError  # noqa: E402
from remote_framework.signing import RequestSigner  # noqa: E402

CATALOG_URL = os.environ.get('CATALOG_URL', 'http://127.0.0.1:8001/api')
ORDERS_URL = os.environ.get('ORDERS_URL', 'http://127.0.0.1:8002/api')
SHOP_TO_CATALOG_KEY = os.environ.get('SHOP_TO_CATALOG_KEY', 'example-shop-to-catalog-key-change-me')
SHOP_TO_ORDERS_KEY = os.environ.get('SHOP_TO_ORDERS_KEY', 'example-shop-to-orders-key-change-me')

configure(
    # Loopback, through the ports compose publishes: only the dev profile allows it.
    REMOTE_MODEL_SECURITY_PROFILE='dev',
    REMOTE_SERVICES={
        'catalog': {'url': CATALOG_URL, 'signing_key': SHOP_TO_CATALOG_KEY,
                    'signing_key_id': 'shop'},
        'orders': {'url': ORDERS_URL, 'signing_key': SHOP_TO_ORDERS_KEY,
                   'signing_key_id': 'shop'},
    },
)


def step(text: str) -> None:
    print(f'- {text}')


def main() -> int:
    catalog, orders = client(Catalog), client(Orders)
    run = uuid.uuid4().hex[:8]

    with request_context(correlation_id=f'smoke-{run}'):
        lamp = catalog.Product.create(sku=f'LAMP-{run}', name='Desk lamp',
                                      price=Decimal('24.50'), stock=3)
        step(f'catalog (Django) created {lamp.sku}: {lamp.stock} in stock, {lamp.status}')

        order = orders.Order.create(product=lamp.id, quantity=2,
                                    idempotency_key=f'smoke-order-{run}')
        assert order.total == Decimal('49.00'), order
        assert catalog.Product.get(lamp.id).stock == 1
        step(f'orders (FastAPI) placed order {order.id}: total {order.total}, '
             f'and the catalog now has 1 left')

        again = orders.Order.create(product=lamp.id, quantity=2,
                                    idempotency_key=f'smoke-order-{run}')
        assert again.id == order.id and catalog.Product.get(lamp.id).stock == 1
        step('the same order sent again with its key: the same order, no second reservation')

        # A route of orders' own, not the contract's, which reads the names
        # from the catalog with the async client. Called the plain way, signed.
        report = requests.get(
            ORDERS_URL.removesuffix('/api') + '/reports/placed', timeout=10,
            auth=RequestSigner(SHOP_TO_ORDERS_KEY, key_id='shop'))
        report.raise_for_status()
        line = next(row for row in report.json() if row['product'] == lamp.id)
        assert line == {'product': lamp.id, 'name': 'Desk lamp', 'placed': 2}, line
        step(f'orders\' own report, with the name from the catalog: {line}')

        try:
            orders.Order.create(product=lamp.id, quantity=5)
        except RemoteValidationError as error:
            step(f'ordering 5 more is refused by the catalog, through orders: '
                 f'{error.error_dict}')
        else:
            raise AssertionError('an order beyond the stock was accepted')

        try:
            catalog.Product.retire(lamp.id)
        except RemoteValidationError as error:
            step(f'retiring it is refused, because orders says one is placed: '
                 f'{error.error_dict}')
        else:
            raise AssertionError('a product with a placed order was retired')

        cancelled = orders.Order.cancel(order.id)
        assert cancelled.status == 'cancelled'
        assert catalog.Product.get(lamp.id).stock == 3
        step('cancelling the order gives the 2 units back to the catalog')

        retired = catalog.Product.retire(lamp.id)
        assert retired.status == 'retired'
        step('with nothing placed, the catalog retires it')

        try:
            orders.Order.create(product=lamp.id, quantity=1)
        except RemoteValidationError as error:
            step(f'a new order for it is refused: {error.error_dict}')
        else:
            raise AssertionError('an order for a retired product was accepted')

    print(f'All steps passed. Correlation id smoke-{run}: look it up in the logs, '
          f'or the trace in Jaeger at http://localhost:16686.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
