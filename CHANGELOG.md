# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.0] — 2026-12-22

**The first release published to PyPI**, as a beta. The API may still change
before 1.0; every change from here on is recorded in this file.

The version was deliberately moved down from an unpublished `1.0.0`: that
number promised a stability the code did not have. Earlier versions were never
published.

### Added

**The contract.** A `@service` class declares resources, fields, messages,
actions, references, enumerations, value constraints, pagination, deprecation
and which callers may use what. It is validated in memory, where it is written,
and is the single source of everything below.

- **A first contract from the models you have.** `remote contract draft shop.models`
  reads Django models or SQLAlchemy tables and writes the contract as Python, for a
  person to edit. It is closed wherever opening it later breaks no client: read-only,
  nothing filterable, and columns named as secrets left out, each with its reason. It
  never writes over a file.
- **Who still uses what is deprecated.** `remote contract usage` names, for each
  deprecated field, parameter or version, the callers that used it, how and when
  last, from a table every worker shares (`REMOTE_MODEL_USAGE_STORE`). A server
  cannot see which fields of an answer are read, so clients tell it in
  `X-Remote-Deprecated-Reads`; a caller that does not is reported as unknown, never
  as nobody.
- **A map of the services.** `remote contract map contracts -o docs/services.md` writes
  one Markdown page from the contracts: a diagram, what each caller may call and what
  each service offers. `--check` fails in CI when it is out of date.
- **Events to your queue.** `outbox.add("order-placed", ...)` in a hook stores an event
  with its record, in a SQLAlchemy table or a Django model of yours, and `remote relay`
  takes it to the queue through a function you give: at least once, by several processes
  at a time, and kept while the queue is down.
- **Events in the contract** (`DomainEvent`). `class OrderPlaced(DomainEvent)` inside the
  service gives an event a type, `orders.v1.OrderPlaced`, and typed fields. It is checked
  when the outbox writes it and when a consumer reads it back as that class,
  `Event.from_json(raw).read(Orders)`, it is in the OpenAPI document and the map, and
  `remote contract diff` judges its changes for consumers of both contracts, since events
  of the old one are still in a queue when the new one arrives. It travels as a CloudEvent
  1.0 in JSON. An event that is only a name and a dictionary is sent as it was, and no
  outbox table changes.
- **Each event applied once.** `inbox.once("bill-order", event, handle)` writes that the
  event was handled in the transaction of what the handler wrote, in a SQLAlchemy table or
  a Django model of yours. One that comes again runs nothing, one whose handler failed is
  handled the next time, and a second worker with the same event waits for the first.
- **Business errors** (`DomainError`): declared in the contract with a code, a
  status and typed values, raised by the service and caught by the caller as the
  same class, over HTTP and gRPC. Every `RemoteAPIError` has `.code`. In the
  OpenAPI document and in `remote contract diff`.
- **A path of its own** for a resource whose plural is not its name with an
  `s`: `class Category(Resource, path="categories")`.
- **Servers in any framework**, from one contract: FastAPI
  (`remote_framework.fastapi`), Flask (`remote_framework.flask`), Django and DRF
  (`serve()`), any ASGI or WSGI app (`asgi_app`, `wsgi_app`) and gRPC
  (`grpc_server`, no `protoc` needed). Stores for Django models, SQLAlchemy
  tables (sync and async) and memory; write hooks, an outbox and compensation
  steps for multi-service writes.
- **Each user their own records.** `scopes={"Order": {"customer": lambda:
  current_context().user_id}}`, in every server: a record of somebody else is left
  out of a list and is a 404 anywhere else, and a create is the caller's own.
- **SPIFFE identities and certificates replaced on disk, over gRPC too.** The client
  refused a SPIFFE requirement, and presented the certificate it started with until it
  was restarted. It now checks who answered on every connection, before anything is
  sent, and reopens its connections when the files change. `server_credentials()` does
  the same for the certificate of the gRPC port.
