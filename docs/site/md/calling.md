# Calling a service

Four ways to call a service, all from the same contract:

| | Use it when | Framework |
|:--|:--|:--|
| `client(Catalog)` | Any Python process: a FastAPI, Flask or Django service, a worker, a script | none |
| `client(Catalog, asynchronous=True)` | Async code: FastAPI, Starlette, any asyncio program | none |
| `class Product(RemoteModel, contract=Catalog.Product)` | Any Python process that wants records that save themselves | none |
| The same, with `RemoteModel` from `remote_framework.django` | The calling service is a Django project and wants a model: forms, the admin | Django (`django` extra) |

The client is the way to call a service; the Django model is an adapter on
top of it for Django's own idioms. In FastAPI, `Depends(remote_client(Catalog))`
hands a route its client; in Flask, `remote_client(Catalog)` from
`remote_framework.flask` gives a view the app's client.

All four check a query, a write and an action's parameters against the
contract **before** sending, and go through the same policy: retries,
deadline, breaker, signing, TLS.

## Configure where the service is

Each service you call gets a section in `REMOTE_SERVICES`, keyed by the
contract's `name`. In Django it goes in `settings.py`; elsewhere, call
`configure()` once at startup.

```python
from remote_framework import configure
from remote_framework.secret import EnvSecret

configure(
    REMOTE_MODEL_SECURITY_PROFILE="internal",
    REMOTE_SERVICES={
        "catalog": {"url": "http://catalog.internal/api",
                    "signing_key": EnvSecret("SHOP_TO_CATALOG_KEY"),
                    "signing_key_id": "shop"},
        "inventory": {"url": "grpcs://inventory.internal:9002",
                      "signing_key": EnvSecret("SHOP_TO_INVENTORY_KEY"),
                      "signing_key_id": "shop"},
    },
)
```

A section's keys are the [settings](reference.md#settings) in lower case
without the `REMOTE_MODEL_` prefix, plus `url` and `profile`; what a section
leaves out comes from the global settings. A misspelt key is an error, not a
silent fallback. `configure(from_env=True)` reads every setting from an
environment variable of the same name.

The same settings can live in a file, which is what most services without
Django want: `remote.toml`, or `[tool.remote_framework]` in `pyproject.toml`.

```toml
# remote.toml
REMOTE_MODEL_SECURITY_PROFILE = "internal"

[REMOTE_SERVICES.catalog]
url = "https://catalog.internal/api"
signing_key = { env = "SHOP_TO_CATALOG_KEY" }   # a reference, never the key
signing_key_id = "shop"
```

```python
from remote_framework import configure
from remote_framework.config import FileSource

configure(FileSource("remote.toml"), from_env=True)
```

Later sources win: the file, then the environment, then keyword arguments.
A setting is replaced whole, so a `REMOTE_SERVICES` in the environment, as
JSON, replaces the file's. To change one key of one destination, and keep
the rest, name it in the variable: `REMOTE_SERVICES__CATALOG__URL=https://catalog.prod/api`
moves `catalog` and leaves its key, its timeouts and every other destination
as the file has them. The name is matched without regard to case, with `_`
for `-` (`ORDER_API` for `order-api`); a destination the file does not have,
or a key no section takes, refuses to start. Where a secret goes, `{ env = "NAME" }` and
`{ file = "/path" }` are references, read the way `EnvSecret` and
`FileSecret` are. TOML needs Python 3.11, or the `toml` extra before it.
`remote doctor --config remote.toml --env` audits exactly what this reads.

In Django, `configure()` refuses, because Django's settings are read first.
Load the same file into `settings.py` instead, where the settings would be
written:

```python
# settings.py
from remote_framework.django import load_settings

load_settings("remote.toml", globals(), from_env=True)
```

It takes one path or a list (later files win), reads the environment last
with `from_env=True`, `REMOTE_SERVICES__<NAME>__<KEY>` included, and checks
every name before setting any. Lines below the call win over it.

**The URL picks the transport**: `http://` or `https://` is HTTP, `grpc://`
or `grpcs://` is gRPC. Nothing else in your code changes; gRPC needs the
`grpc` extra and the contract's committed lock file.

