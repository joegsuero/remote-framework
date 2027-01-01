# Testing

`fake(Service)` serves a contract from memory with the **real server code**:
the same handler, the same validation, the same errors. Your code reaches it
through its real HTTP backend with only the socket replaced. A query
production would refuse is refused in your test too, and there is nothing to
record or re-record when the contract changes.

```python run
from decimal import Decimal

from remote_framework import DomainError, Field, Resource, action, service
from remote_framework.exceptions import InvalidFilter
from remote_framework.testing import fake


class OutOfStock(DomainError, status=409):
    """There are not enough units left."""
    available: int = Field(ge=0)


@service(name="inventory", version="v1")
class Inventory:
    class Stock(Resource, operations=["list", "get", "create"]):
        sku: str = Field(pk=True, read_only=False, filterable=["exact", "in"])
        quantity: int = Field(ge=0, filterable=["gt"])
        reserved: int = Field(read_only=True, initial=0)

        @action(idempotent=True, errors=[OutOfStock])
        def reserve(self, quantity: int) -> "Inventory.Stock": ...


def reserve(record, quantity):
    left = record["quantity"] - record["reserved"]
    if left < quantity:
        raise OutOfStock(available=left)
    return {"reserved": record["reserved"] + quantity}


SEED = {"Stock": [{"sku": "TRN-1", "quantity": 3, "reserved": 0}]}
```

`reserve` here is the test's own. Its body lives in the inventory service, and a
service that calls it has only the contract, so it writes the few lines its tests
need. Every action the contract declares needs one. If you own both services, put
the real ones where both can import them, beside the contract, and pass those.

## A test

```python run
def available(inventory, sku):
    stock = inventory.Stock.get(sku)
    return stock.quantity - stock.reserved


def test_a_reservation_takes_units_until_none_are_left():
    with fake(Inventory, seed=SEED, actions={"Stock": {"reserve": reserve}}) as served:
        inventory = served.client()
        inventory.Stock.reserve("TRN-1", quantity=2)
        assert available(inventory, "TRN-1") == 1

        try:
            inventory.Stock.reserve("TRN-1", quantity=2)
        except OutOfStock as error:
            assert error.available == 1
            assert error.status_code == 409          # the server answered, as in production


test_a_reservation_takes_units_until_none_are_left()
```

## What a fake gives you