- **gRPC clients in other languages** read why a call was refused: the fields, the code
  and values of a business error and the time to wait travel as `google.rpc.Status`,
  beside what this library's clients read. `grpc_server(..., reflection=True)` tells
  `grpcurl`, Postman and the like what the port serves; it is off unless asked for.
- **A Django field from another table, or under another name.** `serve(...,
  sources={"Stock": {"item_sku": "item__sku", "lot": "batch_number"}})`: a relation is
  followed in the query that reads the records, so a list costs the same queries
  whatever its length, and what it leads to can be filtered, searched and ordered by.
  A value of another record is read-only. It needed a store of your own.
- **Many records in one request.** `class Product(Resource, batch=500)` lets
  `bulk_create()`, the new `bulk_update()`, and `.update()` and `.delete()` on a
  queryset send up to 500 records together, over HTTP and gRPC. Each request is
  written whole or not at all, in one transaction, and an error names its record.
  A thousand creates over a local socket took 0.14 s instead of 4. Without
  `batch=`, nothing changes. A store of your own needs `write_many()` to serve it.
- **An action on many records in one request.** `@action(batch=50)` and
  `inventory.Stock.bulk_reserve([{"sku": "TRN-1", "quantity": 2}, ...])` run it on all
  of them or on none, over HTTP and gRPC, with the implementation it already has.
  Reserving twenty products over a local socket took 6 ms instead of 78. Batches
  write their rows in the order of the keys, so two that share rows do not deadlock.
- **Records of another service, read at once.**
  `Order.objects.with_related(product=catalog.Product)` reads the products of
  every order in the list with one request for each hundred of them, over HTTP or
  gRPC, and leaves each in `order.related["product"]`. A key inside a list of
  messages is `lines__product`. It takes what the contract declares with `ref=`.
- **Long lists read in about 60% of the time.** What a client keeps of each record
  to know what changed is copied only when it could be changed in place, and a
  server works out each field once. 50,000 records over HTTP went from 2.7 s to 1.6,
  and to 1.3 with pages of 5,000.
- **Reads that are good for a while.** `class Category(Resource, cache=60)` lets a
  client answer a repeated read from what it got in the last 60 seconds, over HTTP
  or gRPC. Each user has their own answers, a write through the client drops them
  all, and `objects.fresh()` asks anyway. Without `cache=`, every read is asked.
- **A limit for each caller.** `REMOTE_MODEL_RATE_LIMITS = "100/s"`, or
  `{"*": "100/s", "reports": "300/m"}`, in every server: a caller over it gets a
  429 with `Retry-After` and the others go on. Counted per process, or together in
  Redis with `RedisRateLimitStore`. Off by default.
