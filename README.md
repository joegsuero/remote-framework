# remote-framework

**Serve and call Python microservices from one declared contract, in any Python framework.**
Each service keeps the framework its team already uses -- FastAPI, Flask, Django, any ASGI or
WSGI app, or gRPC -- and all of them get the same servers, typed client, test fakes, OpenAPI
and protobuf from one `@service` class. The core depends on no web framework.

[![CI](https://github.com/joegsuero/remote-framework/actions/workflows/ci.yml/badge.svg)](https://github.com/joegsuero/remote-framework/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%20%E2%80%93%203.14-blue)](https://pypi.org/project/remote-framework/)
[![Frameworks](https://img.shields.io/badge/serves-FastAPI%20%C2%B7%20Flask%20%C2%B7%20Django%20%C2%B7%20ASGI%20%C2%B7%20WSGI%20%C2%B7%20gRPC-orange)](https://joegsuero.github.io/remote-framework/#serving)
[![License](https://img.shields.io/badge/license-MIT-green)](https://github.com/joegsuero/remote-framework/blob/master/LICENSE)

> **Status: 0.5.0, beta.** The API may change before 1.0, and every change is in the
> [changelog](https://github.com/joegsuero/remote-framework/blob/master/CHANGELOG.md).
>
> **Documentation: <https://joegsuero.github.io/remote-framework/>**. Every example in it
> runs in CI. For AI agents:
> [`llms.txt`](https://github.com/joegsuero/remote-framework/blob/master/docs/site/llms.txt).

---

## Why

Two services that talk over HTTP usually agree on their API in three places that
drift apart: the server's views, the client's requests, and the mocks in the tests.
A field renamed on one side is a 500 in production and a green test suite.

Here the agreement is written once, as Python, and everything else is generated
from it and checked against it:

```python
from decimal import Decimal

from remote_framework import Field, Resource, action, service


@service(name="inventory", version="v1")
class Inventory:
    class Stock(Resource, operations=["list", "get", "create"], callers=["orders"]):
        sku: str = Field(pk=True, read_only=False, pattern=r"^[A-Z]{3}-\d+$")
        quantity: int = Field(ge=0, filterable=["gt", "lt"])
        price: Decimal = Field(gt=Decimal("0"), orderable=True)

        @action(idempotent=True)
        def reserve(self, quantity: int) -> "Inventory.Stock": ...
```

Have the tables already? `remote contract draft shop.models` writes a first contract from
Django models or SQLAlchemy tables, closed until you open it.

| From the contract | |
|:--|:--|
| **Servers, in any framework** | `contract_router` (FastAPI), `wsgi_app` (Flask or any WSGI server), `asgi_app` (any ASGI app), `serve()` (Django), `grpc_server`. One framework-free handler behind all of them, so each answers every request the same way |
| **A typed client** | `client(Inventory).Stock.objects.filter(quantity__gt=0)`. An undeclared filter is refused before any request is sent, and with `remote export --client` by mypy, pyright and your editor |
| **Adapters for each framework's idioms** | FastAPI `Depends(remote_client(Inventory))` and `Depends(signed())`; a Django model, `class Stock(RemoteModel, contract=Inventory.Stock)`, for forms and the admin; plain WSGI and ASGI apps for the rest |
| **Test fakes** | `fake(Inventory)` runs the real server code in memory. No HTTP mocks |
| **Schemas** | OpenAPI 3.1, read back too, and a `.proto` with field numbers locked in a committed file |
| **CI gates** | `remote contract diff` fails a breaking change within a version; `remote doctor` audits a configuration |

## Install

```bash
pip install remote-framework                 # the core: contract, client, WSGI/ASGI doors
pip install "remote-framework[fastapi]"      # or [flask], [grpc], [sqlalchemy], [redis], [django], [server] ...
```

Until 0.5.0 is on PyPI those lines find nothing. Install it from GitHub, with any
extra in the same place:

```bash
pip install "remote-framework[fastapi] @ git+https://github.com/joegsuero/remote-framework"
```

Extras are listed in [Installation](https://joegsuero.github.io/remote-framework/#installation).

## In one minute

**Serve it.** Give each resource a store and each action an implementation:

```python
from remote_framework.handler import MemoryStore
from remote_framework.serving import signed
from remote_framework.wsgi import wsgi_app

def reserve(record, quantity):
    return {"quantity": record["quantity"] - quantity}

app = wsgi_app(Inventory, {"Stock": MemoryStore(Inventory.Stock)},
               # HMAC. In settings, REMOTE_MODEL_SIGNING_KEYS = {"orders": <its key>}
               authenticate=signed(),
               actions={"Stock": {"reserve": reserve}})
```

**Call it** from another service. Values come back as their contract types:

```python
from remote_framework.client import client

inventory = client(Inventory)       # URL and signing key from REMOTE_SERVICES["inventory"]
for stock in inventory.Stock.objects.filter(quantity__gt=0).order_by("price"):
    print(stock.sku, stock.price)   # a Decimal
inventory.Stock.reserve("TRN-1", quantity=2, idempotency_key="order-41")
```

**Test it** with the server's own code, in process:

```python
from remote_framework.testing import fake

with fake(Inventory, seed={"Stock": [{"sku": "TRN-1", "quantity": 5, "price": Decimal("2.50")}]},
          actions={"Stock": {"reserve": reserve}}, caller="orders") as served:
    assert served.client().Stock.reserve("TRN-1", quantity=2).quantity == 3
```

The [Quickstart](https://joegsuero.github.io/remote-framework/#quickstart) is the
same in full, over real HTTP with signed requests, in one file that runs, and then
as two services in two processes.

## Built for production

- **Identity between services.** HMAC request signing with replay protection, mTLS
  with SPIFFE IDs, or short-lived service tokens. One key per pair of services.
- **Authorization in the contract.** `callers=` names who may call each resource
  and action; every door answers 401 or 403 before it looks at anything else.
- **Secrets as references.** `EnvSecret`, `FileSecret`, `VaultSecret`, `AWSSecret`,
  all rotated without a restart. A secret never reaches a log or an exception.
- **Safe destinations.** SSRF checks after DNS resolution, with the connection
  pinned to the approved address, and security profiles (`public`, `internal`).
- **Resilience.** Deadlines propagated across services, retries only where they are
  safe, idempotency keys honoured by every server, and a circuit breaker.
- **Shared state.** Nonces and idempotency keys in Redis behind several workers. If
  Redis is down, requests are refused: nothing is served unprotected.
- **Observability.** W3C trace context on every call, and OpenTelemetry spans and
  metrics.

The [production checklist](https://joegsuero.github.io/remote-framework/#production)
walks through each one, and `remote doctor --strict` checks a configuration
against it.

## What it is not

It is not a full ORM over the network: there are no joins between services, and a
queryset `.update()` reads its records and writes them by key. It is not a generic REST client:
it integrates your Python services with each other, and third-party APIs are better
served by their SDKs. It is not a service mesh or an event bus. The
[Introduction](https://joegsuero.github.io/remote-framework/#introduction) says
where the edges are.

## Documentation

| | |
|:--|:--|
| [Contracts](https://joegsuero.github.io/remote-framework/#contracts) | Resources, fields, constraints, messages, actions, who may call |
| [Serving](https://joegsuero.github.io/remote-framework/#serving) | FastAPI, Flask, Django, ASGI, WSGI and gRPC; stores, hooks, authentication |
| [Calling](https://joegsuero.github.io/remote-framework/#calling) | The generated client, async, framework adapters, errors, deadlines |
| [Testing](https://joegsuero.github.io/remote-framework/#testing) | `fake()` |
| [Evolving contracts](https://joegsuero.github.io/remote-framework/#evolving-contracts) | Compatible and breaking changes, versions, the protobuf lock |
| [Production](https://joegsuero.github.io/remote-framework/#production) | The checklist |
| [Reference](https://joegsuero.github.io/remote-framework/#reference) | Every setting, the CLI, the exceptions, the public API |
| [For agents](https://joegsuero.github.io/remote-framework/#for-agents) | Rules and error-to-fix tables for AI coding agents |

## Development

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q && ruff check .
```

See [CONTRIBUTING.md](https://github.com/joegsuero/remote-framework/blob/master/CONTRIBUTING.md),
[CODE_OF_CONDUCT.md](https://github.com/joegsuero/remote-framework/blob/master/CODE_OF_CONDUCT.md)
and, for vulnerabilities, [SECURITY.md](https://github.com/joegsuero/remote-framework/blob/master/SECURITY.md).

## License

MIT. See [LICENSE](https://github.com/joegsuero/remote-framework/blob/master/LICENSE).
