# Django and FastAPI, calling each other

Two services in two frameworks, one shop:

- **catalog** is Django and DRF. It owns products and their stock, and serves
  them with `serve()` from a Django model.
- **orders** is FastAPI and SQLAlchemy. It owns orders, and serves them with
  `contract_router()` from a table.

Each calls the other through remote-framework, signed both ways:

- Placing an order, orders reads the product from the catalog to price it and
  reserves the stock there (`product.reserve(...)`, a contract action). If the
  order then fails to save, the hook gives the stock back.
- Retiring a product, the catalog asks orders whether any order for it is still
  placed (`Order.objects.filter(...)`, a Django `RemoteModel` over orders'
  contract) and refuses while one is.

The contracts are plain Python in `shared/shop_contracts`, imported by both
services and by `smoke.py`. Neither service imports the other's code.

## Run it

```bash
docker compose up --build --wait
python smoke.py
```

`smoke.py` acts as a third service, `shop`: it stocks a lamp in the catalog,
orders two through orders, sends the same order again with its idempotency key
(same order, no second reservation), is refused an order for more than is in
stock, is refused retiring the lamp while an order is placed, cancels, and then
retires it. It needs the framework installed on your machine
(`pip install "remote-framework[fastapi]"` or this checkout).

Then open Jaeger at <http://localhost:16686> and look at service `orders`: one
trace runs from `shop` through orders into the catalog and back, each call under
the span of the service that made it.

`docker compose down` stops everything. The databases live in the containers
and go with them.

## What each piece shows

| File | What it shows |
| --- | --- |
| `shared/shop_contracts/` | Two contracts. `callers=['orders']` on `reserve` and `release`: only orders may call them. |
| `catalog/catalog_site/settings.py` | Django settings read from `remote.toml` with `load_settings(...)`, environment winning. |
| `catalog/products/models.py` | A Django model served as a contract, and `Order`, a Django `RemoteModel` of orders' contract. |
| `catalog/products/actions.py` | Contract actions on a Django model. |
| `orders/orders_app/main.py` | No Django at all: `configure(FileSource(...))`, a core `RemoteModel` of the catalog's contract, a create hook that compensates, the ASGI middlewares, and an async client in a route of the app's own. |
| `*/remote.toml` | The `internal` profile, one signing key per caller, where the other service is. |
| `compose.yaml` | Both services from one image, keys from the environment, spans to Jaeger. |
| `tests/test_example.py` | Both services as plain processes, the walk-through, and the shape of the trace. |

## Keys

Each direction has its own key: `ORDERS_TO_CATALOG_KEY` is what orders signs
with and the catalog checks, and so on. `compose.yaml` fills them with example
values. Set them in your environment to use others; never ship the examples.

## Without Docker

```bash
pip install -e "../..[server,fastapi,sqlalchemy,otel,test]" uvicorn
pytest tests
```

The test starts both services on free local ports, under the `dev` profile
(the `internal` one refuses loopback), runs the walk-through and checks the
spans each service printed.

Django runs under uvicorn here, as ASGI. Under a WSGI server it is the same
settings and the same middlewares: `gunicorn catalog_site.wsgi`.