## The generated client

```python
from decimal import Decimal
from remote_framework import client

catalog = client(Catalog)

product = catalog.Product.get(7)
product.price                                    # Decimal('9.99'): the contract's type
product.as_dict()                                # {'id': 7, 'name': ..., 'price': ...}

catalog.Product.objects.filter(price__lt=Decimal("10"), stock__gt=0).order_by("price")[:20]
catalog.Product.objects.exclude(status="retired").count()
catalog.Product.objects.search("steel hammer")   # over the searchable fields
catalog.Product.objects.filter(name__icontains="drill").first()

created = catalog.Product.create(name="Drill", price=Decimal("49.00"))
catalog.Product.update(created.id, price=Decimal("45.00"))
catalog.Product.delete(created.id)

catalog.Product.objects.bulk_create([{"name": "Nut", "price": Decimal("1")}, ...])
catalog.Product.objects.in_bulk([7, 9])          # {7: ..., 9: ...}, without those that do not exist

catalog.ping()                                   # the service's health route, through the policy
```

Where the contract declares an `Enum`, a filter, a key and a write take its
member or its value: `filter(status=Status.ACTIVE)` is `filter(status="active")`.
What comes back is the value.

Iterating a query follows the server's pages until the answer is whole, and
keeps every record. For a list too long to hold, `iterator()` reads a page when
you reach it and keeps none:

```python
for product in catalog.Product.objects.order_by("price").iterator(chunk_size=200):
    ...
```