| | |
|:--|:--|
| `fake(Service, seed=..., actions=..., hooks=..., generate=...)` | Build it. `seed` maps resource names to lists of records |
| `with fake(...) as served:` | Serve it for the block, and point every `RemoteModel` whose service is this one at it. A client of the service that was not given the fake raises [`RealServiceCalled`](#testing-your-own-service) |
| `served.client()`, `served.async_client()` | A generated client wired to it |
| `served.attach(Model)` / `served.detach()` | Point any other `RemoteModel` at it |
| `served.calls` | Every request: `method`, `path`, `query`, `body`, `headers` |
| `fake(..., caller="orders")`, `with served.calling_as("other"):` | Who the requests come from, for a contract with `callers=`: no caller is a `401`, one it does not name a `403`, as on the real service |
| `fake(..., scopes=SCOPES)`, `with request_context(user_id="7"):` | The service's own [scopes](serving.md#each-user-their-own-records), and who the request is for. With `caller="gateway"` too, the user is believed as in production: only with `REMOTE_MODEL_TRUST_IDENTITY_HEADERS = ["gateway"]` |

```python run
with fake(Inventory, seed=SEED, actions={"Stock": {"reserve": reserve}}) as served:
    inventory = served.client()
    list(inventory.Stock.objects.filter(quantity__gt=0))

    call = served.calls[-1]
    assert (call.method, call.path, call.query) == ("GET", "/v1/stocks/", "quantity__gt=0")

    try:
        inventory.Stock.objects.filter(reserved__gt=0).count()
    except InvalidFilter:
        pass                       # refused in the client: served.calls did not grow
    assert len(served.calls) == 1
```

## A service that is down

`served.failing(...)` fails what is requested inside the block, and your code
gets the exception it would get in production. Without arguments it is a `503`:

```python run
from remote_framework.exceptions import RemoteModelException, RemoteTimeout


def shown(inventory, sku):
    try:
        return str(available(inventory, sku))
    except RemoteModelException:
        return "ask in the shop"


with fake(Inventory, seed=SEED, actions={"Stock": {"reserve": reserve}}) as served:
    inventory = served.client()
    with served.failing():
        assert shown(inventory, "TRN-1") == "ask in the shop"

    # The service took the units, and its answer was lost on the way.
    with served.failing(RemoteTimeout, on="Stock.reserve", times=1, work_done=True):
        for attempt in range(2):
            try:
                inventory.Stock.reserve("TRN-1", quantity=1, idempotency_key="order-7")
            except RemoteTimeout:
                pass                    # and your code tries again
    assert inventory.Stock.get("TRN-1").reserved == 1      # once, thanks to the key
```

| | |
|:--|:--|
| `failing(503)`, `failing(429, retry_after=5)` | The service, or a proxy before it, answers that: a `429` or a `5xx`. A fake has no rate limits of its own, so this is how to test being over one. Any other status is an answer of the contract, and the fake gives it when the request earns it |
| `failing(RemoteTimeout)` | No answer in time. Also `RemoteConnectionError`, and `UnresolvableHost` for a service that is not there |
| `slow(0.2)` | The answer takes that long, and the time really passes. A shorter timeout or `deadline()` ends the wait with a `RemoteTimeout` |
| `on="Stock"`, `on="Stock.reserve"` | Only that resource, or that operation (`list`, `get`, `create`, `update`, `delete` or an action) |
| `times=1` | Only the first requests that match. The next ones are answered |
| `work_done=True` | The service does the work and only the answer is lost |

A fake's client does not retry by itself, so a test sees each failure.

## Read-only fields need a source

A read-only field that is never null and has no `initial` -- a creation
date, a computed total -- comes from the server in production: a database
default or a hook. A fake has neither, so it refuses to start until you say
where the value comes from:

```python
fake(Orders, generate={"Order": {"placed": lambda values: datetime.now(timezone.utc),
                                 "total": lambda values: Decimal("0")}})
```

or pass the service's real hooks (`hooks=HOOKS`), which is better: the test
then runs your business logic too.

## Testing your own service

Test the service you write through its door, with your framework's own
test client (FastAPI's `TestClient`, Django's test client), and its calls to
other services through their fakes.

**`with fake(...)` alone replaces only the `RemoteModel`s of that service.** A
client your code made with `client(Catalog)` or `remote_client(Catalog)` is still
set to call the address in the settings. While the fake is open it raises
`RealServiceCalled` instead, and nothing is sent, so a test cannot reach a real
service of that name by mistake. Put the fake in its place too:

| The code under test has | In the test |
|:--|:--|
| A `RemoteModel`, Django's or not | `with fake(Catalog):` is enough |
| FastAPI: `Depends(catalog_client)`, where `catalog_client = remote_client(Catalog)` | `app.dependency_overrides[catalog_client] = lambda: catalog.async_client()` |
| Flask: `remote_client(Catalog)` | `with remote.override(Catalog, catalog.backend(versioned=False)):`, where `remote` is the app's `RemoteFramework` |
| `catalog = client(Catalog)` in a module | `monkeypatch.setattr(shop, "catalog", catalog.client())` |

For a FastAPI route that reserves stock through `Depends(inventory_client)`:

```python
from shop.app import app, inventory_client          # inventory_client = remote_client(Inventory)

def test_a_checkout_reserves_the_stock():
    with fake(Inventory, seed=SEED, actions={"Stock": {"reserve": reserve}}) as inventory:
        app.dependency_overrides[inventory_client] = lambda: inventory.async_client()
        try:
            response = TestClient(app).post("/checkout", json={"sku": "TRN-1", "quantity": 1})
        finally:
            app.dependency_overrides.clear()
        assert response.status_code == 201
        assert inventory.client().Stock.get("TRN-1").reserved == 1
```

Declare the dependency once, as `inventory_client`, and use that name in every
route: `remote_client(Inventory)` written in each one is a new function each time,
and an override finds only the one it names. `versioned=False` says that the client
puts the version in the path itself, as every client made from a contract does.

The routes of a contract refuse a test client, which signs nothing, with a `401`.
Sign the request as a caller would:

```python
from remote_framework.signing import RequestSigner

signer = RequestSigner("the-key-the-test-configured", key_id="shop")
path = "/api/v1/orders/"
response = client.get(path, headers=signer.headers_for("GET", path, None))
```

To test the hooks and actions of your own contract without a door, give them to
a fake of it: `fake(Orders, hooks=HOOKS, actions=ACTIONS, caller="shop")`.

`RealServiceCalled` is an `AssertionError`, and not one of the library's errors for
a service that fails, so an `except RemoteModelException` in your code does not take
it for a service that is down. To compare a fake with a real service on purpose, give
the client its address: `client(Catalog, backend=HttpBackend(base_url="http://..."))`,
with `HttpBackend` from `remote_framework.backends.http`, goes where it is told.

## Certifying a store or an adapter

Every store, door and fake the library ships answers the generated client the
same way, and `remote_framework.conformance` is the exam that checks it. A
store you write yourself (over Tortoise, Peewee, Mongo…) or an adapter for a
framework the library does not cover (Litestar, Quart…) can sit the same exam:
inherit one class, write one method, and pytest collects the whole battery.
Install pytest next to the library; the module asks for it by name if it is
missing.

A store builds itself for the exam's resource and rows:

```python
from remote_framework.conformance import StoreConformance

from mystore import MongoStore


class TestMongoStore(StoreConformance):
    def make_store(self, resource, rows):
        return MongoStore(resource, collection=fresh_collection(), seed=rows)
```

For a store that leaves `pages_by_cursor` unset, set `pages_by_cursor = False`
in the test class too: it cannot pass the test that deletes a record between
two pages. For one without `write_many`, set `writes_together = False`.

The rows bring their own keys, 1 to 5. PostgreSQL does not count those: tell its
sequence to go on after the last one, or the first create of the exam repeats
the key 1.

An adapter builds its app around the exam's service, stores and actions, and
says how it is called:

```python
from starlette.applications import Starlette
from starlette.routing import Mount
from remote_framework.asgi import asgi_app
from remote_framework.conformance import AdapterConformance


class TestStarletteMount(AdapterConformance):
    interface = "asgi"          # or "wsgi"
    prefix = "/api"             # a path the app routes itself; `mount` is a root_path

    def make_app(self, service, stores, actions):
        door = asgi_app(service, stores, anonymous=True, actions=actions)
        return Starlette(routes=[Mount("/api", app=door)])
```

The exam runs the real generated client against your piece, in the same
process: no server, no sockets. Its contract (`Catalog.Product`, with a
nested message, two actions on a record and one on the collection) and its
five rows are fixed, and every answer it expects is written out by hand, so a
piece passes by answering like the library, not by agreeing with another piece.

| Hook | Class | What it does |
|:--|:--|:--|
| `make_store(resource, rows)` | both | The store under test, holding `rows`. An adapter defaults to `MemoryStore` |
| `make_concurrent_store(resource, rows)` | store | A store thirty threads can use at once; without it that test is skipped |
| `durable_messages = False` | store | Skips the test of a message stored before one of its fields existed |
| `make_app(service, stores, actions)` | adapter | The app under test, serving without authentication |
| `interface`, `mount`, `prefix` | adapter | How the app is called and where the contract's paths start |
| `calls(app)` | adapter | Replace it for an app that is neither ASGI nor WSGI |

A test you need to skip is a method: override it in your class with a
`pytest.skip("why")`. The battery is experimental, and a new test in a later
version can fail a piece that passes today; the changelog says when one is
added. The library's own pieces run on the same classes, in
`tests/conformance/test_servers.py` of its repository.

## No `mock_remote_model`

The older `mock_remote_model(Model, seed_data=[...])` was removed before
0.5.0: it interpreted filters on its own instead of running the server's
code, so a test could pass against behaviour production does not have. Use
`fake()`. A test that needs no contract can still hand a manager a
`MockBackend` with `Model.objects.set_backend(backend)`.