- **Updates that do not erase another's.** `update(pk, stock=9,
  if_unchanged={"stock": 10})` and `record.save(if_unchanged=True)` write only if
  the record still holds what was read, and are a `RemoteConflict` if not, over
  HTTP and gRPC. A store has to take `expected` in `update()` to serve updates.
- **gRPC calls shared among the replicas** of a service whose name has several
  addresses. They all went to the first one that answered.
- **Pages by cursor.** Each page of a `list` says after which record the next
  starts, so a record deleted or created while a client reads makes it skip or
  repeat no other, and the database finds a page deep in a table by its index
  instead of counting up to it. The total comes with the first page alone.
  `iterator()` and `aiterator()` read a page at a time without keeping the rest.
- **A generated client** (`remote_framework.client`), synchronous and
  asynchronous, over HTTP or gRPC. `remote export --client` writes its types
  from the contract, so mypy, pyright and an editor know every field, action,
  parameter and filter: `client(CatalogClient)`.
- **A `RemoteModel`** that needs no web framework, and a Django one
  (`remote_framework.django.RemoteModel`) for code that wants a manager and
  querysets.
- **Test fakes** generated from the contract (`testing.fake()`), and a public
  conformance suite (`remote_framework.conformance`) that any third-party
  server or store can pass.
- **Failures in tests**: `served.failing(503)`, `served.failing(RemoteTimeout,
  work_done=True)` and `served.slow(0.2)` make a fake behave as a service that is
  down, that lost its answer or that takes too long.
- **`remote call`**, one signed call to a service from a terminal:
  `remote call contracts.catalog:Catalog Product get 7`.
- **OpenAPI 3.1 and protobuf** exported from the contract, OpenAPI read back
  into it, and `remote contract diff`, which fails CI on a breaking change.
- **Pydantic models** generated from a contract (`remote_framework.pydantic`).
- **Idempotency keys** honoured by every server, with Redis or memory stores.
- **Configuration from settings, the environment or a TOML file**, so a service
  without Django is configured the same way.
- **`remote doctor`**, which audits a configuration and says what is unsafe
  before a request proves it.
- **A test cannot call a real service by mistake.** While `with fake(Inventory)` is
  open, a client of that service which was not given the fake raises
  `RealServiceCalled` and sends nothing. It called the address in the settings, and a
  service answering there kept what the test wrote. A client given an address of its
  own still goes to it.

### Fixed

- **A gRPC service said it was healthy with its database down.** The health check
  answered `SERVING` whatever it was asked. Asked for the service by its name
  (`inventory.v1.Inventory`) it now asks the stores, as `/_ready` does over HTTP, and
  is what a readiness probe wants. With no name it still says only that the process is
  up. **A liveness probe that gives the name has to drop it**, or a database that is
  down restarts every pod. `ping()` says whether the service is up, as before.
- **A gRPC health check waited for a thread behind the calls**, so a service with all
  its workers busy failed its probe and could be restarted for it. It has threads of
  its own.
- **What a column cannot hold was a 500 on PostgreSQL**, and on SQLite was stored:
  an integer past its column, a text longer than it, a decimal with too many digits
  (over SQLAlchemy), a date-time that leaves the years 1 to 9999 in UTC, and a text
  with the character U+0000. It is a 400 that names the field, over Django and
  SQLAlchemy. That date-time was worse over Django: it was stored, and no list of the
  resource could be read after it.
- **A filter or a key past its column was a 500 over SQLAlchemy on PostgreSQL**:
  `GET /products/5000000000/` is a 404, and `?stock__gt=5000000000` an empty list. Over
  Django, `?stock__lt=5000000000` also answered the records with no stock.
- **A foreign key to no record, over SQLAlchemy**, is a 400 by field, as over Django.
  PostgreSQL answered with a 500 and SQLite stored it. Deleting a record that others
  point at is a 409 over both, and was a 500.
- **Two writes at once of one unique value, over SQLAlchemy**, were a 500 for the one
  that came second, in a create, an update or a batch. It is the 400 by field that a
  value already taken always was, as over Django, and so is one that an action writes.
  A hook that caught SQLAlchemy's `IntegrityError` around its `yield` for this receives
  `InvalidInput`.
- **Values that are unique together, over SQLAlchemy**, a `UniqueConstraint` of several
  columns, were a 500 whenever they were taken, with no race. They are a 400 under
  `non_field_errors`. So is a unique column of a table read with `autoload_with`, by
  field. It costs one more query for each such constraint a write touches.
- **A date-time could change on SQLite over SQLAlchemy.** `table_for` declares
  `DateTime(timezone=True)`, which SQLite does not have: `12:00+02:00` was
  stored without its offset and read back as `12:00Z`. It is stored in UTC. Rows
  written before with an offset other than UTC stay as they were.
- `/_ready` in a project with `ATOMIC_REQUESTS`, and `DjangoOutbox.relay()` inside a
  transaction, such as a `TestCase`, closed the connection they were using.
- **A gRPC connection dropped without a word was used for ever.** When a balancer,
  a NAT or a lost node drops it and tells nobody, every call on it timed out, for
  as long as the kernel went on sending again: still failing after 150 seconds,
  where it is now replaced after 20 without an answer. A connection that answers
  other calls is kept, however slow one of them is.
- **An error over 8 KB arrived over gRPC as a rate limit.** With some fifty records of a
  batch refused, gRPC dropped the answer and the caller got `RemoteRateLimited`, with
  nothing of what was wrong. It gets the 400, with the first errors and how many more.
- **An answer over 4 MB failed over gRPC**, and as a `RemoteRateLimited`: a page of
  5,000 records, which the guide suggests for an export, was enough. The client reads
  one of any size, as over HTTP. A request over the 4 MB a gRPC server reads is a
  `RemoteAPIError` with 413 in `status_code`, and no longer looks like a rate limit.
- `DjangoStore.ready()` lets go of a connection the database dropped before it asks,
  so a gRPC service is ready again when its database is.
- **A service that uses Django's ORM behind another door never recovered from a
  restart of its database.** Over gRPC, ASGI, WSGI, FastAPI and Flask each thread kept
  its dead connection, and every request it served was a 500 until the process was
  restarted. These doors now let go of a connection around each request, as Django
  does with its own. `CONN_MAX_AGE` therefore counts there too: at its default, `0`, a
  request opens a connection, where a thread used to keep one for ever.
- The versions the `grpc` extra asks for work. With `protobuf` older than 6.31 most calls
  failed, and with an older `grpcio` the asynchronous client did. A CI job
  runs the suite with the oldest of both.
- **One tenant could read the records of another.** The Django guide served
  `Product.objects.all()`, a queryset built once. If `objects` filters by the tenant of
  the request, every request got the filter of the first one. The guide and `remote
  contract draft` now pass the manager, `Product.objects`, which is asked on each
  request, and `serve()` warns of a queryset that may hold such a condition.
- What a Django model or its table refuses is a 400 by field, and was a 500: a
  `ValidationError` of `save()`, a constraint of `Meta.constraints`, a `ForeignKey` to
  a key no record has, and a decimal with more digits than its column holds. SQLite
  stored that last one, and no list of the resource could be read after it.
- `remote contract draft` wrote a path in the language of `LANGUAGE_CODE`: `/empresas/`
  or `/companies/` from the same model.
- `outbox.add()` outside a hook or an action says to use `write()`, and the guide shows
  how: the event of a view or a command of your own.
- An update with nothing left to write, because all it named was read-only, is
  answered with the record as it is. Over SQLAlchemy it was a 500, and over Django,
  with a condition or a scope, a 409. The conformance suite asks it of every store,
  with two new tests.
- `from remote_framework import *` failed where Django is not installed.
  `RemoteManager`, the Django adapter's, is no longer in `__all__`; importing it by
  name works as before.
- `remote doctor --app orders.app:app`, the app itself as gunicorn and uvicorn take
  it, was a `TypeError`. It audits what importing the module configured.
- `remote doctor` says, as a note, that a FastAPI or Flask service that verifies
  signatures remembers their nonces in each process alone. It said so only in Django.
- The guide's example left a test calling the real service: `with fake(Inventory)`
  replaces the `RemoteModel`s of a service, not the clients a FastAPI route or a
  Flask view uses.
  [Testing](docs/guide/testing.md#testing-your-own-service) shows how to replace
  those. Following the Django example, `/_health` and `/_ready` answered 401 to a
  probe.
- A service over its rate limit in another one answered its own caller with a 502,
  as if its credentials had been refused. It is a 503 with the `Retry-After` the
  other service gave, from a hook, an action or a route of your own. A 503 and an
  open circuit pass theirs on too, as the guide already said.
- An action with a parameter called `name` could be declared and served, and the
  generated client could not call it: it was a `TypeError`.
- A write that carries a name the contract does not have is refused, naming it:
  a field, one inside a message, or an action's parameter. It was ignored, so a
  typo, or a client newer than the service, lost the value without an error. The
  generated client refuses it before the request. gRPC refuses a filter newer
  than the service too, which answered every record.
- An action or a hook that raises `Conflict` answers it, once and in its own
  words. It was run again up to twenty times, as if it had lost a race for the
  record, and its reason was replaced.
- An update whose hook undid its steps because another write landed first takes
  them again under new `attempt_key()`s. It reused the first ones, so a
  reservation it had just released was answered as if it still stood, and the
  write went ahead without one.
- `bulk_create()` failed over a contract, and so did `in_bulk()` unless it was
  given a `field_name`. They work in the generated client and in both `RemoteModel`s, have
  awaited forms, and `bulk_create()` takes an idempotency key that makes the
  whole call safe to repeat.
- A filter, the key of a record and a scope take a member of the contract's
  `Enum`, as a write did: `filter(channel=Channel.WEB)` was a 400.
- A signed request for a record whose key has a space or an accent in it was
  a 401 at every door but Django's: the caller signed the path encoded and the
  service checked it decoded. The asynchronous client could not send such a key at all, signed or
  not. In FastAPI, a key with a `?` or a `#` in it is a key again.
