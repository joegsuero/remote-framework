# Testing

`fake(Service)` serves a contract from memory with the **real server code**:
the same handler, the same validation, the same errors. Your code reaches it
through its real HTTP backend with only the socket replaced. A query
production would refuse is refused in your test too, and there is nothing to
record or re-record when the contract changes.

```python run
from decimal import Decimal

from remote_framework import Field, Resource, action, service
from remote_framework.exceptions import InvalidFilter, RemoteValidationError
from remote_framework.handler import InvalidInput
from remote_framework.testing import fake


@service(name="inventory", version="v1")
class Inventory:
    class Stock(Resource, operations=["list", "get", "create"]):
        sku: str = Field(pk=True, read_only=False, filterable=["exact", "in"])
        quantity: int = Field(ge=0, filterable=["gt"])
        reserved: int = Field(read_only=True, initial=0)

        @action(idempotent=True)
        def reserve(self, quantity: int) -> "Stock": ...


def reserve(record, quantity):
    if record["quantity"] - record["reserved"] < quantity:
        raise InvalidInput({"quantity": ["not enough stock"]})
    return {"reserved": record["reserved"] + quantity}


SEED = {"Stock": [{"sku": "TRN-1", "quantity": 3, "reserved": 0}]}
```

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
        except RemoteValidationError as error:
            assert error.error_dict == {"quantity": ["not enough stock"]}
            assert error.status_code == 400          # the server answered, as in production


test_a_reservation_takes_units_until_none_are_left()
```

## What a fake gives you

| | |
|:--|:--|
| `fake(Service, seed=..., actions=..., hooks=..., generate=...)` | Build it. `seed` maps resource names to lists of records |
| `with fake(...) as served:` | Serve it for the block, and point every `RemoteModel` whose service is this one at it |
| `served.client()`, `served.async_client()` | A generated client wired to it |
| `served.attach(Model)` / `served.detach()` | Point any other `RemoteModel` at it |
| `served.calls` | Every request: `method`, `path`, `query`, `body`, `headers` |
| `fake(..., caller="orders")`, `with served.calling_as("other"):` | Who the requests come from, for a contract with `callers=`: no caller is a `401`, one it does not name a `403`, as on the real service |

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
other services through their fakes:

```python
def test_placing_an_order_reserves_the_stock(client):            # FastAPI TestClient
    with fake(Inventory, seed=SEED, actions={"Stock": {"reserve": reserve}}) as inventory, \
         fake(Catalog, seed=CATALOG_SEED):
        response = client.post("/checkout", json={"sku": "TRN-1", "quantity": 1})
        assert response.status_code == 201
        assert inventory.client().Stock.get("TRN-1").reserved == 1
```

The clients a framework hands your code take a fake's backend in place of
the real one, without touching the code under test:

| Framework | Put the fake in place |
|:--|:--|
| FastAPI | `remote_client(Catalog, backend=catalog.async_backend(versioned=False))`, or FastAPI's `app.dependency_overrides` |
| Flask | `with remote.override(Catalog, catalog.backend(versioned=False)):`, where `remote` is the app's `RemoteFramework` |
| Django | `with fake(Catalog):` attaches to every `RemoteModel` of the service |

A store you write yourself should pass `tests/conformance/` from the
library's repository, which every built-in server, store and fake passes.

## `mock_remote_model` is on its way out

The older `mock_remote_model(Model, seed_data=[...])` interprets filters on
its own instead of running the server's code, so a test can pass against
behaviour production does not have. It is kept for one more version; use
`fake()`.
