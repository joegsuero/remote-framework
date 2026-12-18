"""The orders service: FastAPI serving the orders contract, and calling the
catalog's Django service to price and reserve what is ordered.

Run with ``uvicorn orders_app.main:app``. Configured from ``remote.toml``
beside this package and then the environment, with no Django anywhere.
"""

from __future__ import annotations

import inspect
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import Depends, FastAPI
from shop_contracts import Catalog, Orders
from shop_tracing import start_tracing

from remote_framework import RemoteModel, attempt_key, configure, request_key
from remote_framework.asgi import (
    RemoteContextMiddleware,
    RemoteDeadlineMiddleware,
    RemoteSignatureMiddleware,
)
from remote_framework.config import FileSource
from remote_framework.fastapi import (
    close_clients,
    contract_router,
    install_error_handlers,
    remote_client,
    signed,
)
from remote_framework.handler import InvalidInput
from remote_framework.sqlalchemy_store import SQLAlchemyStore

configure(FileSource(Path(__file__).resolve().parent.parent / 'remote.toml'), from_env=True)
start_tracing('orders')

# --- where orders are kept ------------------------------------------------------

metadata = sa.MetaData()
orders = sa.Table(
    'orders', metadata,
    sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
    sa.Column('product', sa.Integer, nullable=False, index=True),
    sa.Column('quantity', sa.Integer, nullable=False),
    sa.Column('total', sa.Numeric(12, 2), nullable=False),
    sa.Column('status', sa.String(16), nullable=False),
)
engine = sa.create_engine(os.environ.get('ORDERS_DATABASE_URL', 'sqlite:///orders.sqlite3'))
metadata.create_all(engine)


# --- the catalog, seen from here ------------------------------------------------

class Product(RemoteModel, contract=Catalog.Product):
    """A product of the Django service, as a record that saves itself: no Django
    here, only the contract. ``reserve`` and ``release`` are its methods."""


# --- what placing and cancelling an order does ----------------------------------

def place_order(values: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Price the order with the catalog and take the stock, before it is written.

    A generator hook: if writing the order fails, the code after ``yield``
    gives the stock back. The reservation's key is ``attempt_key``, new for
    each run of the write, so a repeat of a failed order reserves again
    instead of being answered with the first, released reservation.
    """
    product = Product.objects.get(pk=values['product'])
    if product.status != 'active':
        raise InvalidInput({'product': [f'{product.name} is retired and no longer sold']})
    product.reserve(quantity=values['quantity'], idempotency_key=attempt_key('reserve'))
    try:
        yield dict(values, total=product.price * values['quantity'])
    except Exception:
        product.release(quantity=values['quantity'], idempotency_key=attempt_key('release'))
        raise


def cancel(record: dict[str, Any]) -> dict[str, Any]:
    if record['status'] == 'cancelled':
        raise InvalidInput({'status': ['already cancelled']})
    # Kept whatever happens next, so its key is the request's: the client
    # repeating the cancel finds the stock already given back.
    product = Product.objects.get(pk=record['product'])
    product.release(quantity=record['quantity'], idempotency_key=request_key('release'))
    return {'status': 'cancelled'}


# --- the app ----------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    yield
    await close_clients()


# FastAPI 0.168 and later trace each request themselves once a tracer is set.
# remote-framework already opens this service's server span, so the trace would
# show every request twice; keep the one that knows the caller.
_own_spans_off: dict[str, Any] = (
    {'telemetry': {'tracing': False}}
    if 'telemetry' in inspect.signature(FastAPI).parameters else {})
app = FastAPI(title='orders', lifespan=lifespan, **_own_spans_off)
app.include_router(
    contract_router(Orders, {'Order': SQLAlchemyStore(Orders.Order, orders, engine)},
                    dependencies=[Depends(signed())],
                    hooks={'Order': {'create': place_order}},
                    actions={'Order': {'cancel': cancel}}),
    prefix='/api',
)


#: The catalog's asynchronous client, closed by ``close_clients()`` above.
CatalogClient = Annotated[Any, Depends(remote_client(Catalog))]


@app.get('/reports/placed', dependencies=[Depends(signed())])
async def placed_by_product(catalog: CatalogClient) -> list[dict[str, Any]]:
    """A route of this app's own, not the contract's: units still placed per
    product, with the product's name read from the catalog (async client)."""
    with engine.connect() as connection:
        rows = connection.execute(
            sa.select(orders.c.product, sa.func.sum(orders.c.quantity))
            .where(orders.c.status == 'placed').group_by(orders.c.product)).all()
    units = {product: int(total) for product, total in rows}
    if not units:
        return []
    names = {p.id: p.name
             async for p in catalog.Product.objects.filter(id__in=sorted(units))}
    return [{'product': pk, 'name': names.get(pk), 'placed': units[pk]}
            for pk in sorted(units)]


# The catalog's errors escaping a route of ours answer with the right status:
# its 404 a 404, down or out of time a 503 or 504.
install_error_handlers(app)

# The last one added is the outermost: the signature is checked first, then
# the caller's correlation id and trace are adopted, then its deadline.
app.add_middleware(RemoteDeadlineMiddleware)
app.add_middleware(RemoteContextMiddleware)
app.add_middleware(RemoteSignatureMiddleware)
