# Serving

A **door** serves a contract: it reads requests, checks them against the
contract, calls the store, and checks every answer before it leaves. Every
door runs the same framework-free handler, so FastAPI, Flask, Django, any ASGI
or WSGI app and gRPC answer the same request the same way (`tests/conformance/`
holds them to it). Choose the door for the framework the service already
uses; nothing about the contract or its callers changes with it.

| Door | Framework | Import |
|:--|:--|:--|
| `contract_router(service, stores, ...)` | FastAPI | `remote_framework.fastapi` (`fastapi` extra) |
| `contract_blueprint(service, stores, ...)` | Flask | `remote_framework.flask` (`flask` extra) |
| `wsgi_app(service, stores, ...)` | Any WSGI app or server | `remote_framework.wsgi` (core) |
| `asgi_app(service, stores, ...)` | Starlette, or any ASGI app or server | `remote_framework.asgi` (core) |
| `serve(service, **managers)` | Django (with DRF) | `remote_framework.server` (`server` extra) |
| `grpc_server(service, stores, address, ...)` | gRPC, beside any of them | `remote_framework.grpc_server` (`grpc` extra) |

Every door takes the same keyword arguments:

| Argument | Meaning |
|:--|:--|
| `stores` | `{"ResourceName": store}`, one per resource (Django: managers as keywords) |
| `authenticate=` | How callers prove who they are, e.g. `signed()`. Required, unless `anonymous=True` |
| `actions=` | `{"ResourceName": {"action_name": implementation}}`. Every declared action needs one, or the door refuses to start |
| `hooks=` | `{"ResourceName": {"create": fn, "update": fn, "delete": fn}}` |
| `scopes=` | `{"ResourceName": {"field": fn}}`: whose records a request may see ([Each user their own records](#each-user-their-own-records)) |
| `idempotency=` | `True` (the store `REMOTE_MODEL_IDEMPOTENCY_STORE` names, else one per process), `False`, or a store |
| `limits=` | `True` (what `REMOTE_MODEL_RATE_LIMITS` says, by default nothing), `False`, or the limits: `"100/s"`, `{"*": "100/s", "reports": "300/m"}` ([Rate limits](production.md#rate-limits)) |

A door checks what it can **when it is built**: a missing store, a missing
action, a column that cannot hold what the contract says. Every problem is
reported at once, before the first request.

### The same pieces in every framework

Whichever framework a service uses, it gets the same five pieces, built on
the same rules:

| | FastAPI | Flask | Django | Any ASGI or WSGI app |
|:--|:--|:--|:--|:--|
| Serve a contract | `contract_router` | `contract_blueprint` | `serve` | `asgi_app`, `wsgi_app` |
| Call a service | `Depends(remote_client(Catalog))` | `remote_client(Catalog)` | `RemoteModel(contract=...)`, `client(Catalog)` | `client(Catalog)` |
| Deadline, context and signature on your own routes | the `remote_framework.asgi` middlewares | `RemoteFramework(app)` | the `remote_framework.middleware` middlewares | the `asgi` or `wsgi` middlewares |
| Another service's errors answered with the right status | `install_error_handlers(app)` | `RemoteFramework(app)` | `RemoteErrorMiddleware` | `RemoteErrorMiddleware` |
| A fake in place of a service, in tests | `remote_client(..., backend=...)` | `remote.override(...)` | `with fake(Catalog):` | `fake(Catalog).client()` |

[Testing](testing.md#testing-your-own-service) shows the last row.

## FastAPI

```python
from fastapi import Depends, FastAPI
from remote_framework import configure
from remote_framework.fastapi import contract_router, signed
from remote_framework.sqlalchemy_store import SQLAlchemyStore

configure(from_env=True)            # REMOTE_MODEL_SIGNING_KEYS etc. from the environment

app = FastAPI()
app.include_router(
    contract_router(Inventory, {"Stock": SQLAlchemyStore(Inventory.Stock, stock_table, engine)},
                    dependencies=[Depends(signed())],
                    actions={"Stock": {"reserve": reserve}}),
    prefix="/api",
)
```

The routes are FastAPI's own: `Depends` authenticates them and `/docs`
describes them. A route of yours calls another service through
`Depends(remote_client(Catalog))`, and `install_error_handlers(app)` turns
another service's errors into the right status in your own routes
([Calling](calling.md#errors)).

## Flask

```python
from flask import Flask
from remote_framework.flask import RemoteFramework, contract_blueprint
from remote_framework.secret import EnvSecret
from remote_framework.serving import signed

app = Flask(__name__)
app.config["REMOTE_MODEL_SIGNING_KEYS"] = {"shop": EnvSecret("SHOP_TO_ORDERS_KEY")}
RemoteFramework(app)

app.register_blueprint(
    contract_blueprint(Orders, {"Order": orders_store}, authenticate=signed(),
                       hooks={"Order": {"create": place_order}},
                       actions={"Order": {"cancel": cancel}}),
    url_prefix="/api",
)
```

`RemoteFramework(app)` is the extension, once per app (or
`remote.init_app(app)` in an application factory). It configures the library
from every `REMOTE_MODEL_*` key and `REMOTE_SERVICES` in `app.config`,
refusing a misspelt one; wraps `app.wsgi_app` in the deadline and context
middlewares, and the signature one with `signatures=True`
([below](#your-own-routes-the-middlewares)); and answers another service's
errors in your own views ([Calling](calling.md#errors)). Each part can be
turned off: `context=False`, `deadline=False`, `error_handlers=False`. The
settings are process-wide, as Django's are, so two apps in one process that
give the same setting different values are refused.

The blueprint authenticates in one of three ways, and one has to be chosen:
`authenticate=` as for any door, `before_request=[...]` with Flask functions
that return a response to refuse a caller (`remote_framework.flask.signed()`
is one; whoever a function leaves in `g.remote_caller` is the caller), or
`anonymous=True`. `<prefix>/_health` and `<prefix>/_ready` answer without
authentication, for a probe.

## Any WSGI server

```python
from remote_framework.serving import signed
from remote_framework.wsgi import wsgi_app

application = wsgi_app(Orders, {"Order": orders_store}, authenticate=signed(),
                       actions={"Order": {"cancel": cancel}})
```

Serve `application` with gunicorn or any WSGI server, or mount it beside an
app with werkzeug's `DispatcherMiddleware`. `asgi_app` is the same for an
ASGI application:
`app.mount("/api", asgi_app(Catalog, {"Product": store}, authenticate=signed()))`.

## Django

```python
# urls.py
from django.urls import include, path
from remote_framework.server import serve

urlpatterns = [
    path("api/", include(serve(Catalog, Product=Product.objects,
                               actions={"Product": {"retire": retire}}))),
]
```

`serve()` builds a DRF `ViewSet` per resource over a `DjangoStore`, so your
project's DRF authentication, permissions and throttling apply. Requests are
authenticated by `RemoteSignatureMiddleware`:

```python
# settings.py
MIDDLEWARE = ["remote_framework.middleware.RemoteSignatureMiddleware", ...]
REMOTE_MODEL_SIGNING_KEYS = {"shop": EnvSecret("SHOP_TO_CATALOG_KEY")}
REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES = ["/api/v"]   # default: every path
```

`"/api/v"` is the start of every path of a contract mounted at `/api/`, whatever
its version, and leaves out `/api/_health` and `/api/_ready`. With `"/api/"`, or
without the setting, a probe that cannot sign gets a `401` from both, and
Kubernetes takes the service for a dead one. A route of your own that has to
be signed goes in the list too, since `"/api/v"` may not cover it.

**Pass the manager, `Product.objects`, and not `Product.objects.all()`.** A
manager is asked for its records on each request. A queryset is built once, when
the URLs are loaded, and what its manager looked at to build it stays in it: if
`objects` filters by the tenant of the request, every tenant reads the records of
the first one. `serve()` logs a warning when a queryset may hold such a
condition. The queryset of a manager that looks at nothing, such as
`Product.objects.filter(active=True)`, is fine.

A manager finds the tenant where your middleware leaves it, and a request from another
service carries no user to look it up by. Its caller sends the tenant it was serving,
and under `RemoteContextMiddleware` it is `current_context().tenant`, if this service
believes that caller: `REMOTE_MODEL_TRUST_IDENTITY_HEADERS = ["shop"]`. Set yours from
there.

**What the model refuses is a `400`**, so the rules you had keep working:

| Refused by | The caller gets |
|:--|:--|
| A `ValidationError` raised in the model's `save()` | Its messages, by field |
| A unique column, or a `UniqueConstraint` or `CheckConstraint` of `Meta.constraints` | Django's own message for it |
| A `ForeignKey` to a key that no record has | The field, and the key |
| A decimal with more digits than the column's `max_digits` or `decimal_places` | The field, and how many fit |
| [Any other value its column cannot hold](#what-a-column-cannot-hold) | The field, and what fits |

A record that others point at (`on_delete=PROTECT` or `RESTRICT`) is not
deleted, and the caller gets a `409`.

A message about the whole record, or about a column that is not in the contract,
goes under `non_field_errors`. Django does not run a model's validators or its
`clean()` when it saves, and neither does the door: put in the contract the
bounds a client has to respect.

`serve()` refuses to start on a model it could not honour: a nullable column
for a field the contract says is never null, a column shorter than the
contract's `max_length`, a field with no column. Every problem is one line of
one `ImproperlyConfigured`.

### A field from another table, or under another name

A field is served from the model field of the same name. `sources=` names another:
of the same model, or of one that a relation leads to, written as in a `filter()`.

```python
# contracts/inventory.py
@service(name="inventory", version="v1")
class Inventory:
    class Stock(Resource, operations=["list", "get", "create", "update"]):
        id: int = Field(pk=True)
        item: int = Field(ref="Item")
        item_sku: str = Field(read_only=True, max_length=20, filterable=True, orderable=True)
        lot: str = Field(max_length=50, default="")
```

```python
# urls.py
serve(Inventory, Item=Item.objects, Stock=Stock.objects,
      sources={"Stock": {"item_sku": "item__sku", "lot": "batch_number"}})
```

The contract does not say where a value is kept, so you can move a column without
changing it. For a door of another framework, the store takes the names of its
resource: `DjangoStore(Inventory.Stock, Stock.objects, sources={"item_sku": "item__sku"})`.

A field with another name, like `lot`, does all that any other does. One read through
a relation, like `item_sku`, belongs to another record, and that decides the rest:

| | |
|:--|:--|
| Queries | It is joined to the query that reads the records, so a list costs the same whatever its length. The join reads every column of the other table |
| Filters, search, ordering, pages by cursor | As any other field, if the contract declares them. Index the column in its own table |
| A relation that is empty | The field is `null`, and has to be `Optional[...]` in the contract |
| Writes | It is `Field(read_only=True)`. To give the record another item, write `item`; the answer has the new `item_sku` |
| Who may see it | Whoever sees the record. The other model's manager, and the scopes of its resource, are not asked: a deleted item still shows its SKU. Serve only what every caller of this resource may read |
| Actions and [`if_unchanged=`](calling.md#two-that-write-at-once) | If the value had changed when the write arrives, or the record refers to another item, it is a conflict. Another table's row is not locked: a change to it in the instant between that check and the write is not seen. Each such write makes one more query |

`serve()` refuses to start on a name that leads to no column, on a relation that leads
to many records (serve those as a resource of their own), on a key read from another
table, and on a field that a client would write there. What `annotate()` adds is not a
column, and is not served.

## Your own routes: the middlewares

A door applies the deadline, the request context and the signature check to
the contract's routes. The routes your app writes itself get the same three
from a middleware, with the same rules and the same settings in every
framework:

| Middleware | What it does |
|:--|:--|
| `RemoteSignatureMiddleware` | Refuses a request that is not signed, is stale or was seen before (`401`), for the paths `REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES` names (default: every path). The key id that signed is the request's `current_caller()`. Refuses to start without `REMOTE_MODEL_SIGNING_KEYS` |
| `RemoteContextMiddleware` | Adopts the correlation id (or makes one) and echoes it back, continues the caller's trace, and fills the [request context](calling.md#request-context) that the calls your route makes carry on |
| `RemoteDeadlineMiddleware` | Runs the request under the tighter of the caller's `X-Request-Deadline-Ms` and `REMOTE_MODEL_DEADLINE`, so the calls your route makes get what is left |
| `RemoteErrorMiddleware` | Answers another service's error that escapes your route by whose fault it is, as `install_error_handlers` does in FastAPI and Flask: its 400 or 422 by field, its 404 and 409 as they were, 503 or 504 with `X-Remote-Dependency: failed` when it is down, out of time or over its rate limit, 502 otherwise. Django, and any ASGI or WSGI app |

| Framework | Import | Install |
|:--|:--|:--|
| Any ASGI app: FastAPI, Starlette, Litestar, Quart | `remote_framework.asgi` | `app.add_middleware(RemoteContextMiddleware)`, or `app = RemoteContextMiddleware(app)` |
| Flask | `remote_framework.flask` | `RemoteFramework(app)` installs the deadline and context middlewares, and the signature one with `signatures=True` |
| Any WSGI app: Bottle, Pyramid, Flask by hand | `remote_framework.wsgi` | `app.wsgi_app = RemoteContextMiddleware(app.wsgi_app)` |
| Django | `remote_framework.middleware` | `MIDDLEWARE = ["remote_framework.middleware.RemoteContextMiddleware", ...]` |

Put the signature middleware outermost, because it reads the body to check
it (and hands the same bytes on), then the context, then the deadline. With
Starlette's and FastAPI's `add_middleware`, the last one added is the
outermost:

```python
from remote_framework.asgi import (
    RemoteContextMiddleware,
    RemoteDeadlineMiddleware,
    RemoteSignatureMiddleware,
)

app.add_middleware(RemoteDeadlineMiddleware)
app.add_middleware(RemoteContextMiddleware)
app.add_middleware(RemoteSignatureMiddleware)      # outermost
```

A route reads who signed with `current_caller()` from
`remote_framework.context`, in any framework. The key id is also left where
each framework keeps such things: `request.state.remote_caller` in Starlette
and FastAPI, `request.environ["remote.signed_by"]` in a WSGI app, and
`request.signed_by` in Django. A door or a `contract_router` mounted behind
the signature middleware takes that caller instead of checking the signature a
second time, which would find the nonce already spent and refuse the request
as a replay.

Without the identity headers trusted, the context's user is the key id that
signed, as in a door. To read the user or the tenant from wherever your app
keeps them, subclass `RemoteContextMiddleware` and override `get_user_id`,
`get_tenant` or `get_backend_overrides`.

## gRPC

The same contract over gRPC, with no `protoc` and no generated code: the
messages are built from the contract in memory. Field numbers come from a
committed lock file.

```bash
remote contract lock contracts.inventory:Inventory   # writes inventory.v1.lock.json; commit it
```

```python
from remote_framework.grpc_server import grpc_server, server_credentials

server = grpc_server(
    Inventory, {"Stock": store}, "0.0.0.0:9002",
    credentials=server_credentials("server.pem", "server.key"),
    authenticate=signed(), actions={"Stock": {"reserve": reserve}},
)
server.wait_for_termination()
```

Under the `public` profile a plaintext port is refused. `server_credentials` reads
the files again when they are replaced ([Production](production.md#identity-between-services)), and any
`grpc.ServerCredentials` will do. Every gRPC door
answers the standard `grpc.health.v1.Health/Check`, unauthenticated, for
Kubernetes gRPC probes: with no service name for liveness, and with
`inventory.v1.Inventory` for readiness ([Production](production.md#health-checks)). Without a lock, or with one behind the contract,
neither side starts; `remote contract lock --check` is the CI step.

### Clients in other languages

`remote export --proto` writes the `.proto` they generate their client from. A tool
that asks the server instead, such as `grpcurl` or Postman, needs `reflection=True`:

```python
server = grpc_server(Inventory, {"Stock": store}, "127.0.0.1:9002",
                     anonymous=True, reflection=True)
```

```bash
grpcurl -plaintext localhost:9002 describe inventory.v1.Inventory
grpcurl -plaintext -d '{"pk": "TRN-1"}' localhost:9002 inventory.v1.Inventory/GetStock
```

It is off unless you ask for it, under every profile, because it shows the whole
contract to whoever reaches the port, without authentication: also the actions and
fields that a caller may not use. Calling them still takes what it did. Turn it on
where you develop, and think twice where strangers reach.

An error carries what gRPC's own libraries read, a `google.rpc.Status` in
`grpc-status-details-bin`, beside the metadata that this library's clients read:

| What went wrong | Code | Detail |
|:--|:--|:--|
| A field is refused | `INVALID_ARGUMENT` | `BadRequest`: each field and what is wrong with it. An empty `field` is the request as a whole |
| A [business error](#business-errors) | `FAILED_PRECONDITION`, or as [it says](#business-errors) | `ErrorInfo`: `reason` is its code, `domain` is `inventory.v1`, and `metadata` its values as text |
| Over a [rate limit](production.md#rate-limits) | `RESOURCE_EXHAUSTED` | `RetryInfo`: how long to wait |
| Anything else | its own | none: the code and the message say it all |

An error over gRPC has to fit in 8 KB, which is all that most clients take. Of a batch
with hundreds of records refused, the first ones are named and the rest counted.

### Several replicas

With several replicas, the client shares its calls among the addresses of the
service's name ([Production](production.md#several-replicas-over-grpc)).

## Stores

A store is where a door keeps records: five methods over dicts of contract
field to Python value.

| Store | For |
|:--|:--|
| `MemoryStore(Catalog.Product)` | Tests, prototypes |
| `SQLAlchemyStore(Catalog.Product, table, engine)` | A SQLAlchemy Core table (`sqlalchemy` extra). Checked against the contract when built |
| `AsyncSQLAlchemyStore(Catalog.Product, table, async_engine)` | The same table over an `AsyncEngine`, awaited on the loop (see [Async](#async)) |
| `DjangoStore(Catalog.Product, Product.objects, sources=None)` | A Django model; `serve()` builds it for you |
| your own `Store` subclass | Anything else |

Each takes the `Resource` class or its spec (`contract_of(Catalog).resource("Product")`).

**Django's connections, outside Django.** A `DjangoStore`, or a store or a hook of
yours that uses the ORM, may be behind any door. Django closes a connection that died,
or that is older than `CONN_MAX_AGE`, around each request of its own, and
`grpc_server`, `wsgi_app`, `asgi_app`, FastAPI and Flask do the same around each of
theirs: after the database restarts, the next request opens another. As in Django,
`CONN_MAX_AGE = 0`, its default, opens one for each request. To keep them, set
`CONN_MAX_AGE` to some seconds and `CONN_HEALTH_CHECKS = True`. An app with anything
`async` is the exception: its plain calls go to threads one at a time, and nothing
closes their connections.

Every answer to `list` is a page: `count`, `next`, `next_cursor`, `previous`
and `results`. `next_cursor` says after which record the next page starts, and
goes back as `?cursor=`, with the same filters and ordering; that page's `count`
is `null`. `?offset=` still jumps to any place, but counts records, so one
deleted before that place moves the rest. A list ordered by a `float` has no
cursor, because not every database finds the value equal to the one it
answered, and is read by offset.

A store of your own implements `list(query, limit, offset)` returning
`(records, count)`, `get(pk)`, `create(values)`, `update(pk, values,
expected=None)` and `delete(pk)`, and optionally `check(values, pk=None)` to
report uniqueness problems before a write. `update` with `expected` must write
**only if the record still holds those values**, in one step, and raise
`Conflict` otherwise: that is what keeps two concurrent actions from losing a
write. Read `MemoryStore` and `SQLAlchemyStore` in `remote_framework/` before
writing one, and run [the conformance suite](testing.md) against it.

It is asked for its pages by offset until it says `pages_by_cursor = True`.
Then, when `query.after` is not `None`, `list` answers the records past those
values, one for each name in `query.ordering`, and `None` for the count.

A resource with [`batch=`](calling.md#many-at-once), on itself or on an action, also needs
`write_many(writes)`: every write or none, in one transaction. The stores above
have it. A door refuses to start over one that does not, and `Store.write_many`
says what yours has to do. `get_many(pks)` is worth writing too, or a batch reads
its records one at a time.

Lists and messages live in a JSON column (`sa.JSON`, `models.JSONField`).

### The table, from the contract

`table_for` declares the SQLAlchemy table a store checks for, so the contract
is the one place that says what a record is:

```python
import sqlalchemy as sa
from remote_framework.sqlalchemy_store import SQLAlchemyStore, table_for

metadata = sa.MetaData()
products = table_for(Catalog.Product, metadata, unique=["sku"],
                     types={"price": sa.Numeric(12, 2)})
metadata.create_all(engine)       # or Alembic, autogenerating from this metadata
store = SQLAlchemyStore(Catalog.Product, products, engine)
```

| Field | Column |
|:--|:--|
| `str` | `String(max_length)`, the longest choice of a `Literal`, else `Text` |
| `int`, `float`, `bool`, `date`, `UUID` | `Integer`, `Float`, `Boolean`, `Date`, `Uuid` |
| `Decimal` | `Numeric`; set its digits in `types=`, which MySQL needs |
| `datetime` | `DateTime(timezone=True)` |
| a list or a message | `JSON` |
| the key | the primary key: autoincrement for an `int` the server assigns, `uuid4` for a `UUID` |

A column is NULL only where the contract allows it, and every field a client
may filter or order by is indexed (`index=False` to leave that to you). What
the contract does not say goes in `unique=` and `types=`. The table is named
as the URL names the collection (`products`, or the resource's `path=`), or
`name=`. It is checked as any table given to a store is, so a type that cannot
hold a field fails here, not at the first request.

### What a column cannot hold

A contract that says `int` lets through a number that a four-byte column does
not hold. PostgreSQL refuses it and SQLite may store it, so a suite that runs on
SQLite would not show you the difference. `DjangoStore` and both SQLAlchemy
stores ask before they write, and the caller gets a `400` that names the field:

| Value | Refused |
|:--|:--|
| An integer past its column: over 2,147,483,647 in an `Integer` | By what the database's own column holds: SQLite's take eight bytes |
| A text longer than its column, where the contract gives no `max_length` | Always |
| A decimal with too many digits before the point | Always. Those after it are rounded by the database, except over Django, which refuses them |
| A date-time that falls outside the years 1 to 9999 in UTC | Always |
| A key of a declared foreign key that no record has | Always, when it is one column and its table is in the same `MetaData` |
| The character U+0000 in a text, or in a `jsonb` column | On PostgreSQL, which cannot store it |

A filter or a key past its column is not an error: no record holds it, so
`GET /products/5000000000/` is a `404` and `?stock__lt=5000000000` finds every
record with a stock. A `DELETE` that the database refuses because other records
point at that one is a `409`, `remote_framework.handler.StillReferenced`.

A value your hook or action sets is yours, not the caller's: one that does not
fit is still a `500`.

### A value another record has

A key or a unique value that another record holds is a `400`, also when two
requests send it at once: one is written, and the other hears what it would have
heard a moment later. Nothing of the refused one is stored, nor its
[events](#events-to-your-queue).

| Unique in the table | The caller gets |
|:--|:--|
| One column, or the key | `{"sku": ["a record with this sku already exists"]}` |
| Several columns together | The same under `non_field_errors`, with the names of those the contract has |

`SQLAlchemyStore` and `AsyncSQLAlchemyStore` read it from the table you give them:
its `UniqueConstraint`s, `unique=True`, and unique `Index`es. A rule they cannot ask
about is still the database's `IntegrityError`, a `500`: an index over an expression
or over some of the rows, a constraint checked at the commit (`initially="DEFERRED"`),
and, on a create, one with a column the contract does not have. `DjangoStore` asks
the model, with Django's own message.

A hook that catches the failed write around its `yield` receives `InvalidInput`,
not SQLAlchemy's `IntegrityError`.

## Async

A store's methods, a hook, an action, the idempotency store, `authenticate`
and an undo step may be `async`. `asgi_app()` and `contract_router()` await
them on the event loop, and run anything plain (a `DjangoStore`, a hook that
calls `requests`) in a thread of its own, one call at a time, so it never
stops the loop. An app with nothing `async` is served as before: each request
in one thread.

```python run
import asyncio

from remote_framework import Field, Resource, action, contract_of, service
from remote_framework.handler import AsyncMemoryStore, InvalidInput, ResourceHandler


@service(name="warehouse", version="v1")
class Warehouse:
    class Stock(Resource, operations=["get"]):
        sku: str = Field(pk=True, read_only=False)
        quantity: int = Field(ge=0)

        @action()
        def reserve(self, quantity: int) -> "Warehouse.Stock": ...


async def reserve(record, quantity):
    await asyncio.sleep(0.01)          # another service, awaited
    if record["quantity"] < quantity:
        raise InvalidInput({"quantity": ["not enough stock"]})
    return {"quantity": record["quantity"] - quantity}


stock = contract_of(Warehouse).resource("Stock")
handler = ResourceHandler(stock, AsyncMemoryStore(stock, [{"sku": "A", "quantity": 10}]),
                          actions={"reserve": reserve})


async def one():
    try:
        await handler.aact("A", "reserve", {"quantity": 1})
        return "reserved"
    except InvalidInput:
        return "refused"


async def thirty_at_once():
    return await asyncio.gather(*(one() for _ in range(30)))

outcomes = asyncio.run(thirty_at_once())
assert outcomes.count("reserved") == 10
```

Thirty reservations of ten units, at once on one loop: ten succeed. Each
await is a point where another request runs, and the conditional write
retries the ones that lost the race, as it does across threads.

- **An async store** writes the five methods with `async def` (subclass
  `AsyncStore` to say so); it may mix plain and `async` methods. `unfilled()`,
  if it has one, stays plain. `AsyncMemoryStore` is the one to test with;
  `remote_framework.conformance.AsyncStoreConformance` certifies your own.
- **A SQL database, awaited:** `AsyncSQLAlchemyStore(resource, table,
  engine)` over `create_async_engine(...)`. It needs `sqlalchemy[asyncio]`
  and your async driver (`pip install "sqlalchemy[asyncio]" asyncpg`), and
  answers every query as `SQLAlchemyStore` does. Build the engine and the
  store on the loop that serves them, in the app's lifespan: an async
  driver's pool belongs to the loop that opened it.
- **An async hook** is an `async def` that returns the values, or an async
  generator that yields them, gets the record back (`record = yield values`)
  and compensates in its `except`. Record an undo from it with
  `await aundo_later(...)`; `reconcile()` refuses `async` undo steps, and
  `areconcile()` (and `remote reconcile`) awaits them.
- **The awaitable forms** are `ResourceHandler.alist/aget/acreate/aupdate/
  adelete/aact` and `ContractApp.ahandle(request)`. Each takes `run_sync=`,
  how a plain call reaches a thread (`asyncio.to_thread` by default;
  asgiref's `sync_to_async` for a `DjangoStore`).
- **Doors without a loop refuse to start.** `wsgi_app()`, Flask's
  `contract_blueprint()`, `serve()` and `grpc_server()` raise
  `ConfigurationError` naming the `async` parts; so does
  `ContractApp.handle()`. Serve such an app with `asgi_app()` or
  `contract_router()`.
- A plain generator hook still works under the loop, each step in a thread
  with a copy of the request's context: a context variable it sets in one
  step and resets in another fails there. Use a `with` block that opens and
  closes within one step.

## Actions

An implementation receives the record (a deep copy) and the action's
parameters, already validated, and returns what to change:

```python
def reserve(record, quantity):
    available = record["quantity"] - record["reserved"]
    if available < quantity:
        raise OutOfStock(f"only {available} left", available=available)
    return {"reserved": record["reserved"] + quantity}                # None: no change
```

An action that answers a `Message` returns the message, or `(changes,
message)` when it also changes the record.

**An action never loses a concurrent write.** The changes are written only if
the record is still what the implementation saw; otherwise the read, decide,
write cycle runs again, after a short random wait that grows each time, up
to `REMOTE_MODEL_ACTION_CONFLICT_RETRIES` (20) times and for at most
`REMOTE_MODEL_ACTION_CONFLICT_PATIENCE` (2 seconds), never past the request's
deadline, before a 409. Two reservations of the last unit cannot both
succeed, and fifty orders for one item at once all get through: the losers
of each race no longer collide again at once.
Like a database transaction's body, an implementation may therefore run
more than once: anything it does besides returning the changes must be safe
to repeat.

One with [`batch=`](calling.md#an-action-on-many) is the same function: it is
called for each record of the request, and what they all return is written in one
transaction. If one refuses its record, nothing is written, but what the others
already did somewhere else, such as a call to another service, stays done. Leave
`batch=` out of an action that does.

### Business errors

Raise a [`DomainError`](contracts.md#business-errors) the contract lists for
the action, or, from a hook, for the write. Every door answers it the same,
with its status and

```json
{"detail": "only 3 left", "code": "out_of_stock", "data": {"available": 3}}
```

and over gRPC as `FAILED_PRECONDITION` (`PERMISSION_DENIED` for a 403,
`NOT_FOUND` for a 404 or a 410) with the code and the data as JSON in the
`remote-error` trailing metadata. It is an answer, so it is given once: the
implementation is not run again, and a `Conflict` it raises itself is not
either.

- One the operation does **not** list is a 500, and the log says where to list
  it: a caller cannot handle what the contract never mentioned.
- One **another service** answered, raised by its client inside your hook or
  action, passes on if your operation lists that same class. If not, it is
  answered by its status, as any [failure of that
  service](#another-services-error).
- For a value that is wrong whatever the state of things, raise
  `remote_framework.handler.InvalidInput({"quantity": ["must be even"]})`: a
  400 by field, declared nowhere.

### Actions on the collection

An action on the collection (`@action(on="collection")`) has no record: its
implementation receives only the parameters and returns the message, or
`None`. A message parameter arrives as a mapping, as the record's fields do.

```python
def quote(lines):
    return Quote(total=sum(price(line["product"]) * line["quantity"] for line in lines))
```

An implementation is a Python function, so it can read what it needs -- a
store, another service through its client -- the same way on the fake and on
every door; the contract does not limit what it sees, only what it is given
and what it answers.

## Hooks

A hook runs after the contract has checked a write and before the store:
`create(values)`, `update(record, changes)`, `delete(record)`. It returns the
values to write. A generator hook **compensates**: what follows its `yield`
runs after the write, and receives the exception if the write failed.

```python
from remote_framework import attempt_key

def place_order(values):
    product = catalog.Product.get(values["product"])
    inventory.Stock.reserve(product.sku, quantity=values["quantity"],
                            idempotency_key=attempt_key(f"reserve-{product.sku}"))
    try:
        yield dict(values, total=product.price * values["quantity"])
    except Exception:
        inventory.Stock.release(product.sku, quantity=values["quantity"],
                                idempotency_key=attempt_key(f"release-{product.sku}"))
        raise
```

In a [batch](calling.md#many-at-once), each record goes through the hook, and
every hook reaches its `yield` before anything is written. If one refuses its
record, or the write fails, the hooks before it get the error at their `yield`
and undo their steps, the last one first. What follows the `yield` runs once the
whole batch is written.

### Keys for the steps a hook undoes

A step the hook **undoes** when the write fails takes its key from
`attempt_key(step)`: one key per run of the write, the same if that run
repeats the step after a network error or runs an action again after a
conflict, a new one on the next run. An update whose hook undid its steps
because another write landed first takes them again under new keys. A key derived from the record
(`f"order-{id}-reserve"`) is a trap there. The write fails and the hook
releases the reservation; the caller repeats the write under its
`Idempotency-Key`, the reservation under the old key is answered with the
first, released one, and the order is confirmed with no stock behind it.

A step that is **kept** when the write fails (a refund that already went
out) takes `request_key(step)` instead, since its repeat must find it done:
derived from the request's `Idempotency-Key` and its caller, it is the same
when the client repeats the request, and new for another request. It is a
digest; the client's key never appears in it. A request without a key cannot
be told from a new one, so there it is the attempt's own key. Both raise
`RuntimeError` outside a hook or an action.

The code after the `yield` runs with a budget of its own,
`REMOTE_MODEL_COMPENSATION_GRACE` seconds (5), instead of what was left of the
request's deadline: a write that failed because the deadline ran out would
otherwise have no time left to undo anything, and the reservation would stay
held. Code that undoes a step outside a generator hook gets the same budget
from `with remote_framework.compensating(): ...`.

### What the hook knows of the write

A generator hook gets the record as the store wrote it back from its
`yield`, with the id the store gave it:

```python
from remote_framework import request_key

def place_order(values):
    charge = payments.Charge.create(amount=values["total"],
                                    reference=request_key(),
                                    idempotency_key=request_key("charge"))
    order = yield dict(values, charge=charge.id)
    payments.Charge.describe(charge.id, f"order {order['id']}")
```

`request_key()` names the order before it has an id: a charge whose order
was never written can be found by it, and a repeat of the request finds the
same charge.

### Writes that go with the record

What has to be written with the record or not at all -- the event of an
outbox, a line in a ledger -- goes inside the store's own transaction with
`with_the_write(step)`. The store runs `step(record, connection)` after its
write and before it commits; if the step raises, neither is written.

```python
from remote_framework import with_the_write

def place_order(values):
    def event(order, connection):
        connection.execute(outbox.insert().values(kind="order-placed",
                                                  order=order["id"]))
    with_the_write(event)
    return values
```

- **The connection** is the store's: a SQLAlchemy `Connection` for
  `SQLAlchemyStore`, Django's for `DjangoStore`, where the ORM is in the same
  transaction anyway, `None` for `MemoryStore`. `AsyncSQLAlchemyStore` gives
  an `async def` step its `AsyncConnection` and awaits it, and a plain step a
  `Connection` on the same transaction, so the step above runs there
  unchanged. A plain step that returns a coroutine is refused, and the write
  with it. `None` is also what a test with [`fake()`](testing.md) gives, so a step
  that a test runs starts with `if connection is None: return`.
- **The record** is the one written; for a delete, the one removed.
- **Ask before the write:** in a hook, before it returns or yields the
  values; in an action, before it returns. Called after the write, it raises
  `RuntimeError`.
- **On a conflict** an action runs again, and asks again; the steps of the run
  that lost never run.
- **A store of your own** runs them by setting
  `runs_steps_with_the_write = True` and calling
  `remote_framework.handler.take_steps()` inside its transaction. A store that
  does not is refused the write, with a `ConfigurationError`, rather than
  write the record without its event.

### Events to your queue

An event written with the record still has to reach the queue. The outbox has
the two halves: a table in the service's own database, and a relay that takes
what is in it to a queue of yours.

```python run
import sqlalchemy as sa

from remote_framework import DomainEvent, Field, Resource, service
from remote_framework.outbox import SQLAlchemyOutbox, outbox_table

@service(name="orders", version="v1")
class Orders:
    class Order(Resource, operations=["get", "create"]):
        id: int = Field(pk=True)
        ref: str = Field(max_length=20)

    class OrderPlaced(DomainEvent):
        order: int = Field(ref="Order")

engine = sa.create_engine("sqlite://", poolclass=sa.StaticPool)
metadata = sa.MetaData()
queue = []                                   # yours: Redis, RabbitMQ, SQS, Celery...

def publish(event):
    queue.append(event.to_json())            # redis.lpush("shop:events", event.to_json())

outbox = SQLAlchemyOutbox(outbox_table(metadata), engine, send=publish)

def place_order(values):                     # a hook of create
    outbox.add(lambda order: Orders.OrderPlaced(order=order["id"]))
    return values
```

`add()` is `with_the_write()` with a table made for it: the event is stored
with the record, or neither is. It takes an event the
[contract declares](contracts.md#events), or a function of the record that gives
one. The user, the tenant, the correlation id and the trace of the request go
with it. An event that breaks its contract is a `ValueError` that names the
field, and the record is not written either.

An event can also be only a name and a dictionary,
`outbox.add("order-placed", lambda order: {"order": order["id"]})`. Nothing
checks that one, and `contract diff` cannot see it change.

Then run the relay beside the service, as one more process:

```bash
remote relay orders.events:outbox --config remote.toml --env      # until SIGTERM
remote relay orders.events:outbox --once                          # from cron; exits 1 if one failed
```

In Django, the table is a model of yours, with its migrations:

```python
# orders/models.py
from remote_framework.django.outbox import OutboxEvent

class OrderEvent(OutboxEvent):
    pass

# orders/events.py
from remote_framework.django.outbox import DjangoOutbox

outbox = DjangoOutbox(OrderEvent, send=publish)
# remote relay orders.events:outbox --settings orders.settings
```

`add()` belongs to a hook or an action. An event of a write of your own, in a
view, a command or the service layer you had before any contract, is written with
`write()`, inside the transaction of that write:

```python
from django.db import transaction
from remote_framework.outbox import Event

with transaction.atomic():
    order.save()
    outbox.write(Event.now(Orders.OrderPlaced(order=order.pk)))
```

`SQLAlchemyOutbox` takes the connection of the transaction too:
`outbox.write(event, connection)`. The relay sends both kinds alike.

What it guarantees, and what it does not:

- **`send` returns when the queue has the event, not before.** The row is
  deleted then. A client that sends in the background has to be waited for:
  `producer.send(...).get()` in Kafka, not `producer.send(...)`.
  Give that client a timeout: the rows of a batch stay locked while they are
  sent.
- **At least once.** A relay that dies after sending and before committing
  sends again what it had sent of its batch. `event.id` is the same both
  times, and whoever receives it [applies it once](#receive-each-event-once).
- **Nothing is given up.** If the queue is down the events wait in the table.
  One that cannot be sent is put off, for up to an hour, and the rest go on; each
  try is logged as an error. Deleting it is your decision.
- **No promise of order.** They leave the oldest first, but one that failed
  arrives later, and two relays take turns. Whoever receives an event asks
  the service for the record as it is now.
- **Several relays** share the rows with `FOR UPDATE SKIP LOCKED`
  (PostgreSQL, MySQL 8, MariaDB 10.6). On SQLite, run one.

On the other side of the queue, `read()` gives the event as its class, with its
types. The worker restores the request's context, so its calls keep the user, the
correlation id and the trace:

```python
from remote_framework.concurrency import restore
from remote_framework.outbox import Event

def receive(raw):
    event = Event.from_json(raw)
    with restore(event.context):
        match event.read(Orders):
            case Orders.OrderPlaced() as placed:
                notify(placed.order)
            case None:                       # no event of this contract, or a newer one
                pass
```

- **What it checks** is what the class promises: the types, and the nulls. A
  limit or a choice that changed in the other service is no reason to lose the
  event, and a field it does not bring is read with its default.
- **`ValueError`** is an event that is not what the contract says. Reading it
  again will not help: send it where your broker puts those (a dead letter).
- **Restore the context only from a queue that nobody but your services writes
  to**, because the user it names is believed.
- **In a test** with `fake()`, the events are in `outbox.in_memory`, and none is
  sent: `outbox.in_memory[0].read(Orders) == Orders.OrderPlaced(order=1)`. To test
  a consumer, `Event.now(Orders.OrderPlaced(order=1)).to_json()` is what the queue
  would bring it.

What travels, for an event of a contract, is a
[CloudEvent](https://cloudevents.io) 1.0 in JSON, so a consumer in another
language reads it with the library it has:

```json
{
  "specversion": "1.0",
  "id": "5f0c3c1e-6f0a-4f0e-9d55-0d3e3a4b7c11",
  "source": "/orders",
  "type": "orders.v1.OrderPlaced",
  "time": "2027-01-01T12:00:00+00:00",
  "datacontenttype": "application/json",
  "authtype": "app_user", "authid": "7", "tenantid": "acme",
  "correlationid": "8c1d", "traceparent": "00-...-01",
  "data": {"order": 42}
}
```

Its media type, for a broker that keeps one, is `application/cloudevents+json`.
The user is there by its id: brokers may log these attributes, so an id that is
an e-mail address is better kept out of `user_id`. An event that is only a name
travels as before, `{"id", "type", "created", "data", "context"}`, and
`from_json()` reads both. So declaring one you already send changes its JSON:
give it `type="order-placed"`, and let whoever reads that JSON by hand know first.

**It is not a queue.** Who subscribes, retries there and dead letters are your
broker's.

### Receive each event once

The relay can send an event twice, and so can any broker. A list of the ids seen
does not solve it: written before the work, a crash loses the event, and written
after it, a crash repeats it. An inbox writes that the event was handled in the
same transaction as what the handler did with it:

```python run
import sqlalchemy as sa

from remote_framework import DomainEvent, Field, Resource, service
from remote_framework.inbox import SQLAlchemyInbox, inbox_table
from remote_framework.outbox import Event

@service(name="orders", version="v1")                    # the contract of the other service
class Orders:
    class Order(Resource):
        id: int = Field(pk=True)

    class OrderPlaced(DomainEvent):
        order: int = Field(ref="Order")

engine = sa.create_engine("sqlite://", poolclass=sa.StaticPool)
metadata = sa.MetaData()
invoices = sa.Table("invoices", metadata, sa.Column("id", sa.Integer, primary_key=True),
                    sa.Column("order", sa.Integer))
inbox = SQLAlchemyInbox(inbox_table(metadata), engine)
metadata.create_all(engine)

def bill(event, connection):                             # everything in one transaction
    placed = event.read(Orders)
    if placed is not None:
        connection.execute(invoices.insert().values(order=placed.order))

def receive(raw):                                        # for each message of your queue
    return inbox.once("bill-order", Event.from_json(raw), bill)

raw = Event.now(Orders.OrderPlaced(order=7)).to_json()
assert receive(raw) is True                              # done, and stored
assert receive(raw) is False                             # it had been done, and nothing ran
```

In Django, the table is a model of yours, and the ORM is in the transaction by
itself:

```python
# billing/models.py
from remote_framework.django.inbox import InboxEvent

class HandledEvent(InboxEvent):
    pass

# billing/events.py
from remote_framework.django.inbox import DjangoInbox

inbox = DjangoInbox(HandledEvent)

def bill(event, connection):
    Invoice.objects.create(order=event.read(Orders).order)
```

Acknowledge the message when `once()` returns, whatever it returns, and not
before.

- **The name**, `"bill-order"`, says what is done once. Two things done with one
  event have two names, each in a transaction of its own. Keep the name when the
  function changes its own.
- **If the handler fails,** nothing is stored and its error goes on. The queue
  brings the event again, and it is handled then. One that always fails is your
  broker's to put aside (a dead letter).
- **Two workers with the same event:** the second waits for the first. If the
  first finishes, the second gets `False`; if it fails, the second does it. On
  SQLite it waits as long as the connection's `timeout`, and then fails.
- **An event of its own** goes with what it wrote:
  `outbox.write(Event.now(Billing.InvoiceMade(order=7)), connection)`.
- **A handler that swallows a database error** is a `RuntimeError` or the
  database's own error, and never done: PostgreSQL undoes that transaction at its
  commit without saying so. Put what may fail in a savepoint.
- **On an event loop,** `await asyncio.to_thread(inbox.once, ...)`, with a plain
  `Engine`.

**What it does not cover** is what the handler does outside that connection. A call
to another service, an e-mail or a file happens again if the handler fails after
it. Give the call a key made of the event, and a service of this library does its
part once too:

```python
def bill(event, connection):
    placed = event.read(Orders)
    payments.Charge.create(order=placed.order, idempotency_key=f"bill-{event.id}")
    connection.execute(invoices.insert().values(order=placed.order))
```

A `SQLAlchemyStore` opens its own transaction, so a record written through one is
also outside. Write to the table with the connection.

The table grows by one short row for each event. Clear it on a schedule:

```python
inbox.forget(older_than=datetime.timedelta(days=30))     # how many it deleted
```

An event that comes after it was forgotten is handled again. Keep them for longer
than your queue keeps a message, and than somebody takes to send the dead letters
again.

### Undos that outlive the process

An undo written after the `yield` lives in the process running it: if the
process dies between two steps, or the undo fails because the other service
is down, the reservation stays held. `undo_later` records the undo, as data,
**before** the step it undoes, and `remote reconcile` runs what was left:

```python
from remote_framework import attempt_key
from remote_framework.saga import undo_step, undo_later

@undo_step("release-stock",
           still_needed=lambda order, **_: not Order.objects.filter(ref=order).exists())
def release_stock(order, sku, quantity, key):
    inventory.Stock.release(sku, quantity=quantity, idempotency_key=key)

def place_order(values):
    undo_later("release-stock", order=values["ref"], sku=values["sku"],
               quantity=values["quantity"], key=attempt_key("release"))
    inventory.Stock.reserve(values["sku"], quantity=values["quantity"],
                            idempotency_key=attempt_key("reserve"))
    yield values
```

- **The write is committed:** the records are forgotten.
- **The hook or the write fails:** after the hook's own `except`, if it has
  one, the recorded undos run, last first, with the same budget as the code
  after the `yield`. Each one that succeeds is forgotten; one that fails stays
  recorded, and the request still answers the write's own failure.
- **The process dies, or an undo failed:** the record waits in the journal.
  `remote reconcile`, run on a schedule, runs each record older than
  `REMOTE_MODEL_UNDO_AFTER` seconds (300), but only after `still_needed`,
  called with the same arguments, says so. The process may have died after
  committing the write and before forgetting its records; releasing the stock
  of an order that exists would sell what is not there.

Because the undo is recorded before the step, it can run for a step that
never happened: it must be safe then, as a release of nothing is. Give it a
key, as above, so that two runs of it (the request's and reconcile's) release
once. Do not also undo the same step by hand after the `yield`.

`undo_later` refuses at once, before the step, a name no `@undo_step`
registers and arguments that are not JSON; outside a hook it raises
`RuntimeError`. The journal is `REMOTE_MODEL_UNDO_JOURNAL`: the default keeps
records in the process, which covers an undo that failed but not a process
that died; `remote_framework.redis.RedisUndoJournal` covers both
([Production](production.md#undos-left-behind)).

Another service's error escaping a hook or an action is answered for you
([Another service's error](#another-services-error)).

## Authentication

A door does not start until it knows how to authenticate:

- `authenticate=signed()` verifies request signatures against
  `REMOTE_MODEL_SIGNING_KEYS` (`{key_id: secret}`), or
  `signed({"shop": secret})` explicitly. The key id that signed becomes the
  caller's identity, and scopes idempotency keys.
- In FastAPI, `Depends(remote_framework.fastapi.signed())` does the same.
- `authenticate=bearer(issuer=..., audience=..., jwks_url=...)`, from
  `remote_framework.bearer`, verifies a bearer token from an identity
  provider: where users call in, the gateway. See below.
- `anonymous=True` serves without authentication. Only behind something that
  authenticates for you.

Signatures carry a timestamp and a nonce. Behind several workers or replicas,
name a shared nonce store ([Production](production.md#shared-stores)).

What a door authenticated is the **caller** a contract's `callers=` is checked
against ([Who may call](contracts.md#who-may-call)):

| Door | The caller |
|:--|:--|
| `wsgi_app`, `asgi_app`, `grpc_server` | What `authenticate` returned, if it is a string: the key id, with `signed()`; the token's subject, with `bearer()` |
| `wsgi_app`, `asgi_app` behind `RemoteSignatureMiddleware` | The key id the middleware verified ([Your own routes](#your-own-routes-the-middlewares)) |
| `contract_router` (FastAPI) | `request.state.remote_caller`, which `signed()` and the ASGI `RemoteSignatureMiddleware` set; a dependency of your own can set it too |
| `serve()` (Django) | The key id `RemoteSignatureMiddleware` verified, else the pk of the user DRF authenticated |
| `fake()` | `caller=`, or `served.calling_as(...)` ([Testing](testing.md#what-a-fake-gives-you)) |

An `authenticate` of your own returns the identity as a string -- a SPIFFE ID
from the peer certificate, a token's subject. Anything else (`True`) admits
the request without naming a caller, and a resource with `callers=` refuses
it. `REMOTE_MODEL_TRUST_IDENTITY_HEADERS` makes a gateway's `X-User-Id` the
request's user, never its caller.

### Each user their own records

`callers=` says which service may call. Which user a record belongs to is said
where the resource is served, with `scopes=`: the field that holds the owner,
and a function that answers whose records this request may see.

```python
from remote_framework.context import current_context

app = asgi_app(Orders, stores, authenticate=signed(),
               scopes={"Order": {"customer": lambda: current_context().user_id}})
```

A record outside the scope does not exist for the request:

| Operation | What happens |
|:--|:--|
| `list`, and its count | They leave it out |
| `get`, `update`, `delete`, an action on it | The `404` of a key no record has, before a hook or an action runs |
| `create` | The new record is the request's own. Another owner in the body is a `400` |
| `update` | It cannot give the record to somebody else: a `400` |

The function takes no arguments, runs on every request, and may be `async` in
a door with an event loop. It answers one of these:

| Answer | Meaning |
|:--|:--|
| A value | Records whose field has it. Text, as a user id is, is read by the field's type |
| A list | Records whose field has any of them. An empty one shows none |
| `ANY_VALUE`, from `remote_framework.scopes` | No limit: an administrator, a nightly job |
| `None`, or what is not a value of the field | A `403`, and a warning in the log. A request that carries no user never sees every record |

```python
def whose():
    if current_caller() == "backoffice":
        return ANY_VALUE
    return current_context().user_id
```

- The field has to be in the contract. It can be `read_only`, and then a
  create takes it from the scope alone.
- It can be one [read from another table](#a-field-from-another-table-or-under-another-name),
  such as the customer of the order of a line, in a resource that only reads. A door
  refuses to start if a create, or an update of the reference, could put the record under
  somebody else's.
- With several fields, a record has to pass all of them: a tenant and a user.
- An action on the collection has no record to check. Read
  `current_context()` in it.
- Behind a gateway, `user_id` is the user only if this service believes the
  gateway: `REMOTE_MODEL_TRUST_IDENTITY_HEADERS = ["gateway"]`
  ([The end user, across a hop](production.md#identity-between-services)).
  Without it `user_id` is the gateway's own name.
- A hook and an action are your code: what they write is not checked.

### Users' tokens, at the edge

Between services, signatures. Where a user calls in -- the gateway a browser
or an app reaches -- the request carries a token from your identity provider
(Keycloak, Auth0, Cognito, Entra ID), and `bearer()` checks it:

```python
# pip install "remote-framework[jwt]"
from remote_framework.bearer import bearer

users = bearer(issuer="https://idp.example/realms/shop",
               audience="shop-gateway",
               jwks_url="https://idp.example/realms/shop/protocol/openid-connect/certs")

app = asgi_app(Gateway, stores, authenticate=users)
```

In FastAPI, `Depends(remote_framework.fastapi.bearer(...))`; in Flask,
`before_request(remote_framework.flask.bearer(...))`, with the same
arguments. Each leaves the caller in `request.state.remote_caller` or
`g.remote_caller`.

| What it checks | How |
|:--|:--|
| The signature | With the provider's keys, fetched from `jwks_url` and cached for `cache_ttl` (300 s). A key id it does not have fetches them again, at most once per `min_refresh` (30 s) |
| The algorithm | One of `algorithms` (RS256, ES256), whatever the token says. `none` is refused, and HS256 cannot be listed beside a key set |
| `exp`, `iss`, `aud` | Required, not checked only when present, with `leeway` (30 s) for clock skew |
| The caller | The token's `sub`, or the claim `subject=` names, as a `Principal`: a string with the token's `claims` |

A missing or bad token is a 401 with `WWW-Authenticate: Bearer error=...`.
A provider whose keys cannot be fetched, and none in hand, is a 503 marked
`X-Remote-Dependency: failed`, not a 401 that tells a good client to throw
its token away; keys already fetched keep working while it is down.

`secret=` in place of `jwks_url=` checks HS256 tokens signed with a shared
secret, for a provider that has no key set. A hook reads the claims from the
caller: `current_caller().claims["roles"]`.

## Idempotency

Every door keeps the answer to a `create` or an action sent with an
`Idempotency-Key`, and answers a repeat with it instead of running it again.
The key is scoped by resource, operation, record and caller, and tied to the
request body: the same key with a different body is refused (422). The default
store is per process; behind several workers pass a shared one
(`idempotency=DjangoCacheIdempotencyStore(...)`).

A repeat that arrives while the first request is still running -- a client
that timed out and retried -- **waits** for its answer, up to the repeat's own
deadline and `REMOTE_MODEL_IDEMPOTENCY_WAIT` (10 seconds). If the first fails
meanwhile, the repeat runs. If it is still running when the wait ends, the
answer is `409` with `Retry-After: 1`, and the generated client asks again
within its retry budget: a `409` with `Retry-After` is never a conflict.

What ties a key to its body is kept beside the answer. Set
`REMOTE_MODEL_IDEMPOTENCY_SECRET` (the same on every worker) and it is an
HMAC under that secret; without it, a plain SHA-256 of the body, which
whoever reads a shared store can test guesses against. So without the secret
a request whose body carries a `write_only` field -- a password to
`authenticate` -- is served but not remembered, and its repeat runs again;
the log and `remote doctor` say so. Set the secret before the first keyed
request: a repeat of a request kept before it was set is refused as
another body (422). Answers never hold a write-only field.

### Another service's error

When a service this one calls fails inside a hook or an action, the caller
gets `remote_framework.handler.DependencyFailed` or the error's own status:

| The other service | This request answers |
|:--|:--|
| 400, errors by field | 400, the same errors by field |
| A [business error](#business-errors) this operation lists too | The same error |
| 409 | 409, retry it |
| Down, cut by the breaker, or a 503 of its own | 503, with `Retry-After` when it is known |
| 429: this service went over its [rate limit](production.md#rate-limits) there | 503, with its `Retry-After`. Not a 429, since the caller did not go over anything |
| Out of time | 504 |
| Anything else (refused this service's credentials, a 404 the hook did not handle) | 502 |

The answer is in this service's own words. What the other service said goes
to this service's log, with the request's correlation id, and never into the
answer: passed on hop by hop, it showed the public API every service behind
it. Errors by field are the exception, since they name what the caller sent.
Raise `DependencyFailed(503, "...")` yourself for a dependency the framework
does not call for you.

A 5xx that a dependency caused carries `X-Remote-Dependency: failed`
(`x-remote-dependency` trailing metadata over gRPC), and so does a 503 from
a shared store that is down. The breaker of a service calling this one does
not count it: this service is up, and opening the circuit to it would cut
the requests that do not touch the dependency too. A 5xx of this service's
own counts as before. `install_error_handlers(app)` marks the same answers
in your own FastAPI and Flask routes ([Calling](calling.md#errors)).

## Health

Every HTTP door answers `GET <mount>/_health` without authentication (`200`
and `{"status": "ok"}`), for a liveness probe, and `GET <mount>/_ready`, for a
readiness probe: `200` when the service's stores answer, `503` naming the
ones that do not ([Production](production.md#health-checks)). gRPC doors
answer both through `grpc.health.v1.Health/Check`, by the service name it is asked
for. `RemoteSignatureMiddleware`, in any framework,
runs before the door: give it prefixes that leave these two paths out, as
[Django](#django) does.

A request body over
`REMOTE_MODEL_MAX_BODY_SIZE` (1 MiB) is answered `413` before it is read
([Production](production.md#request-size)).
