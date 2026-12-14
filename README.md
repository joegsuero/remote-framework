# django-remote-framework

**Serve and call Python microservices from one declared contract.** Django, FastAPI, Flask,
ASGI and gRPC servers, a typed client, a Django model, test fakes, OpenAPI and protobuf, all
from one `@service` class.

[![CI](https://github.com/joegsuero/django-remote-framework/actions/workflows/ci.yml/badge.svg)](https://github.com/joegsuero/django-remote-framework/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.9%20%E2%80%93%203.13-blue)](https://pypi.org/project/django-remote-framework/)
[![Django](https://img.shields.io/badge/django-4.2%20%E2%80%93%206.1-092E20)](https://pypi.org/project/django-remote-framework/)
[![License](https://img.shields.io/badge/license-MIT-green)](https://github.com/joegsuero/django-remote-framework/blob/master/LICENSE)

> **Status: 0.5.0, beta.** The API may change before 1.0; every change is in
> [CHANGELOG.md](https://github.com/joegsuero/django-remote-framework/blob/master/CHANGELOG.md).
>
> **Documentation: <https://joegsuero.github.io/django-remote-framework/>**
> (source in [`docs/guide/`](https://github.com/joegsuero/django-remote-framework/blob/master/docs/guide/); for agents, [`llms.txt`](https://github.com/joegsuero/django-remote-framework/blob/master/docs/site/llms.txt)).

---

## The problem

Every service you talk to costs you the same forty lines.

<table>
<tr>
<th align="left">Without</th>
<th align="left">With</th>
</tr>
<tr>
<td valign="top">

```python
import requests

def cheap_products_in_stock():
    results, url = [], f"{BASE}/products/"
    params = {
        "price__lt": 100,
        "stock__gt": 0,
        "ordering": "name",
        "limit": 100,
    }
    while url:
        for attempt in range(3):
            try:
                r = requests.get(
                    url,
                    params=params,
                    headers=AUTH_HEADERS,
                    timeout=30,
                )
                break
            except requests.Timeout:
                if attempt == 2:
                    raise
        r.raise_for_status()
        payload = r.json()
        results += payload["results"]
        url, params = payload.get("next"), None
    return results

# ...and again for every other endpoint,
# and no way to test it without mocking
# HTTP bytes.
```

</td>
<td valign="top">

```python
Product.objects.filter(
    price__lt=100,
    stock__gt=0,
).order_by("name")[:100]
```

And in your tests, no HTTP at all:

```python
with mock_remote_model(Product, seed_data=[
    {"id": 1, "name": "Widget",
     "price": 9.99, "stock": 100},
]):
    assert Product.objects.filter(
        price__lt=10).count() == 1
```

</td>
</tr>
</table>

---

## Install

```bash
pip install "django-remote-framework[django]"   # RemoteModel and the Django middlewares
```

Django is an extra: the contract, the HTTP client, the security and resilience
layers and `remote doctor` work without it, so a service written in another
framework can install the bare package. Optional extras:

```bash
pip install "django-remote-framework[server]"   # DRF server and mixin for the producing side
pip install "django-remote-framework[fastapi]"  # serve and call contracts from FastAPI
pip install "django-remote-framework[jwt]"      # JWT authentication
pip install "django-remote-framework[otel]"     # OpenTelemetry traces and metrics
```

---

## Quickstart

**1. Point at the service** — `settings.py`:

```python
REMOTE_MODEL_BASE_URL = "https://catalog.internal/api/v1"
REMOTE_MODEL_AUTH_METHOD = "token"
REMOTE_MODEL_AUTH_CONFIG = {"token": os.environ["CATALOG_TOKEN"]}
```

**2. Declare the resource** — `models.py`:

```python
from django.db import models
from remote_framework.models import RemoteModel


class Product(RemoteModel):
    name = models.CharField(max_length=100)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    stock = models.IntegerField(default=0)

    remote_endpoint = "products/"      # a class attribute, not Meta

    class Meta:
        managed = False                # nothing is stored locally
```

**3. Query it like any other model:**

```python
Product.objects.filter(price__lt=100, stock__gt=0).order_by("name")[:10]
Product.objects.exclude(category="discontinued")
Product.objects.get(id=42)
Product.objects.count()
Product.objects.values_list("name", flat=True)

product = Product.objects.get(id=42)
product.price = 89.99
product.save(update_fields=["price"])     # PATCH /products/42/
product.delete()                          # DELETE /products/42/
```

---

## Testing without mocking HTTP

A contract generates its own fake: the server's code, serving from memory, in
process. The client reaches it through its real HTTP backend with only the
socket replaced, so a query production would refuse is refused here too:

```python
from remote_framework.testing import fake

with fake(Catalogo, seed={"Producto": [{"id": 1, "nombre": "eje", ...}]}) as catalogo:
    assert Producto.objects.filter(nombre="eje").count() == 1
    assert catalogo.calls[-1].path == "/v1/productos/"
```

It attaches to every `RemoteModel` whose `remote_service` is the service's
name; `catalogo.attach(Model)` points any other at it. The older
`mock_remote_model` below interprets filters itself and is kept for one
version.

This is the part worth staying for. `MockBackend` is a full in-memory
implementation of the backend contract: filtering, ordering, pagination and
CRUD, plus a log of every call made. Your tests exercise the same query code
your views run, with no HTTP layer to mock and nothing to re-record when the
remote service changes shape.

```python
from remote_framework.testing import mock_remote_model


def test_only_cheap_items_in_stock_are_offered():
    with mock_remote_model(Product, seed_data=[
        {"id": 1, "name": "Widget", "price": 9.99, "stock": 100},
        {"id": 2, "name": "Gadget", "price": 24.99, "stock": 0},
    ]) as backend:

        offered = Product.objects.filter(price__lt=10, stock__gt=0)

        assert [p.name for p in offered] == ["Widget"]
        assert backend.get_call_log()[0]["operation"] == "list"
```

Compare that to `responses` or `httpretty`, where you assert on URLs and JSON
bodies and every change to the remote service breaks the fixture rather than
the test.

---

---

## The producing side

The same library installs on the service that *publishes* the data. The mixin
turns a DRF ViewSet into an endpoint this client understands — the `field__lookup`
filter syntax, `exclude__` negation, and LimitOffset pagination.

```python
from rest_framework import viewsets
from remote_framework.mixins import RemoteFrameworkMixin


class ProductViewSet(RemoteFrameworkMixin, viewsets.ModelViewSet):
    queryset = Product.objects.all()
    serializer_class = ProductSerializer

    # Explicit whitelist. Required: these fields become filterable,
    # searchable and orderable by any client.
    remote_fields = ["name", "price", "stock", "category"]

    # Optional: narrow one capability. Sorting by an unindexed column
    # is a denial-of-service vector, so keep this list short.
    remote_ordering_fields = ["name", "price"]
```

`remote_fields` is not optional by accident. Anything you list can be filtered
on, and filtering on a value lets a client infer it one lookup at a time.
Omitting the whitelist raises `ImproperlyConfigured` rather than quietly
exposing every column.

Requires the `server` extra.

### Serving a contract

A service declared with `@service` (see the roadmap below) can be served
directly, with no ViewSet to write:

```python
from remote_framework.server import serve

urlpatterns = [
    path("api/", include(serve(Catalogo, Producto=Producto.objects.all()))),
]
```

It serves the operations the contract declares and answers 405 to the rest,
and it reads the query string exactly as the contract declares it: an
undeclared, repeated or ill-typed filter is a 400 naming what can be used,
never silently ignored. Every record is checked against the contract before
it is sent; one that breaks it is a 500 and a log line, not an answer a
client would misread. `serve()` refuses to start on a model it could not
honour -- a column that admits NULL for a field the contract says is never
null, a column longer than the contract's `max_length` -- rather than failing
on the first request. What a write requires comes from the contract, not the
model: a field is required on create unless it is `Optional`, has a
`Field(default=...)` or is `Field(read_only=True)`, and the primary key is the
server's to assign unless declared `Field(pk=True, read_only=False)`. Every
`list` answers a page -- 100 records unless the resource says
`page_size=...`, never more than `max_page_size` -- and the client follows the
pages until the answer is whole, asking for each with its own parameters
rather than following the URL the server names. The client is generated from
the same contract (below); a hand-written `RemoteModel` still works too.

### A Django model from the contract

```python
from remote_framework.models import RemoteModel
from inventario.contrato import Inventario

class Existencia(RemoteModel, contract=Inventario.Existencia):
    class Meta:
        verbose_name_plural = "existencias"

Existencia.objects.filter(sku__in=["A-1", "B-2"])   # refused before sending if undeclared
existencia = Existencia.objects.get(pk="A-1")       # by key; a 404 is DoesNotExist
existencia.reservar(cantidad=2)                     # an action is a method
```

The Django fields, the key, the endpoint (with the version) and the service
come from the contract, so a `ModelForm` shows the writable fields with their
choices and defaults, and names what the contract rules out next to each
field. The model uses its service's transport -- gRPC if `REMOTE_SERVICES`
says so -- and checks a filter, an ordering, a write or an action's
parameters before any request, as the generated client does. The class body
holds `Meta`, methods and configuration; a field declared there is refused
when the module is imported, because it could only contradict the contract.
A list or a message is a `JSONField` holding its wire form.

### Enumerations and lists

```python
class Pedido(Resource, operations=["list", "get", "create"]):
    id: int = Field(pk=True)
    estado: Literal["abierto", "cerrado"] = Field(default="abierto", filterable=True)
    etiquetas: list[str] = Field(default=[])
```

A reference to another resource of the same service is a field of its key's
type: `categoria: int = Field(ref="Categoria")`. It travels as the key, never
as a nested record, and in Django it can be a `ForeignKey`.

An `Enum` works too and is reduced to its values. An enumeration is filtered
by equality only; a list is neither filtered, searched nor ordered, since what
"contains" means for a list differs between databases. In Django a list is a
`JSONField`.

### Messages

```python
class Linea(Message):
    producto: int = Field(ref="catalogo.Producto")
    cantidad: int = Field(ge=1)
    precio: Decimal = Field(default=Decimal("0"))

class Cotizacion(Message):
    total: Decimal
    lineas: list[Linea]

class Pedido(Resource, operations=["get", "create"]):
    id: int = Field(pk=True)
    lineas: list[Linea]
    envio: Optional[Direccion] = Field(default=None)

    @action()
    def cotizar(self, recargo: Decimal = Decimal("0")) -> Cotizacion: ...
```

A `Message` is a structure without identity: fields and their rules, no key,
no URL. It can be a field, an action parameter or what an action answers. It
is written whole and stored in a JSON column (a `JSONField` in Django), so it
is not filtered by what is inside. Every server judges it field by field and
names the element that fails (`element 1: cantidad: less than its minimum of
1 (ge)`); the generated client answers `Linea(...)` instances and accepts
them or plain dicts. An action that answers a message returns it, or
`(changes, message)` when it also changes the record.

### Constraints and initial values

```python
class Existencia(Resource, operations=["list", "get", "create", "update"]):
    sku: str = Field(pk=True, read_only=False, pattern=r"^[A-Z]{3}-[0-9]+$")
    cantidad: int = Field(ge=0)
    precio: Decimal = Field(gt=Decimal("0"), le=Decimal("9999.99"))
    reservada: int = Field(read_only=True, initial=0)

    @action()
    def reservar(self, cantidad: Annotated[int, Field(ge=1)]) -> "Existencia": ...
```

`ge`, `gt`, `le`, `lt`, `min_length` and `pattern` are checked by every server
on every write and action parameter (a 400 naming the field), on every answer
before it leaves, and by the generated client before it sends -- which raises
the same `RemoteValidationError` the server would, with no request made. They
are exported to OpenAPI (`minimum`, `exclusiveMaximum`, `pattern`...), and
`remote contract diff` calls a tighter one on a written field breaking.
`initial` is where a server-set field starts: every create stores it, so no
table default or fake `generate=` repeats it.

### Actions

Business verbs that are not CRUD are methods of the resource:

```python
class Pedido(Resource, operations=["list", "get"]):
    id: int = Field(pk=True)
    estado: Literal["abierto", "cancelado"]

    @action(idempotent=True)
    def cancelar(self, motivo: str) -> "Pedido": ...
```

They are served at `POST /v1/pedidos/{id}/cancelar/`. A server is given each
implementation, `fn(record, **params)`, which returns the changes to store,
and refuses to start without one. The generated client calls
`catalogo.Pedido.cancelar(7, motivo="...")` (or `await ...acancelar(...)`),
with an `Idempotency-Key` only when the action is idempotent -- which is what
lets it be retried.

Any write becomes safe to retry with a key of your own, derived from what
makes it one write:

```python
inventario.Existencia.reservar("TRN-1", cantidad=2, idempotency_key=f"pedido-{pedido.id}")
```

Every server this library generates keeps the answer to a keyed `create` or
action, and answers a repeat with it instead of running it again: a timeout
followed by a retry reserves once. The default store is per process; behind
several workers pass `idempotency=DjangoCacheIdempotencyStore()` to the door.

What happens on a write lives next to the actions, as hooks: after the
contract has checked the request, before the store. A generator hook
compensates: what follows its `yield` runs after the write, and receives the
exception if the write failed.

```python
def crear_pedido(values):
    producto = catalogo.Producto.get(values["producto"])
    inventario.Existencia.reservar(producto.sku, cantidad=values["cantidad"])
    try:
        yield dict(values, sku=producto.sku, total=producto.precio * values["cantidad"])
    except Exception:
        inventario.Existencia.liberar(producto.sku, cantidad=values["cantidad"])
        raise

wsgi_app(Pedidos, {"Pedido": store}, authenticate=signed(),
         hooks={"Pedido": {"create": crear_pedido}})
```

Another service's error escaping a hook or an action is answered for you: its
400 is this request's 400 with its errors by field, its 409 a 409; down or cut
by the breaker, a 503; out of time, a 504; anything else, a 502. In a FastAPI
app, `install_error_handlers(app)` does the same for your own routes.

An action never loses a concurrent write: the changes are written only if the
record is still what the implementation saw, and otherwise the whole read,
decide, write runs again (`REMOTE_MODEL_ACTION_CONFLICT_RETRIES`, 3) before a
409. Two reservations of the last unit cannot both succeed. Like a database
transaction's body, an implementation may therefore run more than once: what
it does besides returning the changes has to be safe to repeat.

### Deprecation

`Field(deprecated="use precio_neto")` marks a field on its way out; the
generated client warns once when it is used, and `remote contract diff` fails
on removing a field that was never deprecated -- even across a major version.
`@service(name=..., version="v1", deprecated="use v2", sunset="2027-06-30")`
makes every answer carry `Deprecation` and `Sunset`, and the HTTP client warns
once per host when it sees them.

### The client a contract generates

```python
from remote_framework.client import client

catalogo = client(Catalogo)                  # URL and keys from REMOTE_SERVICES["catalogo"]
for producto in catalogo.Producto.objects.filter(precio__lt=Decimal("10")):
    producto.precio                          # a Decimal: records are Catalogo.Producto
catalogo.Producto.get(7)
catalogo.Producto.create(nombre="eje", precio=Decimal("2.50"))
```

No Django needed. A filter, an ordering or an operation the contract does not
declare raises `InvalidFilter` before any request is made, and values come
back as their contract types. A fake hands out its own: `fake(Catalogo).client()`.
`catalogo.Producto.objects.search("martillo acero")` searches the
`searchable` fields; `catalogo.ping()` asks the service's health route
through the same policy as a call. `client(Catalogo, asynchronous=True)` is
awaited throughout: `async for`, `aget`, `acreate`, `aupdate`, `adelete`,
`aact`.

### gRPC

The same contract, the same client, over gRPC (`[grpc]` extra). The messages
are built from the contract in memory: there is no `protoc` and no generated
code to keep in step.

```bash
remote contract lock contracts.inventario:Inventario    # writes inventario.v1.lock.json; commit it
remote export --proto contracts.inventario:Inventario    # a .proto for other languages
```

```python
from remote_framework.grpc_server import grpc_server

server = grpc_server(Inventario, {"Existencia": store}, "0.0.0.0:9002",
                     credentials=grpc.ssl_server_credentials(...),
                     authenticate=signed(), actions=ACTIONS)
```

```python
REMOTE_SERVICES = {"inventario": {"url": "grpcs://inventario:9002", "signing_key": ...}}
inventario = client(Inventario)          # the scheme picks gRPC; nothing else changes
```

The protobuf field numbers come from the committed lock: a number never
changes, and a removed field's is reserved for good. Without a lock, or with
one behind the contract, neither side starts (`remote contract lock --check`
is the CI step). The gRPC backend is the HTTP backend with another transport,
so retries, the circuit breaker, deadlines, auth, request signing, traces and
metrics are the same code; the signature covers the gRPC method and the
message. The destination is validated and the channel dials the approved
address; under `internal` the environment's proxy is not used. `grpcs://` is
TLS and mTLS; `grpc://` is plaintext and refused where the profile requires
HTTPS. A SPIFFE requirement on the peer, or TLS verification turned off, is
refused rather than degraded. Every door answers the standard
`grpc.health.v1.Health/Check`, unauthenticated, for Kubernetes' gRPC probes.

### Serving a contract without Django

The same contract is served by an ASGI or a WSGI application, over any store:

```python
from remote_framework.asgi import asgi_app
from remote_framework.handler import MemoryStore
from remote_framework.serving import signed

app.mount("/api", asgi_app(Catalogo, {"Producto": store}, authenticate=signed()))
```

In a FastAPI app, `remote_framework.fastapi.contract_router` gives an
`APIRouter` instead (`[fastapi]` extra): its routes are FastAPI's own, so
`Depends` authenticates them and `/docs` describes them, and a route calls
another service through `Depends(remote_client(Inventario))`:

```python
from fastapi import Depends, FastAPI
from remote_framework.fastapi import contract_router, remote_client

app = FastAPI()
app.include_router(contract_router(Catalogo, {"Producto": store},
                                   dependencies=[Depends(api_key)]), prefix="/api")

@app.get("/escaparate")
async def escaparate(inventario=Depends(remote_client(Inventario))):
    return [i.sku async for i in inventario.Existencia.objects.filter(cantidad__gt=0)]
```

`wsgi_app` is the same for Flask or any WSGI server. To serve from a database
without Django, `remote_framework.sqlalchemy_store.SQLAlchemyStore(Catalogo.Producto,
table, engine)` is a store over a SQLAlchemy Core table (`[sqlalchemy]` extra),
checked against the contract when it is built. A door has to be told how
to authenticate callers -- `signed()` checks request signatures -- or told
`anonymous=True` in so many words; with neither it refuses to start. It
installs the caller's deadline, correlation id and trace as the Django
middlewares do. A `Store` is five methods; `MemoryStore` is one and
`remote_framework.server.DjangoStore` another. In FastAPI,
`Depends(remote_framework.fastapi.signed())` checks the same signatures. Every
door also answers `GET <mount>/_health` without authentication, for liveness
probes.

Without Django settings, configure the library once at startup:

```python
from remote_framework import configure

configure(REMOTE_MODEL_SECURITY_PROFILE="internal",
          REMOTE_SERVICES={"catalogo": {"url": "https://catalogo/api", "signing_key": ...}})
configure(from_env=True)     # or every setting read from the environment, by its name
```

A misspelt setting is an error naming the closest real one, here and in
`RemoteSettings`; it is never ignored.

---

## Configuration

All settings are read from Django's `settings.py` when Django is configured,
and fall back to the defaults below otherwise.

| Setting | Default | Meaning |
|:--|:--|:--|
| `REMOTE_MODEL_BASE_URL` | `''` | Base URL of the remote service. Required. |
| `REMOTE_MODEL_BACKEND` | `'http'` | Transport backend. |
| `REMOTE_MODEL_SECURITY_PROFILE` | `'public'` | `public`, `internal` or `dev`. See below. |
| `REMOTE_MODEL_TIMEOUT` | `30` | Per-request timeout, in seconds. |
| `REMOTE_MODEL_MAX_RETRIES` | `3` | Retries on network failure, idempotent methods only. |
| `REMOTE_MODEL_RETRY_BACKOFF` | `0.5` | Backoff base in seconds, with full jitter. |
| `REMOTE_MODEL_RETRY_BACKOFF_MAX` | `30` | Ceiling for that base. |
| `REMOTE_MODEL_PROPAGATE_CONTEXT` | `True` | Send tenant, user and correlation id to the callee. |
| `REMOTE_MODEL_TENANT_HEADER` | `X-Tenant-Id` | |
| `REMOTE_MODEL_USER_HEADER` | `X-User-Id` | |
| `REMOTE_MODEL_CORRELATION_HEADER` | `X-Correlation-Id` | Also echoed on the response. |
| `REMOTE_MODEL_TRUST_IDENTITY_HEADERS` | `False` | Believe an inbound identity header. Only behind a gateway that re-sets it. |
| `REMOTE_MODEL_BACKEND_CACHE_SIZE` | `32` | Differently-configured backends kept alive per model. |
| `REMOTE_MODEL_DEADLINE` | `None` | Budget for an inbound request, in seconds. Needs the middleware. |
| `REMOTE_MODEL_DEADLINE_HEADER` | `X-Request-Deadline-Ms` | Header carrying the remaining budget. |
| `REMOTE_MODEL_PROPAGATE_DEADLINE` | `True` | Send the remaining budget to the callee. |
| `REMOTE_MODEL_PROPAGATE_TRACE` | `True` | Send `traceparent` so the callee joins the same trace. |
| `REMOTE_MODEL_INSTRUMENTATION` | `None` | Dotted path to the sink that receives spans and metrics. |
| `REMOTE_MODEL_CIRCUIT_BREAKER` | `True` | Stop calling a service that keeps failing. |
| `REMOTE_MODEL_CIRCUIT_FAILURE_THRESHOLD` | `5` | Consecutive failures before the circuit opens. |
| `REMOTE_MODEL_CIRCUIT_RESET_TIMEOUT` | `30` | Seconds before one trial request is allowed. |
| `REMOTE_MODEL_MAX_REDIRECTS` | `5` | Redirects to follow. Every hop is revalidated. |
| `REMOTE_MODEL_PIN_ADDRESS` | `True` | Connect to the address that was validated, not to a second lookup. |
| `REMOTE_MODEL_TRUST_ENV_PROXIES` | `None` | Use the environment's proxy. `None` = the profile decides: no under `internal`, yes elsewhere. |
| `REMOTE_MODEL_TLS_CLIENT_CERT` | `None` | Client certificate presented for mTLS. May hold the key too. |
| `REMOTE_MODEL_TLS_CLIENT_KEY` | `None` | Private key, when it lives in its own file. |
| `REMOTE_MODEL_TLS_CA_BUNDLE` | `None` | CA bundle (file or directory) used to verify the peer. |
| `REMOTE_MODEL_TLS_VERIFY` | `True` | `False` is refused outside the `dev` profile. |
| `REMOTE_MODEL_SPIFFE_TRUST_DOMAIN` | `None` | Require the peer's SPIFFE ID to come from this trust domain. |
| `REMOTE_MODEL_SPIFFE_ALLOWED_IDS` | `None` | Exact SPIFFE IDs the peer may present. |
| `REMOTE_MODEL_TOKEN_FILE` | `None` | File the platform rewrites with a short-lived token. |
| `REMOTE_MODEL_TOKEN_SOURCE` | `None` | Dotted path to a callable that returns a token. |
| `REMOTE_MODEL_TOKEN_AUDIENCE` | `None` | Audience the token must carry, or it is not sent. |
| `REMOTE_MODEL_TOKEN_LEEWAY` | `30` | Seconds before expiry at which a token is replaced. |
| `REMOTE_MODEL_SIGNING_KEY` | `None` | Shared secret for signing outbound requests. |
| `REMOTE_MODEL_SIGNING_KEY_ID` | `None` | Key id sent with the signature. |
| `REMOTE_MODEL_SIGNING_KEYS` | `None` | Answering side: `{key id: secret}`. |
| `REMOTE_MODEL_SIGNATURE_MAX_AGE` | `300` | How old an inbound signature may be. |
| `REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES` | `None` | Paths that require a signature. Default: all. |
| `REMOTE_MODEL_SIGNATURE_NONCE_STORE` | `None` | Dotted path to a replay store. Default is per process. |
| `REMOTE_MODEL_AUTH_METHOD` | `'none'` | `none`, `token`, `basic`, `jwt`, `oauth2`, `service_token`. |
| `REMOTE_MODEL_AUTH_CONFIG` | `{}` | Credentials for the chosen method. |
| `REMOTE_MODEL_REQUIRE_HTTPS` | profile | Overrides the profile when set explicitly. |
| `REMOTE_MODEL_ALLOWED_HOSTS` | `None` | Host allowlist. `None` means every host. |
| `REMOTE_SERVICES` | `None` | One section per service called. See below. |

### Async

```python
from remote_framework.backends.async_http import AsyncHttpBackend
from remote_framework.client import client

catalogo = client(Catalogo, backend=AsyncHttpBackend(config=service_settings("catalogo")))
async for producto in catalogo.Producto.objects.filter(precio__lt=Decimal("10")):
    ...
await catalogo.Producto.objects.acount()
```

The same policy as the synchronous backend -- retries, circuit breaker,
deadline, signing -- driven over `httpcore` (`pip install
"django-remote-framework[async]"`). The connection is pinned to the address the
validator approved and the peer's SPIFFE identity is checked after the
handshake, exactly as in the synchronous transport; no proxy is ever used.

### Several calls at once

```python
from remote_framework.concurrency import fan_out, capture, restore

productos, total = fan_out(lambda: list(Producto.objects.filter(activo=True)),
                           lambda: Pedido.objects.count())
```

Each call runs in a thread under a copy of the caller's context: the same
deadline, tenant and trace. Across a task queue, `capture()` the context where
the task is enqueued and `with restore(captured):` in the worker. Backend
overrides and extra headers never travel: they can hold credentials.

### Several services

A process that calls several services gives each one its own section, keyed
by the service's name. Each key is a setting above, lower-case and without the
prefix, plus `url` and `profile`; whatever a section leaves out comes from the
global settings.

```python
REMOTE_SERVICES = {
    "catalogo": {"url": "https://catalogo.internal/api", "profile": "internal",
                 "auth_method": "service_token", "token_audience": "catalogo",
                 "signing_key": EnvSecret("CATALOGO_SIGNING_KEY")},
    "facturacion": {"url": "https://facturacion.internal/api",
                    "profile": "internal", "auth_method": "token",
                    "api_token": EnvSecret("FACTURACION_TOKEN"),
                    "signing_key": EnvSecret("FACTURACION_SIGNING_KEY")},
}

class Producto(RemoteModel):
    remote_service = "catalogo"
    ...
```

The point is the secrets: one signing key or token per pair of services, so
that whoever compromises one destination cannot sign requests to the others.
A misspelt key is an error rather than a silent fallback to the global value,
and a model naming a service with no section refuses to build instead of
sending its requests to `REMOTE_MODEL_BASE_URL`. `remote doctor` audits each
service and warns when one credential is inherited by several destinations.

### Security profiles

Where your services live is one decision, not four switches. Declare it once:

```python
REMOTE_MODEL_SECURITY_PROFILE = "internal"
```

| | `public` | `internal` | `dev` |
|:--|:--|:--|:--|
| HTTPS required | yes | no — the mesh encrypts | no |
| Private ranges (`10.x`, `192.168.x`) | blocked | **allowed** | allowed |
| Loopback | blocked | blocked | allowed |
| Link-local & cloud metadata | **always blocked** | **always blocked** | **always blocked** |
| Caller identity required | no | **yes** | no |
| Proxy from the environment (`HTTPS_PROXY`…) | used | **ignored** | used |

`internal` is the profile for service-to-service traffic on a pod network or a
VPC. It allows plain HTTP because the mesh already provides transport security
— and for exactly that reason it refuses `REMOTE_MODEL_AUTH_METHOD = "none"`:
if the transport carries no identity, the request has to.

Every profile blocks link-local addresses and metadata hostnames
(`169.254.169.254`, `metadata.google.internal`), because no legitimate use of
this library needs them and they are the standard SSRF target. Destinations are
checked **after DNS resolution**, so a name pointing at a private host is caught
too, as are the obfuscated notations of an address (`http://2130706433/` is
`127.0.0.1`). Redirects are followed manually and revalidated hop by hop.

Resolution happens **once**, and the connection is made to the address that was
approved. Checking a name and then handing that same name to the socket layer
leaves the two lookups free to disagree: an attacker who controls DNS for a
name answers the first query with a public address that passes every check, and
the second — milliseconds later — with `169.254.169.254`. That is DNS
rebinding, and validating the name more carefully does not close it. The
hostname is still what builds the `Host` header, what TLS sends as SNI and what
the certificate is verified against; only the TCP destination is fixed. A name
with several records keeps its failover. Traffic through a proxy cannot be
pinned, because the proxy, not this process, resolves the origin: that is why
`internal` ignores the environment's proxy, and refuses one passed explicitly,
unless `REMOTE_MODEL_TRUST_ENV_PROXIES = True` says otherwise.

Any of these can be overridden per model:

```python
class Product(RemoteModel):
    remote_base_url = "https://catalog.internal/api/v1"
    remote_endpoint = "products/"
    remote_auth_method = "jwt"
    remote_timeout = 5
    remote_max_retries = 2
```

Keep credentials in the environment, not in `settings.py`.

### mTLS and workload identity

A bearer token proves that whoever holds it once obtained it. A client
certificate proves that the process on the other end holds a private key it
never sent anywhere. On a pod network that difference is the security model,
which is why the `internal` profile accepts a client certificate as the
identity it demands:

```python
REMOTE_MODEL_SECURITY_PROFILE = "internal"
REMOTE_MODEL_TLS_CLIENT_CERT = "/run/spiffe/svid.pem"   # key may be in here
REMOTE_MODEL_TLS_CLIENT_KEY = "/run/spiffe/svid.key"
REMOTE_MODEL_TLS_CA_BUNDLE = "/run/spiffe/bundle.pem"
```

Paths are checked when the backend is built, so a typo is a
`ConfigurationError` naming the path — not an opaque `SSLError` on the first
request of the night. `REMOTE_MODEL_TLS_VERIFY = False` is refused outside the
`dev` profile: unverified TLS accepts any host that can answer, and the error
points at a CA bundle instead.

**Certificates rotate.** A SPIFFE SVID is short-lived by design and SPIRE
rewrites it on disk roughly hourly. `requests` reads the certificate path on
every request, but the handshake happens once per *connection*, so a pooled
connection goes on presenting the certificate it was opened with until that one
expires and every call starts failing — with the files on disk perfectly fresh
and nothing in the configuration changed. The backend notices the material
moved and drops the pool.

**Verifying who answered.** A SPIFFE ID lives in the certificate's URI SAN, and
ordinary TLS verification does not look there — it matches a hostname against
the DNS SANs, which a workload certificate often does not have at all:

```python
REMOTE_MODEL_SPIFFE_TRUST_DOMAIN = "prod.example"
# or, to pin one exact peer:
REMOTE_MODEL_SPIFFE_ALLOWED_IDS = ["spiffe://prod.example/ns/default/sa/catalog"]
```

Configuring this **replaces** the hostname check rather than relaxing it: the
connection is refused unless the peer presents a verified SVID that matches,
and the request is never sent to a peer that fails. Turning the name check off
without putting an identity check in its place would be a downgrade; doing both
together is not.

What this does not do is talk to the SPIFFE Workload API — fetching an SVID
over the agent's gRPC socket needs a gRPC stack this library does not carry.
The file-based mode is what a SPIFFE Helper sidecar produces, and it is how
most deployments feed certificates to a process that is not SPIFFE-aware.

### Service tokens

A long-lived secret in `settings.py` is a credential with no expiry and no
audience: whoever reads it once can use it anywhere, forever. A service token
is minted for one caller, one audience and a few minutes:

```python
REMOTE_MODEL_AUTH_METHOD = "service_token"
REMOTE_MODEL_TOKEN_FILE = "/var/run/secrets/tokens/catalog"   # k8s rewrites it
REMOTE_MODEL_TOKEN_AUDIENCE = "catalog"
```

`REMOTE_MODEL_TOKEN_SOURCE` takes a dotted path to a callable instead, for any
flow this library does not implement — an OAuth2 exchange, a vault read.

**The audience is checked before the token leaves.** A token minted for the
catalog service, attached to a request to billing, hands billing a credential
it can replay against catalog. Nothing looks wrong at either end; the confused
deputy is the client. A token whose `aud` does not contain the configured
audience is not sent, and neither is one that carries no audience at all.

**Refresh happens before expiry, not after** — otherwise every rotation has a
window of failures, widened by whatever clock skew exists with the issuer — and
**one thread refreshes at a time**, because a stampede of concurrent refreshes
can invalidate a rotating credential for all of them. A thread that still holds
a usable token is never held up by someone else's refresh.

Reading claims from the token is not verification and does not pretend to be:
it is base64 and JSON, applied to a credential this process already holds. The
signature is the callee's to check, and it has the key.

### Signed requests

A token says who is calling. A signature says that *this* request is the one
they made — same method, same path, same body. Where TLS terminates at an
ingress and the last hop is plain HTTP, that is a different guarantee from the
one mTLS gives.

```python
# calling side
REMOTE_MODEL_SIGNING_KEY = env("ORDERS_SIGNING_KEY")
REMOTE_MODEL_SIGNING_KEY_ID = "orders"

# answering side
MIDDLEWARE = ["remote_framework.middleware.RemoteSignatureMiddleware", ...]
REMOTE_MODEL_SIGNING_KEYS = {"orders": env("ORDERS_SIGNING_KEY")}
REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES = ["/api/internal/"]
```

A signature on its own is replayable: capture a valid signed request and it
stays valid forever. So every signature carries a timestamp and a nonce, and
the verifier refuses anything stale or anything it has already seen. The two
are not separable here — a verifier that only checks the HMAC accepts replays,
and that is the mistake worth designing out.

The default nonce store is per process, so behind several workers a replay can
land on a worker that has not seen it. Point
`REMOTE_MODEL_SIGNATURE_NONCE_STORE` at
`remote_framework.signing.DjangoCacheNonceStore` and the check becomes shared,
as good as the cache backend behind it.

The **host is not signed**: a caller sees a URL, a server sees a `Host` header,
and every proxy between them may rewrite it. The consequence is worth stating
plainly — a signing key authorises whoever holds it, so one key belongs to
exactly one pair of services.

### Secrets

A setting that holds a secret can hold a *reference* to one instead, so the
key material stays out of the repository and out of every image built from
it:

```python
from remote_framework.secret import AWSSecret, EnvSecret, FileSecret, VaultSecret

REMOTE_MODEL_SIGNING_KEY = VaultSecret('orders/signing', key='current')
REMOTE_MODEL_SIGNING_KEYS = {
    'billing': FileSecret('/var/run/secrets/billing-signing-key'),
}
REMOTE_MODEL_AUTH_CONFIG = {'token': EnvSecret('CATALOG_API_TOKEN')}
```

| Reference | Reads from | Re-read after |
|:--|:--|:--|
| `EnvSecret(name)` | an environment variable | every read |
| `FileSecret(path)` | a file, e.g. a mounted Kubernetes secret | 5 s |
| `VaultSecret(path, key=...)` | HashiCorp Vault KV v1/v2, via `VAULT_ADDR` / `VAULT_TOKEN` | 5 min |
| `AWSSecret(secret_id, key=None)` | AWS Secrets Manager (`pip install "django-remote-framework[aws]"`) | 5 min |

References are objects, not `'env:NAME'` strings, so a password that happens
to start with `env:` can never be looked up by mistake. Their `repr` names
the source and never the value.

A reference that cannot be read fails when the backend or the signature
middleware is built -- at startup, as a `ConfigurationError` naming it. After
that, a failed re-read keeps serving the last good value and logs a warning:
an outage of the secret store does not become an outage of every service
that reads from it.

The signer and the verifier resolve their key on every request, through the
cache, so a rotated signing key takes effect within one re-read interval
without restarting anything. Auth-method credentials are read once, when the
backend is built.

### Retries

A network failure tells you nothing about whether the server processed the
request. Retrying a `POST` on that basis is how one order becomes two, so:

- `GET`, `HEAD`, `OPTIONS`, `TRACE`, `PUT` and `DELETE` are retried.
- `POST` and `PATCH` are **not** — unless you send an `Idempotency-Key` header,
  which asserts the server deduplicates by it. Every server this library
  generates does.
- Backoff is exponential with **full jitter**: the delay is drawn from
  `[0, base * 2**attempt]`, not fixed. A fixed delay re-synchronises every
  client that failed together, which is a retry storm with extra steps.
- Security refusals are never retried. A blocked destination stays blocked.

### Request context

The backend is cached on the manager, which Django builds once per model per
process. That is right when configuration is global — one connection pool,
reused — and wrong the moment it varies per request, because then every tenant
shares one base URL and one token.

```python
from remote_framework import request_context

with request_context(tenant='acme', user_id=str(request.user.pk)):
    Product.objects.all()
```

Two different things ride along, and they behave differently on purpose:

- **Identity and correlation** (`tenant`, `user_id`, `correlation_id`, plus any
  `headers=`) travel to the callee as headers. They change nothing about how
  the request is built, so they need no backend of their own.
- **Backend overrides** change how the backend is *constructed*, so a context
  that sets them gets its own instance, cached under its own key:

```python
with request_context(tenant='acme',
                     backend={'base_url': 'https://acme.internal/api/',
                              'auth_config': {'token': tenant_token}}):
    Product.objects.all()          # its own session, its own pool
```

With no overrides the key is constant, so you get the single cached backend you
always had — same object, same connection pool. The cache is bounded by
`REMOTE_MODEL_BACKEND_CACHE_SIZE` and evicts least-recently-used, because each
entry owns a connection pool.

To populate the context from the incoming request:

```python
MIDDLEWARE = [
    'remote_framework.middleware.RemoteContextMiddleware',
    'remote_framework.middleware.RemoteDeadlineMiddleware',
    ...
]
```

It reads `request.user` and `request.tenant`, and generates a correlation id
when the caller did not send one (echoing it back on the response, so a caller
can quote it in a bug report). Override `get_user_id`, `get_tenant` or
`get_backend_overrides` on a subclass to read them from wherever your project
keeps them.

**What it will not do is believe an identity header.** A deadline header is
safe to adopt: the worst a caller can do is shorten its own budget. `X-User-Id:
1` is an impersonation primitive for any service that takes it at face value,
so identity comes from what this process actually authenticated.
`REMOTE_MODEL_TRUST_IDENTITY_HEADERS = True` turns that off, and is correct
exactly when a gateway or mesh in front strips those headers and re-sets them
from a verified identity.

### Deadlines

`REMOTE_MODEL_TIMEOUT = 30` does not mean a request finishes in 30 seconds. It
means *each hop* gets 30. A page that calls three services, each retrying twice
with backoff, is a two-minute page under a thirty-second timeout — and the user
left long ago, while every one of those services is still working on an answer
nobody will read.

A deadline is one budget for the whole operation:

```python
from remote_framework import deadline

with deadline(2.0):
    products = Product.objects.filter(active=True)
    prices = Price.objects.filter(sku__in=[p.sku for p in products])
```

Both calls share the two seconds. If listing products takes 1.9s, the price
lookup gets 0.1s, not another 30. Concretely, the budget:

- clamps every socket timeout to whatever is left, so it binds instead of
  merely advising;
- ends the retry loop when the backoff no longer fits — sleeping out the
  remainder only to fail is worse than failing now;
- refuses to send at all once spent, raising `DeadlineExceeded`, which — like
  `CircuitOpen` — promises **nothing reached the network**. A deadline that
  expires mid-flight surfaces as `RemoteTimeout` instead, because then the
  server may well have done the work;
- travels to the callee as remaining milliseconds in `X-Request-Deadline-Ms`.

Nesting can only ever **shrink** a budget, which is what makes `with
deadline(...)` safe to write inside a function that does not know its caller:

```python
with deadline(5.0):
    with deadline(30.0):      # still 5 seconds
        ...
    with deadline(None):      # opt out, for work that outlives the request
        ...
```

To make the budget cross into *your* service, add the middleware:

```python
MIDDLEWARE = [
    'remote_framework.middleware.RemoteDeadlineMiddleware',
    ...
]
REMOTE_MODEL_DEADLINE = 10.0    # local ceiling, in seconds
```

It adopts the tighter of what the caller sent and what this service allows
itself. Both directions matter: an upstream with 2 seconds left must not be
waited on for 10, and a caller claiming 900 seconds must not be able to pin a
worker here for 900 — on an untrusted edge that header is a client-supplied
number, and `REMOTE_MODEL_DEADLINE` is what keeps it honest.

The budget travels as *remaining milliseconds*, never as a timestamp, for the
same reason only the delta-seconds form of `Retry-After` is read: two machines
agreeing on the clock is an assumption, and a wrong one fails silently.

### Observability

When a page is slow, the question is *which* of the four services ate the four
seconds. Nothing in a log line answers that. Three separate things do, and they
are enabled independently.

**Trace propagation** is on by default and needs no collector. Every outbound
request carries a W3C `traceparent`, so the calls one user action produced group
into one tree — including in the *callee's* logs, which is where it pays for
itself even if you collect nothing here. It costs one `urandom(16)` per request.

```python
from remote_framework.observability import current_trace

current_trace().trace_id       # the id every service in this chain shares
```

`RemoteContextMiddleware` adopts an inbound `traceparent`, so a call that
arrives already in a trace continues it instead of starting a second one.

**Spans and metrics** need somewhere to go. Point `REMOTE_MODEL_INSTRUMENTATION`
at a sink:

```python
# pip install "django-remote-framework[otel]"
REMOTE_MODEL_INSTRUMENTATION = "remote_framework.otel.OpenTelemetryInstrumentation"
```

That emits one client span per logical request — retries included, since three
attempts of one request are one answer to "how long did this take" — plus:

| Metric | What it answers |
|:--|:--|
| `http.client.request.duration` | Latency per service, split by method and status |
| `remote_framework.client.retries` | Which service is flaky rather than down |
| `remote_framework.circuit.state_changes` | When a circuit opened or closed |
| `remote_framework.circuit.state` | Whether it is open *right now* |

The last one matters more than it looks: a counter of transitions tells you a
circuit opened at some point, and `CircuitBreaker.snapshot()` has always known
the current state with nothing publishing it — a circuit could sit open for half
an hour with nobody the wiser.

Metric labels are deliberately low-cardinality. The URL path is recorded on the
**span**, never on a metric: one time series per URL is how a metrics backend
falls over. Query strings are recorded nowhere, so an API that takes a token as
a query parameter does not leak it into your traces.

Without OpenTelemetry there is no dependency and no import; the default sink
propagates trace context and drops the rest. To send telemetry somewhere else,
subclass `Instrumentation`:

```python
from remote_framework.observability import Instrumentation

class StatsdInstrumentation(Instrumentation):
    def histogram(self, name, value, attributes=None):
        statsd.timing(name, value * 1000, tags=attributes)
```

Propagation is the sink's job too, via `inject()`. Two components independently
minting span ids for the same request is how a trace tree ends up with two
roots, so exactly one of them is the authority.

### Circuit breaker

Retries help when a service hiccups. They hurt when it is *down*: every caller
keeps paying the full timeout and keeps holding a worker thread while adding
load to something already failing. After
`REMOTE_MODEL_CIRCUIT_FAILURE_THRESHOLD` consecutive failures the circuit for
that service opens and calls fail immediately with `CircuitOpen`, without
sending anything. After `REMOTE_MODEL_CIRCUIT_RESET_TIMEOUT` one trial request
is let through; if it succeeds the circuit closes.

- The circuit is keyed by **service** (`scheme://host:port`), not by model.
  Django builds a backend per model, but "is the catalog answering?" is a fact
  about the catalog, so every model pointing at it trips together.
- Only transport failures and **5xx** count. A 400 or a 404 is the service
  working correctly and saying no — counting those would let one client sending
  bad input take a healthy service offline for everybody.
- Retries and the breaker are separate budgets: three attempts of one logical
  request are one failure, not three.

```python
from remote_framework.resilience import CircuitOpen

try:
    products = Product.objects.filter(stock__gt=0)
except CircuitOpen as e:
    products = cached_products()          # degrade instead of hanging
    log.warning("catalog is down, retry in %ss", e.retry_after)
```

```python
Product.objects.raw(
    "products/", method="POST",
    json={"name": "Widget"},
    headers={"Idempotency-Key": str(uuid4())},   # now retryable
)
```

### Errors

Failures are typed by what you can conclude from them, not by status code.

| | The service answered | The service may never have answered |
|:--|:--|:--|
| Base | `RemoteAPIError` | `RemoteConnectionError` |
| | `RemoteValidationError` (400/422) | `RemoteTimeout` |
| | `RemoteAuthenticationError` (401) | |
| | `RemotePermissionDenied` (403) | |
| | `RemoteNotFound` (404) | |
| | `RemoteConflict` (409) | |
| | `RemoteRateLimited` (429) | |
| | `RemoteServerError` (5xx) | |
| | `RemoteUnavailable` (502/503/504) | |

That split is the one that matters operationally: a `RemoteAPIError` proves the
request arrived, a `RemoteConnectionError` proves nothing — which is why writes
are not retried after one.

```python
try:
    Product.objects.create(name="", price=-1)
except RemoteValidationError as e:
    print(e.error_dict)   # {'price': ['Ensure this value is >= 0.'],
                          #  'name': ['This field may not be blank.']}
except RemoteRateLimited as e:
    sleep(e.retry_after or 60)
```

Error bodies kept on the exception are redacted by key, so a value under
`token` or `password` is masked while the validation messages stay readable.

### Auditing the configuration

About thirty of the settings above are security controls, and the dangerous
ones fail silently: without `REMOTE_MODEL_SIGNING_KEY` nothing is signed,
without `REMOTE_MODEL_TOKEN_AUDIENCE` a token minted for another service is
sent anyway, and `REMOTE_MODEL_SIGNING_KEYS` with no middleware installed
verifies nothing. `remote doctor` reports what is configured and what that
actually does:

```console
$ remote doctor --settings myproject.settings
remote doctor  |  django-remote-framework 0.5.0

  profile   internal
  base url  http://catalog.internal/api/v1
  auth      service_token
  ...

CRITICAL  token.expired
  The token on disk expired 3h ago.
  Every request using it is rejected by the callee.
  -> Whatever writes this file has stopped. Check the projected volume or
     the sidecar.

WARNING   signing.nonce-store-local
  Replay protection uses the default in-process nonce store.
  ...

49 checks  |  1 critical  |  1 warning  |  3 notes
```

It exits `1` on a critical finding, so it can gate a deploy; `--strict` fails
on warnings too. `--json` is for machines. In CI, where production's
secrets are not present, `--no-read-secrets` stops it reading the variables
and files they point at. The report never contains key
material or a token -- it is meant to be pasted into an issue -- and it makes
no network calls unless you pass `--online`, which resolves the base URL and
checks the addresses against the profile. Where the console script is not on
the path, `python -m remote_framework doctor` is the same command.

---

## What this is not

Being clear about the edges saves you from finding them in production.

- **Not a full ORM over the network.** There are no joins, no aggregates and no
  foreign keys between services. `.update()` and `.delete()` on a queryset issue
  **one request per object**, sequentially. The ORM metaphor makes these look
  cheap; they are not.
- **Async where you ask for it.** The generated client has an async mode
  (`client(Service, asynchronous=True)`) and `fan_out()` runs synchronous
  calls in parallel threads; `RemoteModel` and the default backend are
  synchronous, on `requests`.
- **Not a generic REST client.** The filter syntax the client emits
  (`price__lt=100`) is what the DRF mixin on the other end understands. This
  integrates *your* Python services with each other, not arbitrary third-party
  APIs. Use their official SDKs for those. Sequences travel comma-separated
  (`sku__in=a,b`), so a value containing a comma cannot go in an `__in`: it
  is refused with `InvalidFilter` rather than split by the server. For the
  same reason `exclude(a=..., b=...)` in one call -- in the ORM, "not both at
  once" -- is refused; chained `.exclude()` calls each exclude their own.
- **Not a replacement for a service mesh.** Network-level retries, traffic
  policy and L7 routing belong there if you already run one. This library does
  mTLS because a client has to hold its own key either way, not because it
  wants to be the mesh.
- **Not event-driven.** No queues, no outbox, no sagas.

SSRF validation resolves DNS once and connects to the address it approved, so
the rebinding window is closed — except for traffic that leaves through a
proxy, where the proxy resolves the origin and nothing this process does to a
socket changes that. Under `internal` that only happens if you turn it on.

---

## Status and roadmap

`0.5.0` is the first release published to PyPI, as a beta. What it holds,
what was verified and what is still open is in
[Releasing 0.5.0](https://github.com/joegsuero/django-remote-framework/blob/master/docs/guide/releasing.md); what each version changed is in
[CHANGELOG.md](https://github.com/joegsuero/django-remote-framework/blob/master/CHANGELOG.md). The plan from here is
[docs/PLAN_FRAMEWORK_MICROSERVICIOS.md](https://github.com/joegsuero/django-remote-framework/blob/master/docs/PLAN_FRAMEWORK_MICROSERVICIOS.md)
(in Spanish), and the analysis it comes from is
[docs/ANALISIS_PRODUCTO.md](https://github.com/joegsuero/django-remote-framework/blob/master/docs/ANALISIS_PRODUCTO.md).

---

## Development

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
ruff check .
```

See [CONTRIBUTING.md](https://github.com/joegsuero/django-remote-framework/blob/master/CONTRIBUTING.md).

---

## License

MIT. See [LICENSE](https://github.com/joegsuero/django-remote-framework/blob/master/LICENSE).
