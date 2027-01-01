# Quickstart

Ten minutes, one file, no web framework: declare a contract, serve it over real HTTP
with signed requests, call it with the generated client, and test against a
fake. Every block on this page runs as written, in order (CI runs them).

```bash
pip install "remote-framework @ git+https://github.com/joegsuero/remote-framework"
```

(From GitHub until 0.5.0 is on PyPI; see [Installation](installation.md).)

## 1. Declare the contract

The contract is the only thing the two services share. Put it in a module
both can import (a small package, or a file copied by your build). If the service
has its tables already, a command
[writes a first one from them](contracts.md#from-the-models-you-have).

```python run
from decimal import Decimal
from typing import Literal, Optional

from remote_framework import Field, Resource, action, service


@service(name="catalog", version="v1")
class Catalog:
    class Product(Resource, operations=["list", "get", "create", "update"]):
        id: int = Field(pk=True)
        name: str = Field(max_length=100, filterable=["exact", "icontains"],
                          searchable=True)
        price: Decimal = Field(gt=Decimal("0"), filterable=["lt", "gte"],
                               orderable=True)
        stock: int = Field(ge=0, default=0, filterable=["gt"])
        status: Literal["active", "retired"] = Field(read_only=True,
                                                     initial="active",
                                                     filterable=True)
        notes: Optional[str] = Field(default=None)

        @action()
        def retire(self, reason: str) -> "Catalog.Product": ...
```

What this says, and every side enforces:

- `id` is the key, assigned by the server.
- `name`, `price` and `stock` can be filtered only with the lookups listed;
  only `price` can order a list; `name` is searched by `.search()`.
- `price` must be greater than zero and `stock` at least zero, on every
  write, every answer, and in the client before it sends.
- `status` is the server's to set, and starts at `"active"`.
- `retire` is a business action, served at
  `POST /v1/products/{id}/retire/`.

## 2. Serve it

The producing service gives each resource a store and each action an
implementation. Here the store is in memory and the server is the standard
library's WSGI server; in production it would be gunicorn and a database
([Serving](serving.md)).

```python run
import threading
from wsgiref.simple_server import WSGIRequestHandler, make_server

from remote_framework.handler import MemoryStore
from remote_framework.serving import signed
from remote_framework.wsgi import wsgi_app

SECRET = "a-long-random-secret-for-shop-to-catalog"   # from a secret store in production


def retire(record, reason):
    """An action gets the record and its parameters, and returns the changes."""
    return {"status": "retired", "notes": reason}


app = wsgi_app(
    Catalog,
    {"Product": MemoryStore(Catalog.Product)},
    authenticate=signed({"shop": SECRET}),     # only signed requests get in
    actions={"Product": {"retire": retire}},
)


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


server = make_server("127.0.0.1", 0, app, handler_class=Quiet)
threading.Thread(target=server.serve_forever, daemon=True).start()
port = server.server_port
```

A door refuses to start without being told how to authenticate callers:
`authenticate=signed(...)`, or `anonymous=True` in so many words.

## 3. Call it

The calling service configures where the service is and the key it signs
with, then gets a client generated from the same contract.

```python run
from remote_framework import configure
from remote_framework.client import client

configure(
    REMOTE_MODEL_SECURITY_PROFILE="dev",   # allows loopback; never in production
    REMOTE_SERVICES={"catalog": {
        "url": f"http://127.0.0.1:{port}",
        "signing_key": SECRET,
        "signing_key_id": "shop",
    }},
)

catalog = client(Catalog)

widget = catalog.Product.create(name="Widget", price=Decimal("9.99"), stock=3)
catalog.Product.create(name="Gadget", price=Decimal("24.50"))

assert widget.status == "active" and isinstance(widget.price, Decimal)
cheap = catalog.Product.objects.filter(price__lt=Decimal("10")).order_by("price")
assert [p.name for p in cheap] == ["Widget"]
assert [p.name for p in catalog.Product.objects.search("gad")] == ["Gadget"]

retired = catalog.Product.retire(widget.id, reason="replaced")
assert (retired.status, retired.notes) == ("retired", "replaced")
```

Records come back with their contract types: `price` is a `Decimal`, not a
string. A Django project uses `settings.py` instead of `configure()`.

## 4. See what the contract refuses

```python run
from remote_framework.exceptions import InvalidFilter, RemoteValidationError

try:
    catalog.Product.objects.filter(stock__lt=5).count()
except InvalidFilter as error:
    print(error)            # stock__lt: not a filter of Product, which allows ...

try:
    catalog.Product.create(name="Free", price=Decimal("0"))
except RemoteValidationError as error:
    assert error.error_dict == {"price": ["not greater than 0 (gt)"]}
    assert error.status_code is None      # judged by the client: nothing was sent
```

The server would have answered the same 400; the client spared the round
trip. A filter the contract does not declare is never silently ignored.

## 5. Test without HTTP mocks

`fake()` serves the contract from memory with the real server code, and hands
out a client wired to it. Nothing to record, nothing to re-record when the
contract changes.

```python run
from remote_framework.testing import fake


def cheapest_in_stock(catalog):
    return next(iter(catalog.Product.objects.filter(stock__gt=0).order_by("price")), None)


# A seed is what the store already holds: every field the contract says is
# never null, read-only ones included. A missing one is named when the fake
# is built.
seed = {"Product": [
    {"id": 1, "name": "Widget", "price": Decimal("9.99"), "stock": 0, "status": "active"},
    {"id": 2, "name": "Gadget", "price": Decimal("24.50"), "stock": 4, "status": "active"},
]}
with fake(Catalog, seed=seed, actions={"Product": {"retire": retire}}) as served:
    assert cheapest_in_stock(served.client()).name == "Gadget"
    assert served.calls[-1].path == "/v1/products/"

server.shutdown()
```

## 6. Now as two services

Above, one file played both parts. Apart, they share the contract and one key,
and nothing else. Four files, in one folder:

- `catalog_contract.py`: the block of step 1, as it is. Both sides import it.
- `catalog_app.py`: the service that answers. It lists who may call it, each by the
  id of its key.

```python
# catalog_app.py
from wsgiref.simple_server import make_server

from catalog_contract import Catalog
from remote_framework import configure
from remote_framework.handler import MemoryStore
from remote_framework.secret import EnvSecret
from remote_framework.serving import signed
from remote_framework.wsgi import wsgi_app

configure(REMOTE_MODEL_SIGNING_KEYS={"shop": EnvSecret("SHOP_TO_CATALOG_KEY")})


def retire(record, reason):
    return {"status": "retired", "notes": reason}


application = wsgi_app(Catalog, {"Product": MemoryStore(Catalog.Product)},
                       authenticate=signed(),            # the keys configured above
                       actions={"Product": {"retire": retire}})

if __name__ == "__main__":
    make_server("127.0.0.1", 8001, application).serve_forever()
```

- `remote.toml`: what the calling service knows of the other: where it is, and the key
  and the id it signs with. (Python 3.10 reads it with the `toml` extra.)

```toml
# remote.toml
REMOTE_MODEL_SECURITY_PROFILE = "dev"          # allows loopback; never in production

[REMOTE_SERVICES.catalog]                      # the name= of the contract
url = "http://127.0.0.1:8001"                  # without /v1: the contract has it
signing_key = { env = "SHOP_TO_CATALOG_KEY" }
signing_key_id = "shop"
```

- `shop.py`: the service that calls.

```python
# shop.py
from decimal import Decimal

from catalog_contract import Catalog
from remote_framework import configure
from remote_framework.client import client
from remote_framework.config import FileSource

configure(FileSource("remote.toml"))
catalog = client(Catalog)                      # one for the process, kept

widget = catalog.Product.create(name="Widget", price=Decimal("9.99"), stock=3)
print(widget.id, catalog.Product.objects.filter(price__lt=Decimal("10")).count())
```

Give both terminals the same key, and start the catalog first:

```bash
export SHOP_TO_CATALOG_KEY=a-long-random-secret-for-shop-to-catalog
python catalog_app.py                                    # one terminal
python shop.py                                           # the other: prints 1 1
remote call catalog_contract:Catalog Product list --config remote.toml    # the same, by hand
```

From here each side changes on its own. The catalog becomes a FastAPI, Flask or
Django app with a database ([Serving](serving.md)), and `shop.py` does not notice.
When the two live in two repositories, the contract is a small package that both
install.

## Where next

- [Contracts](contracts.md): every field option, messages, actions.
- [Serving](serving.md): FastAPI, Flask, Django, any ASGI or WSGI app, gRPC; real stores, hooks.
- [Production](production.md): what changes before this runs for real.
- [The mixed example](https://github.com/joegsuero/remote-framework/tree/master/examples/django-fastapi): a Django service and a FastAPI service calling each other, signed, traced, with `docker compose up`.
