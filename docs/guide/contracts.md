# Contracts

A contract is a class decorated with `@service`, holding one `Resource`
subclass per resource. It is validated when the module is imported: a
contract that contradicts itself raises `ContractError` naming every problem,
so a mistake never reaches a request. If the service has its tables already,
[start from its models](#from-the-models-you-have).

```python run
import datetime
import enum
from decimal import Decimal
from typing import Annotated, Literal, Optional

from remote_framework import Field, Message, Resource, action, contract_of, service


class Address(Message):
    street: str = Field(min_length=1)
    postcode: Optional[str] = Field(default=None, pattern=r"^[0-9]{5}$")


class Line(Message):
    product: int = Field(ref="catalog.Product")      # a key of another service
    quantity: int = Field(ge=1)


class Quote(Message):
    total: Decimal
    lines: list[Line]


class Channel(enum.Enum):
    WEB = "web"
    STORE = "store"


@service(name="orders", version="v1")
class Orders:
    class Customer(Resource, operations=["list", "get", "create"]):
        id: int = Field(pk=True)
        email: str = Field(max_length=200, filterable=True)

    class Order(Resource, operations=["list", "get", "create"],
                page_size=50, max_page_size=200):
        id: int = Field(pk=True)
        customer: int = Field(ref="Customer", filterable=True)    # same service
        channel: Channel = Field(filterable=True)
        lines: list[Line]
        shipping: Optional[Address] = Field(default=None)
        tags: list[str] = Field(default=[])
        total: Decimal = Field(read_only=True, orderable=True)
        status: Literal["confirmed", "cancelled"] = Field(read_only=True,
                                                          initial="confirmed",
                                                          filterable=True)
        placed: datetime.datetime = Field(read_only=True, orderable=True,
                                          filterable=["gte", "lt"])

        @action(idempotent=True)
        def cancel(self, reason: Annotated[str, Field(max_length=200)] = "") -> "Orders.Order": ...

        @action()
        def quote(self) -> Quote: ...


spec = contract_of(Orders)             # the frozen description every tool reads
assert spec.resource("Order").field("total").read_only
assert [m.name for m in spec.messages] == ["Line", "Address", "Quote"]
```

## Services and resources

`@service(name=..., version=...)` names the service and its major version.
The name picks the caller's `REMOTE_SERVICES` section; the version is part of
every URL and of the protobuf package. Add `deprecated="use v2"` and
`sunset="2027-06-30"` to announce a version's retirement: every answer then
carries `Deprecation` and `Sunset` headers, and clients log a warning once
per host.

A `Resource` declares:

| Option | Default | Meaning |
|:--|:--|:--|
| `operations=[...]` | `["list", "get"]` | Any of `list`, `get`, `create`, `update`, `delete`. Everything else is a 405 |
| `page_size=` | `100` | Records per `list` page |
| `max_page_size=` | `1000` | The most a client may ask for in one page |
| `path=` | the name, lower-cased, with an `s` | Its segment of the URL |
| `batch=` | `None` | The most records one request may create, update or delete together, up to 1000. See [Many at once](calling.md#many-at-once) |
| `cache=` | `None` | For how many seconds a client may answer a read from what it read before. See [Reads that are good for a while](calling.md#reads-that-are-good-for-a-while) |

A resource is served at `/<version>/<path>/`, so `Order` is at `/v1/orders/`
and one record at `/v1/orders/{id}/`. The default path is a rule and not
English, so `Category` would be at `/v1/categorys/`. Give it its own:

```python
class Category(Resource, path="categories"):
    ...
```

Choose it before the contract has clients: moving it later is a breaking
change, and `remote contract diff` says so.

## Fields

A field is an annotation, with a `Field(...)` for anything beyond its type.

| Type | Lookups it can allow | In Django |
|:--|:--|:--|
| `bool` | `exact`, `in` | `BooleanField` |
| `int`, `float`, `Decimal` | `exact`, `in`, `gt`, `gte`, `lt`, `lte` | `BigIntegerField`, `FloatField`, `DecimalField` |
| `str` | `exact`, `in`, `contains`, `icontains`, `startswith`, `endswith` | `CharField` / `TextField` |
| `datetime.date`, `datetime.datetime` | `exact`, `in`, `gt`, `gte`, `lt`, `lte` | `DateField`, `DateTimeField` |
| `uuid.UUID` | `exact`, `in` | `UUIDField` |
| `Literal[...]`, an `Enum` | `exact`, `in` | a field with `choices` |
| `list[T]` | none | `JSONField` |
| a `Message` | none | `JSONField` |

`Optional[T]` makes a field nullable and adds `isnull` to what it may allow.

| `Field(...)` option | Meaning |
|:--|:--|
| `pk=True` | The key. Read-only (the server assigns it) unless `read_only=False` |
| `filterable=True` | Equality only: `exact` and `in` |
| `filterable=["lt", "gte"]` | Exactly these lookups. Ranges and text lookups are never implied: `startswith` on a secret is an oracle for it |
| `searchable=True` | Included in `.search("...")`. Text only |
| `orderable=True` | May order a `list` |
| `max_length=` | For text; the server refuses a longer value |
| `ge=`, `gt=`, `le=`, `lt=` | Bounds, checked on every write, every answer, and by the client |
| `min_length=`, `pattern=` | For text, the same way |
| `min_items=`, `max_items=` | How many items a list may hold: `lines: list[Line] = Field(min_items=1)` refuses an order with no lines. `min_length` and the bounds apply to each item, these to the list |
| `default=` | Used when a create leaves the field out. Makes it optional on create |
| `read_only=True` | The server's to set; ignored in a write, so a record can be sent back whole |
| `write_only=True` | Taken on a write, never in an answer: a password a create takes and its hook hashes. Never filterable, searchable or orderable, and never kept in the clear by idempotency |
| `initial=` | Where a read-only field starts on create |
| `ref="Customer"` / `ref="catalog.Product"` | Holds the key of another resource, of this service or another. It travels as the key, never as a nested record; [`with_related()`](calling.md#records-of-another-service) reads the records of a whole list at once |
| `deprecated="use price_net"` | The client warns once when it is used; `contract diff` refuses removing a field never deprecated, and [`contract usage`](production.md#who-still-uses-what-is-deprecated) says who still uses it |

A field is **required on create** unless it is `Optional`, has a `default`,
or is `read_only`. A `write_only` field is missing from every answer, and a
record the client reads back holds `None` in it; what the store keeps there
is the server's own business, usually a hash written by a `create` hook.
A plain class attribute is refused -- write
`notes: Optional[str] = Field(default=None)`, not `= None` -- so a stray
attribute is never taken for a default.

## Messages

A `Message` is a structure without identity: fields and their rules, no key,
no URL. It can be a field (`lines: list[Line]`, `shipping:
Optional[Address]`), an action parameter, or what an action answers. A
message is written whole: it has no read-only sub-fields, and a resource
field holding one is writable or read-only as a whole. To return values the
server computes, use a separate read-only field (`total` above, or a
read-only `list[ChargedLine]`).

It is stored as JSON in its wire form, so it cannot be filtered by what is
inside. Every server judges it field by field and names the element that
fails:

```text
lines: element 1: quantity: less than its minimum of 1 (ge)
```

The generated client returns instances of the declared class
(`Line(product=7, quantity=2)`) and accepts instances or plain dicts. In a
Django `RemoteModel`, a message is a `dict` in a `JSONField`.

## Actions

Business verbs that are not CRUD are methods of the resource, with an
ellipsis body: the contract declares, the server implements.

- Parameters are annotated like fields. Constraints go in
  `Annotated[int, Field(ge=1)]`; a default makes a parameter optional.
- The return annotation says what the action answers: the resource
  (`-> "Orders.Order"`, its service's name in front so a type checker can
  find it; `-> "Order"` and `typing.Self` work too), a `Message`
  (`-> Quote`), or nothing (`-> None`).
- `@action(idempotent=True)` makes the client send an `Idempotency-Key`, so
  a retry after a timeout runs the action once.
- `@action(batch=50)` lets one request run it on up to 50 records, on all of them
  or on none, up to 1000
  ([Calling](calling.md#an-action-on-many)). Its implementation does not change.

An action is served at `POST /<version>/<resource>s/{pk}/<action>/`, and the
client calls it as `orders.Order.cancel(7, reason="...")`
([Calling](calling.md#actions)). How the server implements it is in
[Serving](serving.md#actions).

A verb of the resource as a whole, with no record to run on -- a quote for a
cart, a check against the catalogue -- is declared `on="collection"`:

```python
@action(on="collection")
def quote(self, lines: Annotated[list[Line], Field(min_items=1)]) -> Quote: ...
```

It is served at `POST /<version>/<resource>s/<action>/` and answers a
`Message` or nothing, never the record, since there is none. Any other
method on that path is the item's, with the action's name as its key: only
`POST` runs it. Moving an action between the record and the collection is a
breaking change for `contract diff`, because a client still calls it where
it was.

## Business errors

A rule of the business that says no -- out of stock, already paid -- is part
of what a caller has to handle, so it is part of the contract. Declare it once,
at module level, and list it in each operation that may answer it:

```python run
from remote_framework import DomainError


class OutOfStock(DomainError, status=409):
    """There are not enough units left."""
    available: int = Field(ge=0)


class AccountBlocked(DomainError, status=403):
    """This account may not order."""


@service(name="shelf", version="v1")
class Shelf:
    class Item(Resource, operations=["get", "create"],
               errors={"create": [AccountBlocked]}):      # raised by a hook
        id: int = Field(pk=True)
        units: int = Field(ge=0)

        @action(errors=[OutOfStock])                       # raised by the action
        def take(self, units: int) -> "Shelf.Item": ...


assert [error.code for error in contract_of(Shelf).errors] == ["account_blocked", "out_of_stock"]
```

The service raises `OutOfStock("only 3 left", available=3)`, and the caller
catches the same class with `error.available` as an `int`
([Serving](serving.md#business-errors), [Calling](calling.md#business-errors)).

| In the class header | Default | Meaning |
|:--|:--|:--|
| `status=` | `409` | One of 402, 403, 404, 409, 410, 422, 423 or 451. 400, 401, 429 and 5xx stay the framework's, since clients act on them by themselves |
| `code=` | the name in snake case, `out_of_stock` | What travels and what other languages compare. Rename the class later and keep the old `code=`, or clients stop recognising it |

The docstring's first line is the message when none is given. Fields take the
same options as a `Message`'s. `errors=` on the resource takes `create`,
`update` and `delete`, the operations a hook runs in; an action lists its
own. One code is one error across a service.

A value a field's own rules refuse needs none of this: it is a 400 by field
already. Declare an error for what depends on the state of things.

## Events

What a service announces through a queue is a promise too, to consumers it does
not even know. Declare it inside the service, beside its resources:

```python run
from remote_framework import DomainEvent


@service(name="orders", version="v1")
class Orders:
    class Order(Resource, operations=["get", "create"]):
        id: int = Field(pk=True)
        total: Decimal = Field(ge=0)

    class OrderPlaced(DomainEvent):
        """An order was accepted."""
        order: int = Field(ref="Order")
        total: Decimal = Field(ge=0)


assert contract_of(Orders).events[0].type == "orders.v1.OrderPlaced"
```

The service writes it with the record,
`outbox.add(lambda order: Orders.OrderPlaced(order=order["id"], total=order["total"]))`,
and a consumer reads it with the same class,
`Event.from_json(raw).read(Orders)`. Both are in
[Serving](serving.md#events-to-your-queue); the queue is yours.

| In the class header | Default | Meaning |
|:--|:--|:--|
| `type=` | service, version and name, `orders.v1.OrderPlaced` | What travels and what a consumer looks for. Give it the name your queue has already, or one your company's rules ask for, `com.example.orders.placed` |
| `deprecated=` | `None` | Why it is going, and what to read instead |

Fields take the same options as a `Message`'s, and may hold one. A default is
what sending the event may leave out, and what one written before the field
existed is read with. What a change breaks is in
[Evolving contracts](evolving-contracts.md#events).

Put in it what happened and the key of the record, and not the whole record:
by the time it is read the record may be another, and the consumer can ask for it.

## Type checking

mypy and pyright read a contract as it is written: `price: Decimal =
Field(ge=0)` is a `Decimal`, and a record or a message is built by name with
the types its annotations give,

```python
line = Line(product=3, quantity=2)
total: Decimal = quote.total             # quote: Quote, as an action answered it
Line(product=3, quantity="two")          # error: "quantity" is an int
```

and the calls themselves are checked with the
[typed client](calling.md#with-types-for-the-editor-and-mypy) written from the contract. One thing to tell mypy: an action is declared, never run, so its
`...` body is not a missing return. In the contract's module,

```python
# mypy: disable-error-code="empty-body"
```

or for every contract module at once, in `pyproject.toml`:

```toml
[[tool.mypy.overrides]]
module = "shop_contracts.*"
disable_error_code = ["empty-body"]
```

## Who may call

Authentication says who a request is from; `callers=` says who may make it.
Without it, a resource serves anyone its door admits. With it, every door
answers `401` to a request it did not authenticate and `403` to a caller the
contract does not name -- before looking at the record or the body, so a
refused caller learns nothing else.

```python run
@service(name="shipping", version="v1")
class Shipping:
    # A list: every operation and action of the resource.
    class Label(Resource, operations=["list", "get"], callers=["orders", "backoffice"]):
        id: int = Field(pk=True)

    # A mapping: per operation, and every one has to be named; "actions" is
    # the default for the actions that do not say.
    class Shipment(Resource, operations=["list", "get", "create"],
                   callers={"list": ["orders", "backoffice"], "get": ["orders", "backoffice"],
                            "create": ["orders"], "actions": ["backoffice"]}):
        id: int = Field(pk=True)
        address: str = Field(max_length=200)

        @action(callers=["orders"])           # its own list wins over the resource's
        def cancel(self) -> "Shipping.Shipment": ...

        @action()                             # "actions": backoffice only
        def reroute(self, address: str) -> "Shipping.Shipment": ...


shipment = contract_of(Shipping).resource("Shipment")
assert shipment.callers_for("create") == {"orders"}
assert shipment.callers_for(shipment.action("reroute")) == {"backoffice"}
```

A caller is the identity the door verified: the key id that signed the
request, the SPIFFE ID of its certificate, the subject of its token
([Serving](serving.md#authentication)). Never a header a client wrote, and
never passed on to the next service: each hop checks its own. A mapping that
leaves an operation or an action out is refused, because what it leaves out
would be open and nothing would say so. The export carries the list as
`x-remote-callers` on each operation, and narrowing it is a breaking change
([Evolving contracts](evolving-contracts.md#the-rule)).

### Every service on one page

Each contract says it for its own service. To see a whole system, write its map:

```bash
remote contract map contracts -o docs/services.md           # the package that holds them
remote contract map contracts -o docs/services.md --check   # in CI: exits 1 when it is old
```

A target is also a service class, a module or an exported `.json`, so the
contracts of several repositories fit in one page. It is Markdown that GitHub
and GitLab show as it is: a diagram, what each caller may call, and what each
service offers, with the references between them and what is deprecated.

```markdown
## shipping v1

| Resource | Operations | Who may call them |
|:--|:--|:--|
| `Label` | `list`, `get` | `backoffice`, `orders` |
| `Shipment` | `list`, `get` | `backoffice`, `orders` |
| `Shipment` | `create`, `cancel()` | `orders` |
| `Shipment` | `reroute()` | `backoffice` |

- `Label`: `id`
- `Shipment`: `id`, `address`
```

It says who **may** call, not who does: a contract knows nothing of traffic.
An operation with no `callers=` is under *any caller the service admits*. A
caller called like one of the services is drawn as that service, so name
each service's signing key after it.

## What the contract refuses

```python run
from remote_framework.exceptions import ContractError

try:
    @service(name="broken", version="v1")
    class Broken:
        class Item(Resource):
            id: int = Field(pk=True)
            price: Decimal = Field(filterable=["startswith"])
            secret: str = Field(searchable=True, filterable=["gt"])
except ContractError as error:
    print(error)
```

```text
Broken.Item is not a valid contract:
  - price: 'startswith' does not apply to Decimal, which admits exact, in, gt, gte, lt, lte
  - secret: 'gt' does not apply to str, which admits exact, in, contains, icontains, startswith, endswith
```

Each line names the field, what is wrong and what it can be instead.

## From the models you have

A service that has its tables already does not have to declare them again.
`remote contract draft` reads Django models or SQLAlchemy tables and writes a
first contract from them. From this `shop/models.py`,

```python
import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import JSON, ForeignKey, Numeric, String, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Category(Base):
    __tablename__ = "categories"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60))


class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    category: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    stock: Mapped[Optional[int]]
    options: Mapped[dict] = mapped_column(JSON)
    supplier_token: Mapped[str] = mapped_column(String(64))
    added: Mapped[datetime.datetime] = mapped_column(server_default=func.now())
```

this command

```bash
remote contract draft shop.models --name catalog -o contracts/catalog.py
```

writes this contract, under a docstring that says what is left to decide and
how to serve it:

```python
@service(name="catalog", version="v1")
class Catalog:

    class Category(Resource, path="categories"):
        id: int = Field(pk=True)
        name: str = Field(max_length=60)

    class Product(Resource):
        id: int = Field(pk=True)
        name: str = Field(max_length=120)
        price: Decimal
        category: int = Field(ref="Category")
        stock: Optional[int]
        # options is left out: a JSON column holds anything, and a contract says what:
        # declare it as a Message, or as a list such as list[str]
        # supplier_token is left out: its name says it is a secret. If a client has to
        # send it, declare it Field(write_only=True), which no answer ever carries
        # The column has no time zone: what it holds is read as UTC
        # Set by its server_default
        added: datetime.datetime = Field(read_only=True)
```

It is a draft for a person to edit, and the command refuses to write over a
file that exists: from then on the contract is the source.

**It is closed wherever opening it later breaks no client.** A table says what
is stored, not what another service may see. So a resource only reads, nothing
can be filtered, searched or ordered by, a value the model computes is
read-only, and a column named as a secret is left out. Add what a caller needs, when one needs it. Two things go the other way,
so decide them before the first client: a field is hard to take back, so delete
the ones nobody asked for; and without [`callers=`](#who-may-call) every
service the door admits may read, and naming them later is a breaking change.

**It can be served as it is.** Each field is checked against its column as the
server checks it at startup, and one that would be refused is left out with
the reason. In Django, a foreign key to a model that is not in the draft is one:
draft the two together, or serve a column of the other table with
[`sources=`](serving.md#a-field-from-another-table-or-under-another-name).

| | |
|:--|:--|
| `shop.models` | Every model the module declares |
| `shop.models:Product` | One model. Name several to have them in one service, and a foreign key between two of them is a `ref=` |
| `shop.db:metadata`, `shop.db:products` | A SQLAlchemy `MetaData`, or one `Table` |
| `--settings shop.settings` | The Django settings, unless `DJANGO_SETTINGS_MODULE` names them |
| `--operations list,get,create,update` | What every resource allows. Defaults are written, and `create` is left out of a resource that could not honour it |

What it cannot know, it does not guess. A Django validator is not turned into a
bound, because rows older than the validator would stop being readable. Tables
whose key is several columns are skipped, since a resource has one. The name of
a column is all it reads to call it a secret: go through the list yourself.