It is `aiterator()` over an asynchronous client. Each page after the first
starts after the last record of the one before (the server's `next_cursor`), so
a record that others delete or create meanwhile makes you skip or repeat no
other. A record whose own ordering field changes while you read may still move
past you: order by a field that does not change, such as the key, when every
record counts. The first page carries the total and the rest do not, so a long
list is counted once.

A filter, an ordering or an
operation the contract does not declare raises `InvalidFilter` and sends nothing.
For a filter that is when the query runs (`.count()`, `list(...)`, a `for`), not on
the line that builds it. A value it rules out in a write, or a name it does not have, raises
`RemoteValidationError` with `status_code=None`.

A key can be any text, and one that comes from a user can go in as it is: the
client encodes it, so it says which record and never where the request goes.
The exception is a key with a `/` in it, which is only served over gRPC. An
HTTP server decodes the path before it routes, so the record is a
`RemoteNotFound`, even if it exists.

### Many at once

`batch=500` on a resource lets one request write that many of its records:

```python
class Product(Resource, operations=["list", "get", "create", "update", "delete"], batch=500):
    ...
```

```python
products = catalog.Product.objects
products.bulk_create(rows, idempotency_key="import-42")      # the records, in order
products.bulk_update(changed, ["price", "stock"])            # how many were written
products.filter(status="retired").update(stock=0)            # how many
products.filter(status="retired").delete()                   # how many
```

`rows` and `changed` are dicts or records. Every record is checked against the
contract before the first is sent, and the list is cut into requests of at most
`batch` records (or `batch_size=`) that fit in a body.

**Each request is written whole or not at all.** One record refused, by the
contract, a hook, a unique column or a business error, and none of that request
stands. The error names it, counting from 0 in its request:
`{"record 3: price": [...]}`. The requests before it stay written.

With an `idempotency_key`, call `bulk_create()` again after a failure with the
same records and `batch_size`, and only what was left is created. Cut in other
places, the repeat is refused instead of creating a record twice.

An update or a delete counts the records it wrote. A key no record has, or one
of a record [the caller may not see](serving.md#each-user-their-own-records),
is left out of the count and is no error. `.update()` and `.delete()` on a
queryset read its records first and then write by key. They check nothing in
between: for a change that depends on what you read, use
[`if_unchanged`](#two-that-write-at-once).

A resource without `batch=` takes the same calls and sends one request per
record. Each has an awaited form: `abulk_create()`, `abulk_update()`,
`aupdate()` and `adelete()`. `in_bulk()` needs the key to be
`filterable=["in"]` in the contract.

### An action on many

`batch=` on an [action](#actions) does the same for it. An order of twenty lines
reserves its stock in one request, and takes all of it or none:

```python
@action(batch=50, errors=[OutOfStock])
def reserve(self, quantity: int) -> "Inventory.Stock": ...
```

```python
inventory.Stock.bulk_reserve([          # what reserve() answers for each, in order
    {"sku": "TRN-1", "quantity": 2},
    {"sku": "BUL-8", "quantity": 1},
])
```

Each item is a dict with the record's key and the action's parameters. The rules
are those of any batch, with two of its own:

- **A key no record has is a `RemoteNotFound`**, and nothing is written. The same
  goes for a record the caller may not see.
- **Each record goes once in a request.** Add up two lines of the same product
  first: `reserve` decides on the record as it was read, and the second would not
  see what the first took.

`bulk_act("reserve", items)` is the same call with the action's name as a value,
on the resource and on `objects`, and `abulk_reserve()` and `abulk_act()` are the
awaited ones. An action that answers nothing answers `None`. Without `batch=`,
each record is a request, and an error leaves the ones before it done.

### Reads that are good for a while

Categories change once a month, and a page asks for them on every request. A
service says in its contract for how long an answer is as good as a new one:

```python
class Category(Resource, operations=["list", "get"], cache=60):      # seconds
    ...
```

The client then answers a repeated `get()` or list from what it read, with no
request, until that time has passed. The calls do not change:

```python
catalog.Category.get(3)                        # asks
catalog.Category.get(3)                        # does not
catalog.Category.objects.fresh().get(pk=3)     # asks, and keeps the new answer
```

- **Whose it is:** an answer goes only to a request that would have been the same
  one, with the same user, tenant, context headers and credential. Two users never
  share one, even when the record is the same for both.
- **After a write:** any write or action through the same client drops all it
  kept, so you read what you wrote. What others write you see when the time
  passes.
- **What always asks:** `fresh()`, `refresh()` on a record, `iterator()`, and
  `.update()` and `.delete()` on a queryset, to find their records.
- **While the service is down**, an answer that is still good is still given.
  Errors are never kept.
- **Room:** each client keeps up to `REMOTE_MODEL_READ_CACHE_SIZE` bytes (16 MiB)
  in its process, and drops the least used first. `0` keeps nothing.

Build the client once and keep it: each has its own answers. Give `cache=` to what
is read much more than it changes, never to a stock or a balance. For a decision
that depends on what you read, use [`if_unchanged`](#two-that-write-at-once): one
based on an old answer is refused.

### Records of another service

An order holds the key of its product, and the catalog has the product. Asked
for one by one, a list of a hundred orders is a hundred requests more.
`with_related()` collects the keys and asks for the products at once:

```python
shop, catalog = client(Shop), client(Catalog)

for order in shop.Order.objects.filter(customer=7).with_related(product=catalog.Product):
    order.product                       # 42: the key, as always
    order.related["product"].name       # the product, or None if there is none
```

The name is a field with `ref=` in the contract, and the value is what it refers
to, of this service or another: a resource of a client, a `RemoteModel`, or a
queryset of either. A queryset may have filters, and relations of its own:

```python
catalog.Product.objects.with_related(category=catalog.Category)
```

A key inside a message is reached with `__`. When there is a list on the way,
one record holds several keys, so `related` gives their records by key:

```python
for order in shop.Order.objects.with_related(lines__product=catalog.Product):
    products = order.related["lines__product"]
    for line in order.lines:
        products[line.product].name     # .get(line.product) if it may be gone
```

- **How many requests:** one for every hundred different keys, and two fields
  of the same resource share it. `iterator()` asks once per page.
- **Who sees what:** each service answers for the caller and the user of the
  call, as if you had asked it yourself. A record they may not see is missing.
- **When the other service fails**, the query fails with its error. Leave
  `with_related()` out to list without it.
- **What the other contract needs:** `list` among its operations, and a key
  with `filterable=["exact", "in"]`. Without them it is refused before any
  request, rather than sent one by one.

A resource with [`cache=`](#reads-that-are-good-for-a-while) asks only for what it
has not read.

It works the same over HTTP and gRPC, and with `async for` when both clients are
asynchronous. For rows of your own database, which have no contract, ask with
`in_bulk()`: `catalog.Product.objects.in_bulk({row.product for row in rows})`.

### From a terminal

A service that checks signatures answers 401 to `curl`. `remote call` makes one
call through the same client, signed with the keys of the configuration you name:

```bash
remote call contracts.catalog:Catalog --config remote.toml                      # is it up?
remote call contracts.catalog:Catalog Product get 7 --config remote.toml
remote call contracts.catalog:Catalog Product list price__lt=10 ordering=-price limit=5 --env
remote call contracts.catalog:Catalog Product update 7 price=9.99 brand:=null --env
remote call contracts.inventory:Inventory Stock reserve TRN-1 quantity=2 --settings shop.settings
```

`NAME=VALUE` is read by the field's type, and `NAME:=JSON` is for a null, a
message or a list of them. The answer is JSON on standard output, so it can be
piped to `jq`; anything else goes to standard error. It exits 1 when the service
refused or was not reached, and 2 when nothing was sent. A write is a real
write, on the service the configuration points at. `--url` calls another address
with the same keys.

### With types, for the editor and mypy

`client(Catalog)` answers any name, so a type checker cannot tell a
mistyped one. Write the contract's typed client once, commit it, and pass it
instead:

```bash
remote export --client contracts.catalog:Catalog -o contracts/catalog_client.py
```

```python
from contracts.catalog_client import CatalogClient

catalog = client(CatalogClient)                   # the same client, with its types

product = catalog.Product.get(7)
product.prize                                     # error: no attribute "prize"
catalog.Product.reserve(7, quantity="two")        # error: expected "int"
catalog.Product.objects.filter(name="Drill")      # error: the contract has no such filter
```

mypy and pyright then check every field, operation, action, parameter, filter
and ordering, and the editor completes them. It changes nothing when the program runs.
`remote export --client ... --check` exits 1 when the file is behind the
contract: put it in CI. It works wherever a client is made:
`client(CatalogClient, asynchronous=True)`, `Depends(remote_client(CatalogClient))`,
Flask's `remote_client(CatalogClient)` and, in a test,
`fake(Catalog).client(CatalogClient)`.

Types are what travels: an `Enum` field comes back as its values, so it is a
`Literal` of them, here and in what a call takes (`channel="web"`, not
`Channel.WEB`), and a message is an instance of its class, not a dict. A
record is still one of its declaration, so a function that takes a
`Catalog.Product` takes it.

### Actions

```python
order = orders.Order.cancel(41, reason="customer asked")      # the record after it
quote = orders.Order.quote(41)                                # a Quote message
orders.Order.act("cancel", 41, reason="customer asked")      # the same, by name
total = orders.Order.quote(lines=lines)                       # on the collection: no key
```

An action on the collection takes no key; on a `RemoteModel` it is a method
of the class, `Order.quote(lines=lines)`, and `await Order.aquote(...)`.

### Two that write at once

Two callers read a stock of 10, each takes one, and both write 9: one unit is
lost and nobody hears of it. Say what the update was decided on, and the
second one is a `RemoteConflict` that writes nothing:

```python
stock = inventory.Stock.get("TRN-1")
inventory.Stock.update("TRN-1", quantity=stock.quantity - 1,
                       if_unchanged={"quantity": stock.quantity})
```

A record remembers what it read, so it needs no values:

```python
stock.quantity -= 1
stock.save(if_unchanged=["quantity"])       # or True: no field of the record has changed
```

The service compares and writes in one step, in every store. On a conflict,
`refresh()` the record and decide again: the change that was not saved is
still on it until then.

- It is for a decision taken in the caller. When the service can take it, an
  action is better: `Stock.reserve(quantity=1)` reads, decides and writes
  there, and runs again by itself when it loses the race.
- Without `if_unchanged`, the last write wins, field by field.
- A list, a message or a write-only field cannot be a condition: no store
  compares the first two as it writes, and nobody can have read the third.
- An update with a condition is not retried after a network failure, as no
  `PATCH` is. If its answer was lost, read the record to know.
- A Django `RemoteModel` with a contract takes the values:
  `stock.save(update_fields=["quantity"], if_unchanged={"quantity": 10})`.
- From another language, it is a header of the `PATCH`:
  `X-Remote-If-Unchanged: {"quantity": 10}`. The conflict is a `409`.

### Idempotency keys

`POST` and `PATCH` are not retried after a network error: the server may
have done the work. Make a write safe to retry with a key derived from what
makes it one write:

```python
inventory.Stock.reserve("TRN-1", quantity=2, idempotency_key=f"order-{order.id}")
orders.Order.create(customer=7, lines=lines, idempotency_key=f"checkout-{cart.id}")
```

Every server this library generates answers a repeated key with the first
answer instead of running the write again. Actions declared
`@action(idempotent=True)` get a key automatically.

A repeat that reaches the server while the first request is still running
waits for it there. If the server's wait runs out it answers `409` with
`Retry-After`, and a keyed write is asked again after it, within
`REMOTE_MODEL_MAX_RETRIES` and the deadline. Give a write's `timeout` room
for the slowest service behind it: a timeout shorter than the work turns one
request into several copies queued for the same answer.

Inside a hook, a step the hook undoes on failure takes
`attempt_key(step)`, not a key derived from the record
([Serving: keys for the steps a hook undoes](serving.md#keys-for-the-steps-a-hook-undoes)).

### Async

```python
catalog = client(Catalog, asynchronous=True)

product = await catalog.Product.aget(7)
created = await catalog.Product.acreate(name="Drill", price=Decimal("49.00"))
async for p in catalog.Product.objects.filter(price__lt=Decimal("10")):
    ...
total = await catalog.Product.objects.acount()
await orders.Order.acancel(41, reason="customer asked")
```

`aupdate`, `adelete` and `aact` complete the set. An async client refuses a
synchronous call (`AsyncOnly`) instead of blocking the event loop. In
FastAPI, take one per request with `Depends(remote_client(Catalog))`.

## A Django model from the contract

```python
from remote_framework.django import RemoteModel

class Stock(RemoteModel, contract=Inventory.Stock):
    class Meta:
        verbose_name_plural = "stock"

Stock.objects.filter(sku__in=["TRN-1", "TRN-2"])    # checked against the contract first
stock = Stock.objects.get(pk="TRN-1")               # fetched by key; a 404 is Stock.DoesNotExist
stock.reserve(quantity=2, idempotency_key="order-41")   # an action is a method
stock.quantity = 10
stock.save()                                        # sends only the writable fields
```

The Django fields, the key (`pk_field`), the endpoint (with the version) and
the service come from the contract. A `ModelForm` shows the writable fields
with their choices and defaults, and `full_clean()` names what the contract
rules out next to each field. The model uses its service's transport, gRPC
included.

The class body holds `Meta`, methods and configuration attributes
(`remote_timeout`...). A Django field, `pk_field`, `remote_endpoint`,
`remote_service` or `Meta.managed = True` in the body is refused when the
module is imported: it could only contradict the contract.

Know these before relying on it:

- A list or a message is a `JSONField` holding its wire form (a `dict`),
  not the `Message` instance the generated client returns.
- With a writable key, `save()` on a new instance that already carries the
  key is an update. Create with `Stock.objects.create(...)` or
  `save(force_insert=True)`.
- Action methods are synchronous; the model has no `asave()`.
- `.update()` and `.delete()` on a queryset send one request per record, unless the
  contract declares [`batch=`](#many-at-once).

A **hand-written** `RemoteModel` (fields declared by hand, plus
`remote_endpoint` and `pk_field`) still works over HTTP, for services that
do not publish a contract. Prefer `contract=` whenever there is one.

## A record that saves itself, without Django

```python
from remote_framework import RemoteModel

class Stock(RemoteModel, contract=Inventory.Stock):
    def free(self):
        return self.quantity - self.reserved

stock = Stock.objects.get(pk="TRN-1")       # the same queryset as the client
stock.quantity = 10
stock.save()                                # PATCH {"quantity": 10}: only what changed
stock.reserve(quantity=2)                   # an action is a method; the record is updated
stock.refresh()                             # read again, dropping unsaved changes
stock.delete()

new = Stock(sku="TRN-9", quantity=3)
new.save(idempotency_key="stock-trn-9")     # a create, with the fields it was given
```

This `RemoteModel` needs no web framework: it works the same in a FastAPI,
Flask or plain Python service. A model is a record of its contract
(`isinstance(stock, Inventory.Stock)` is true), with what saving needs on top:
`save()`/`asave()`, `delete()`/`adelete()`, `refresh()`/`arefresh()`, each
action as a method and as its awaited `a...` form, `changed_fields` and
`objects`. Its service is configured in `REMOTE_SERVICES`, as for the client.

The records the generated client answers save themselves the same way:
`client(Inventory).Stock.get("TRN-1").save()` sends what changed on that
client's backend. They are still equal to a record of the declaration with
the same values, and a pickle carries them across as one.

Know these before relying on it:

- `save()` sends only the fields that changed since the record was read or
  last saved, so a change someone else made meanwhile to another field
  survives. For the same field, see [Two that write at once](#two-that-write-at-once).
  A list changed in place counts as a change.
- A changed read-only field is refused rather than dropped, and a value the
  contract rules out never leaves: both raise `RemoteValidationError`.
- An action that answers the record refuses to run over unsaved changes,
  which its answer would overwrite: save first or `refresh()`.
- After `delete()` the record stays in memory as a new one: a key the
  service assigned is forgotten, and `save()` creates it again.
- A field or an action named like a model attribute (`save`, `objects`,
  `pk`...) is refused when the class is declared. The client then answers
  plain records for that resource.
- The Django model is `remote_framework.django.RemoteModel`. Its old address,
  `remote_framework.models`, was removed before 0.5.0. A class written
  for the Django model but importing this one (a `Meta`, or Django fields) is
  refused when it is declared, with the import to change.

### Pydantic models from the contract

```python
from remote_framework.pydantic import model_of

StockOut = model_of(Inventory.Stock)                      # every field, as an answer carries them
StockIn = model_of(Inventory.Stock, purpose="create")     # the writable fields
StockPatch = model_of(Inventory.Stock, purpose="update")  # all optional

@app.get("/stock/{sku}", response_model=StockOut)
def show(sku: str):
    return Stock.objects.get(pk=sku)                      # a record validates as it is
```

Each model carries what the contract says of a field: its type, whether it
may be null, its choices, bounds, lengths, pattern and default. A field the
contract does not know is refused in input, as the client refuses it. Send an
update with `model_dump(exclude_unset=True)`. Needs the `pydantic` extra.

## Errors

Failures are typed by what you can conclude from them:

| The service answered | The service may never have answered |
|:--|:--|
| `RemoteAPIError` (base) | `RemoteConnectionError` (base) |
| `RemoteValidationError` (400/422): `.error_dict` by field, FastAPI's 422 included | `RemoteTimeout` |
| | `UnresolvableHost`: nothing was sent |
| `RemoteAuthenticationError` (401) | `CircuitOpen`: nothing was sent |
| `RemotePermissionDenied` (403) | `DeadlineExceeded`: nothing was sent |
| `RemoteNotFound` (404) | |
| `RemoteConflict` (409): also an [`if_unchanged=`](#two-that-write-at-once) that no longer holds | |
| `RemoteRateLimited` (429): `.retry_after` | |
| `RemoteServerError` (5xx), `RemoteUnavailable` (502/503/504): `.retry_after`, if the service said it | |

A request larger than the service reads is a plain `RemoteAPIError`, with 413 in
`.status_code` ([Request size](production.md#request-size)).

A `RemoteAPIError` proves the request arrived, but for one case: a key that no
URL can hold (empty, `None`, `.` or `..`) is a `RemoteNotFound` and nothing is
sent. A `RemoteConnectionError`
proves nothing, which is why writes are not retried after one. The exception
is `UnresolvableHost`: a name that does not resolve (a stopped container,
a typo) means nothing left this process, so the call is retried whatever its
method, counts for the breaker and is a 503 to your own caller. A name that
resolves to an address the profile forbids is still a `SecurityError`. Error bodies
kept on an exception are redacted by key: a value under `token` or
`password` is masked.

```python
from remote_framework.exceptions import RemoteValidationError
from remote_framework.resilience import CircuitOpen

try:
    orders.Order.create(customer=7, lines=lines)
except RemoteValidationError as error:
    show_form_errors(error.error_dict)     # {'lines': ['element 0: quantity: ...']}
except CircuitOpen as error:
    retry_later(error.retry_after)         # the service is failing; nothing was sent
```

### Business errors

What the contract declares an operation may refuse with is raised as the class
it was declared as, values and all:

```python
from inventory_contracts import OutOfStock

try:
    inventory.Stock.reserve("TRN-1", quantity=5)
except OutOfStock as error:
    offer(error.available)             # an int, as declared; error.message is for people
```

The same from every client: synchronous or not, over HTTP or gRPC, a
`RemoteModel` and a Django one. It is a `RemoteAPIError`, and not a
`RemoteConflict` even when its status is 409, so put it before a handler for
either. Every `RemoteAPIError` has `.code`: when the service declares an error
your copy of the contract does not know yet, you get the error its status
names, with `error.code == "out_of_stock"`.

Inside a door's hook or action you do not need to catch these: another
service's error escaping it becomes the right status for your caller. In
your own FastAPI routes, `install_error_handlers(app)` does the same; in
Flask views so does `RemoteFramework(app)` (or `install_error_handlers(app)`
from `remote_framework.flask`); in Django views,
`remote_framework.middleware.RemoteErrorMiddleware` in `MIDDLEWARE`; and in any
other ASGI or WSGI app, `RemoteErrorMiddleware` from `remote_framework.asgi`
or `remote_framework.wsgi`. All of them answer with the same statuses: the other service's
400 and 422 by field, 404 and 409 as they were, 503 or 504 when it is down,
out of time or limiting this one (with `Retry-After` when it is known), 502
for anything else. The answer is in your service's own
words and the other service's text goes to your log, as at a door
([Serving](serving.md#another-services-error)).

## Deadlines

A timeout is per hop; a deadline is one budget for the whole operation.

```python
from remote_framework import deadline

with deadline(2.0):
    order = orders.Order.get(41)
    stock = inventory.Stock.get(order.sku)      # gets whatever is left of the 2 seconds
```

The budget clamps every socket timeout, stops retries that no longer fit,
refuses to send once spent (`DeadlineExceeded`), and travels to the callee as
`X-Request-Deadline-Ms`. Nesting only ever shrinks it; `deadline(None)` opts
out for work that outlives the request. A door adopts the caller's deadline;
for your own routes add `RemoteDeadlineMiddleware`, in any framework
([Serving](serving.md#your-own-routes-the-middlewares)), and set
`REMOTE_MODEL_DEADLINE` as the local ceiling.

## Several calls at once, and task queues

```python
from remote_framework.concurrency import capture, fan_out, restore

products, orders_today = fan_out(
    lambda: list(catalog.Product.objects.filter(status="active")),
    lambda: orders.Order.objects.filter(placed__gte=today).count(),
)

captured = capture()                 # where the task is enqueued
# ... in the worker:
with restore(captured):
    inventory.Stock.reserve("TRN-1", quantity=1)
```

The deadline, request context and trace live in context variables, which a
`ThreadPoolExecutor`, Celery or RQ do not inherit. `fan_out` copies them into
each thread; `capture()` and `restore()` carry them across a queue.
Credentials never travel this way.

`capture()` carries what is left of the request's deadline, which is right
for work the request is waiting on. Work that outlives the request -- an
email, a report -- would start with a budget already spent, so it leaves the
deadline behind with `capture(deadline=False)`, or gets one of its own with
`capture(deadline=300)`, counted from when the worker restores it.

## Request context

```python
from remote_framework import request_context

with request_context(tenant="acme", user_id=str(user.pk)):
    orders.Order.objects.filter(customer=7)     # sends X-Tenant-Id, X-User-Id, X-Correlation-Id
```

For your own routes, `RemoteContextMiddleware` fills it from the request, in
any framework ([Serving](serving.md#your-own-routes-the-middlewares)). An inbound
identity header is never believed unless `REMOTE_MODEL_TRUST_IDENTITY_HEADERS
= True`, which is right only behind a gateway that strips and re-sets those
headers.