- A record whose key has a `?`, a `#`, a `%` or a `:` in it was not found over
  HTTP: the client put the key in the URL as it was. It is encoded now, in every
  client and in `fake()`. A key with a `/` in it still needs gRPC, because an
  HTTP server decodes it before it routes. An empty key, `None`, `.` and `..`
  are a `RemoteNotFound` without a request.
- An `X-Request-Deadline-Ms` that is not a finite number is ignored, as any
  other malformed one, instead of lifting the service's own ceiling.
- `iterator()` read the whole list into memory before its first record.
- A slice of a slice (`queryset[10:20][0:5]`) asked for a negative number of
  records, or for some past the end of the first.

### Security

- **Safe by default.** The default `public` profile requires HTTPS and refuses
  private addresses; `internal` allows a private network but requires every call
  to carry an identity. Destinations are checked against SSRF and DNS
  rebinding, and the resolved address is pinned.
- **Service identity**: HMAC request signing with key rotation and replay
  protection, mutual TLS with SPIFFE IDs, and service tokens.
- **The signature covers the headers that change what a write does**, the
  `Idempotency-Key` and the condition of an update, in a second signature sent
  beside the first (`X-Signature-V2`). Services on an earlier commit keep
  working with upgraded ones, in both directions; the guide's production page
  says what each pair checks. A signer of your own that calls
  `RequestSigner.headers_for()` has to give it the request's headers.
