# Introduction

**remote-framework** lets Python services talk to each other through
one declared contract. You describe a service once -- its resources, fields,
rules and actions -- and the library gives you, from that one declaration:

- a **server** in whichever framework the service uses: FastAPI, Flask or
  any WSGI server, any ASGI app, Django, or gRPC;
- a **typed client** that refuses an invalid query before it reaches the
  network, from any Python process;
- **adapters** for each framework's own idioms: FastAPI dependencies, a
  Django model for forms and the admin, plain WSGI and ASGI apps;
- an **in-memory fake** of the service for tests, running the real server
  code;
- an **OpenAPI 3.1** document, a **`.proto`** file, and a **compatibility
  check** that fails CI on a breaking change.

Every call goes through one policy: retries only where they are safe,
deadlines shared across hops, a circuit breaker per service, request signing,
mTLS, SSRF protection and traces. The import name is `remote_framework`.

```python
from decimal import Decimal
from remote_framework import Field, Resource, service

@service(name="catalog", version="v1")
class Catalog:
    class Product(Resource, operations=["list", "get", "create"]):
        id: int = Field(pk=True)
        name: str = Field(max_length=100, filterable=["exact", "icontains"])
        price: Decimal = Field(gt=Decimal("0"), filterable=["lt"], orderable=True)
```

```python
from remote_framework.client import client

catalog = client(Catalog)                      # URL and keys from settings
cheap = catalog.Product.objects.filter(price__lt=Decimal("10")).order_by("price")
catalog.Product.objects.filter(stock__lt=5).count()    # InvalidFilter, and no request
```

## Framework-agnostic

The core -- the contract, the handler every server runs, the client, the
fakes, the security and resilience layers, `remote doctor` -- depends on no
web framework: `pip install remote-framework` installs `requests` and
nothing else. Each framework gets a thin adapter over that core, in an
extra of its own, and the adapters are held to each other: `tests/conformance/`
sends the same requests to every server and requires the same answers.

So a service picks its framework for its own reasons, and the services it
talks to never know which one it chose. A FastAPI service calls a Django one,
a Flask service calls a gRPC one, with the same client and the same
contract. Where a framework has an idiom worth using -- `Depends` in FastAPI,
models and forms in Django -- there is an adapter for it; nothing else
depends on it.

## When to use it

- You run **several Python services that call each other** and want one
  source of truth for what each one accepts and returns.
- You want **tests without HTTP mocks**: a fake that runs the real server
  code from memory, so a query production would refuse is refused in tests.
- You need the **security and resilience** a service-to-service call needs
  (signing, mTLS, deadlines, idempotency, a breaker) without writing it per
  call site.
- You mix frameworks -- a FastAPI inventory, a Flask orders service, a
  Django catalog -- or transports (HTTP and gRPC) and want the same client
  and the same rules for all of them.

## What it is not

- **Not a generic REST client.** It speaks the REST binding its own servers
  serve. For a third-party API, use that API's SDK.
- **Not a full ORM over the network.** No joins or aggregates across
  services. A queryset's `.update()` reads its records and writes them by key,
  many to a request [where the contract says so](calling.md#many-at-once).
- **Not event-driven.** No queues, no broker and no subscribers. A write across
  services has hooks that undo their steps, and
  [undos outlive the process](serving.md#undos-that-outlive-the-process). An
  event can be written with its record and
  [handed to your queue](serving.md#events-to-your-queue); from there on,
  delivering it is your broker's job.
- **Not a service mesh.** It does mTLS because a client must hold its own
  key, not to replace your mesh's traffic policy.

## Status

Version **0.5.0**, **beta**: the first release meant for PyPI. Until it is
published there, install it from GitHub ([Installation](installation.md)).
It supports Python 3.10 to 3.14, tested in CI with FastAPI, Flask, any ASGI or
WSGI server, gRPC, and Django 4.2 to 6.1 for the Django adapter. The API may still change
before 1.0; every change is listed in
[CHANGELOG.md](https://github.com/joegsuero/remote-framework/blob/master/CHANGELOG.md).
[Releasing 0.5.0](releasing.md) says what was verified and what is still
open.

## How these docs are organised

| Page | Read it when |
|:--|:--|
| [Installation](installation.md) | You are adding the package |
| [Quickstart](quickstart.md) | You want a contract served and called in ten minutes |
| [Contracts](contracts.md) | You are declaring a service |
| [Serving](serving.md) | You are exposing a contract from FastAPI, Flask, Django, ASGI, WSGI or gRPC |
| [Calling](calling.md) | You are calling a service: the client, async, framework adapters, errors |
| [Testing](testing.md) | You are writing tests against a service you call |
| [Evolving contracts](evolving-contracts.md) | You are changing a contract that has clients |
| [Production](production.md) | You are deploying |
| [Releasing 0.5.0](releasing.md) | You maintain the library and want to ship it |
| [Reference](reference.md) | You need a setting, a CLI flag or an exception |
| [For AI agents](for-agents.md) | You are an agent writing code with this library |

Everything here is also available as plain Markdown for tools and agents:
[`llms.txt`](llms.txt) indexes the pages and
[`llms-full.txt`](llms-full.txt) holds all of them in one file.