- **A signature or a timestamp the check cannot read is refused** with a 401:
  a signature that is not ASCII was a 500, and a timestamp has to be a finite
  number. `REMOTE_MODEL_SIGNATURE_MAX_AGE` has to be one too, or the service
  does not start.
- FastAPI's `signed()` checks the query string exactly as it arrived.
- **A key is only a key.** What is in the key of a record can no longer change
  the path or the host a request goes to.
- **End-user tokens** verified at the edge (JWT and JWKS, the `jwt` extra).
- **Secrets** read from files, the environment, AWS Secrets Manager or a vault,
  re-read on rotation, and kept out of every log, `repr`, exception and report.
- **A 1 MiB limit on request bodies** by default, answered with 413.

### Resilience and observability

- Propagated deadlines, retries with jitter, a per-service circuit breaker and a
  typed exception hierarchy that says what the caller can conclude.
- Another service's failure is answered with a clear error, not a 500.
- Traces (W3C `traceparent`), client and server metrics, an OpenTelemetry
  adapter, log lines tagged with the request, and a `/_ready` probe at every
  HTTP door.

### Platform

- Python 3.10 to 3.14. Django 4.2 to 6.1 is optional: the core depends on no
  web framework.
- Type hints across the package, checked by mypy, with a `py.typed` marker.
- A documentation site whose every example runs in CI, and `llms.txt` for AI
  coding agents.
- A mixed Django and FastAPI example in `examples/django-fastapi`.

### Known limitations

What 0.5.0 does not do yet; the guide's production page has the rest.

- `.update()` and `.delete()` on a queryset issue one request per object.
