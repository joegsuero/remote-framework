# Production

What changes between the quickstart and a deploy. Start with the checklist;
each item links to the section that explains it.

## Checklist

For **every service** that calls or serves a contract:

- [ ] `REMOTE_MODEL_SECURITY_PROFILE` is set explicitly: `internal` on a
      private network or mesh, `public` across the internet. Never `dev`.
      ([Profiles](#choose-a-profile))
- [ ] Every caller has an identity: one signing key **per pair of services**,
      or mTLS, or a short-lived service token. ([Identity](#identity-between-services))
- [ ] Where users call in, the gateway verifies their token with `bearer()`
      against your identity provider's keys. ([Users' tokens](serving.md#users-tokens-at-the-edge))
- [ ] Every resource that not every caller should reach says who may:
      `callers=` in the contract. ([Who may call](contracts.md#who-may-call))
- [ ] Records that belong to a user or a tenant are limited to theirs where
      they are served: `scopes=`. ([Each user their own records](serving.md#each-user-their-own-records))
- [ ] No secret is written in settings or code: `EnvSecret`, `FileSecret`,
      `VaultSecret` or `AWSSecret`. ([Secrets](#secrets))
- [ ] With more than one worker or replica, nonces and idempotency keys live
      in **Redis**, with an idempotency secret: four settings. ([Shared stores](#shared-stores))
- [ ] Timeouts, retries and deadlines fit the latency budget, and `remote
      doctor` reports no `resilience.worst-case` warning you have not
      accepted. ([Resilience](#resilience))
- [ ] Liveness probes point at `/_health`, readiness probes at `/_ready`. Over gRPC, liveness asks `grpc.health.v1` with no service name, readiness with the service's. ([Health](#health-checks))
- [ ] `REMOTE_MODEL_MAX_BODY_SIZE` fits the largest request you accept (1 MiB by default). ([Request size](#request-size))
- [ ] A caller that goes wild cannot take the service from the rest:
      `REMOTE_MODEL_RATE_LIMITS`. ([Rate limits](#rate-limits))
- [ ] Traces and metrics go somewhere: `REMOTE_MODEL_INSTRUMENTATION`. ([Observability](#observability))
- [ ] CI runs the tests, `remote contract diff`, `remote contract lock
      --check` and `remote doctor --strict`. ([CI gates](#ci-gates))

## Choose a profile

| | `public` | `internal` | `dev` |
|:--|:--|:--|:--|
| HTTPS required | yes | no: the mesh encrypts | no |
| Private ranges (`10.x`, `192.168.x`) | blocked | allowed | allowed |
| Loopback | blocked | blocked | allowed |
| Link-local and cloud metadata (`169.254.169.254`) | always blocked | always blocked | always blocked |
| Caller identity required | no | **yes** | no |
| Proxy from the environment | used | ignored | used |

`internal` is the profile for service-to-service traffic on a pod network or
a VPC. It allows plain HTTP because the mesh already encrypts, and for exactly
that reason refuses a call with no identity. Destinations are checked after
DNS resolution and the connection is made to the address that was approved,
so DNS rebinding cannot redirect a call to a metadata endpoint.

A service section can override the global profile:
`REMOTE_SERVICES = {"payments": {"url": "https://...", "profile": "public"}}`.

## Identity between services

Pick one per pair of services; they combine.

**Signed requests** prove the request is the one the caller made: method,
path, query string, body, a timestamp and a nonce, under HMAC, and the headers
that change what a write does (`Idempotency-Key` and
`X-Remote-If-Unchanged`). It is the simplest identity that survives TLS
terminating at an ingress.

```python
# the caller (orders), calling inventory
REMOTE_SERVICES = {"inventory": {
    "url": "http://inventory.internal/api",
    "signing_key": EnvSecret("ORDERS_TO_INVENTORY_KEY"),
    "signing_key_id": "orders",
}}

# inventory, the answering side
REMOTE_MODEL_SIGNING_KEYS = {"orders": EnvSecret("ORDERS_TO_INVENTORY_KEY"),
                             "shop": EnvSecret("SHOP_TO_INVENTORY_KEY")}
```

One key per pair: a key authorises whoever holds it, so a shared key lets
whoever compromises one service sign requests to every other. `remote doctor`
warns when one credential is inherited by several destinations. A rotated key
takes effect within one secret re-read, without a restart.

To rotate a key without a window in which one side refuses the other, the
answering side accepts both for a while: a list holds every secret a key id
may sign with, and a request signed with any of them is accepted.

```python
# 1. inventory accepts the new key and the old one
REMOTE_MODEL_SIGNING_KEYS = {"orders": [EnvSecret("ORDERS_KEY_NEW"),
                                        EnvSecret("ORDERS_KEY_OLD")]}
# 2. orders signs with the new one; 3. inventory drops the old one
```

Each secret in the list is compared in constant time, every one of them,
so how long a refusal takes does not say which secret came close.

The headers are covered by a second signature, `X-Signature-V2`, sent beside
`X-Signature`, so services can be upgraded one at a time and in any order:

| Caller | Service | What happens |
|:--|:--|:--|
| Upgraded | Upgraded | Everything above is checked. A request that lost its `X-Signature-V2` on the way is refused |
| Upgraded | On an earlier version | It checks `X-Signature`, as it always has |
| On an earlier version | Upgraded | Served, on `X-Signature` alone: its `Idempotency-Key` and its condition are taken as they arrive, until that caller is upgraded |

A proxy between two services has to let `X-Signature-V2` through. What no
signature covers: the deadline, the correlation id, the trace, and the answer
to the request. For those, encrypt the hop.

**mTLS and SPIFFE** prove the process holds a private key it never sent:

```python
REMOTE_MODEL_TLS_CLIENT_CERT = "/run/spiffe/svid.pem"
REMOTE_MODEL_TLS_CLIENT_KEY = "/run/spiffe/svid.key"
REMOTE_MODEL_TLS_CA_BUNDLE = "/run/spiffe/bundle.pem"
REMOTE_MODEL_SPIFFE_TRUST_DOMAIN = "prod.example"     # check who answered, by SPIFFE ID
```

Paths are checked when the backend is built, and a rotated certificate is
picked up without a restart, over HTTP and over gRPC. gRPC keeps one
connection open for ever, so it opens another with the new certificate; the
calls underway end on the old one. Files that are only half replaced are left
for the next check, 5 seconds later.

Over gRPC, a SPIFFE identity is checked on every connection, before anything is
sent on it, and another identity is a `SecurityError`, as over HTTP. `grpcio`
cannot read the certificate of who answered, so for these connections TLS is
Python's own, in a thread of the client: about 0.3 ms more a call. It needs Unix
sockets, which Windows does not have, and does not go through a proxy of the
environment.

**The certificate of a gRPC port** is read from files too, and again when they
change:

```python
from remote_framework.grpc_server import grpc_server, server_credentials

server = grpc_server(
    Inventory, {"Stock": store}, "0.0.0.0:9002", authenticate=signed(),
    credentials=server_credentials("/run/spiffe/svid.pem", "/run/spiffe/svid.key",
                                   client_ca="/run/spiffe/bundle.pem"),   # mTLS: callers show one too
)
```

The next connection gets the new one; those open keep what they had.
`client_ca` asks a caller for a certificate that it signed. Which caller it is,
`authenticate=` says: the SPIFFE ID of a caller is not read.

**The end user, across a hop.** A gateway that authenticated a user -- with
`bearer()` ([Users' tokens](serving.md#users-tokens-at-the-edge)) -- and
calls the next service signing with its own key sends the user in
`X-User-Id`. The next service believes it only from callers you name, and
only when the signature covers it:

```python
# orders, called by the gateway
REMOTE_MODEL_TRUST_IDENTITY_HEADERS = ["gateway"]
```

The gateway's request context goes out as headers, and its signer adds
`X-Signature-Identity`, an HMAC of them bound to the request's nonce. In
orders, `current_context().user_id` is the user and `current_caller()` is
still `gateway`, which is what a contract's `callers=` is checked against.
Another caller naming a user, a header changed on the way, or a gateway on
an older version that does not vouch for it, and the user is the caller, as
before. `True` still believes anyone who reaches the service, and
`remote doctor` warns about it.

**Service tokens** are short-lived, audience-bound bearer tokens, for example
a Kubernetes projected token:

```python
REMOTE_MODEL_AUTH_METHOD = "service_token"
REMOTE_MODEL_TOKEN_FILE = "/var/run/secrets/tokens/inventory"
REMOTE_MODEL_TOKEN_AUDIENCE = "inventory"     # a token for another audience is never sent
```

## Secrets

A setting that holds a secret can hold a reference instead, so key material
stays out of the repository and every image built from it:

| Reference | Reads from | Re-read after |
|:--|:--|:--|
| `EnvSecret("NAME")` | an environment variable | every read |
| `FileSecret("/path")` | a file, such as a mounted Kubernetes secret | 5 s |
| `VaultSecret("path", key="current")` | HashiCorp Vault KV (`VAULT_ADDR`, `VAULT_TOKEN`) | 5 min |
| `AWSSecret("secret-id", key=None)` | AWS Secrets Manager (`aws` extra) | 5 min |

A reference that cannot be read stops the service at startup with a
`ConfigurationError` naming it. Later, a failed re-read keeps the last good
value and logs a warning: an outage of the secret store does not become an
outage of every service. Every credential rotates live: signing keys, and
the auth methods' (`token`, `basic`, `jwt`, `oauth2`) too, which resolve
their references on each request through the reference's cache -- a
rotation lands within one `ttl` (5 minutes for Vault and AWS, 1 for a file,
at once for an environment variable).

## Shared stores

Two things are remembered per process by default:

- **Nonces**, so a replayed signed request is refused. Behind several
  workers, a replay landing on another worker is not seen as one.
- **Idempotency keys**, so a retried write runs once. Behind several workers,
  a retry landing on another worker runs again.

With one process this is fine. With gunicorn workers or replicas, share them
in Redis: `pip install "remote-framework[redis]"`, then four settings.

```python
# settings.py, or settings_from_env() and the same names in the environment
from remote_framework.secret import EnvSecret

REMOTE_MODEL_REDIS_URL = EnvSecret("REDIS_URL")     # rediss://:password@cache:6380/0
REMOTE_MODEL_SIGNATURE_NONCE_STORE = "remote_framework.redis.RedisNonceStore"
REMOTE_MODEL_IDEMPOTENCY_STORE = "remote_framework.redis.RedisIdempotencyStore"
REMOTE_MODEL_IDEMPOTENCY_SECRET = EnvSecret("IDEMPOTENCY_SECRET")   # keys what is kept
```

Every door reads them: `serve()`, `contract_router` and `signed()` in
FastAPI, `wsgi_app`, `asgi_app`, `grpc_server` and `RemoteSignatureMiddleware`.
A door built with `idempotency=True` (the default) keeps its answers in the
store `REMOTE_MODEL_IDEMPOTENCY_STORE` names; `signed()` without a
`nonce_store=` checks nonces in the one `REMOTE_MODEL_SIGNATURE_NONCE_STORE`
names. Without Django settings, `settings_from_env()` reads the same names
from the environment.

What they guarantee:

- A nonce or a key is claimed with `SET NX EX`, one atomic step: of two
  workers racing for it, exactly one wins.
- Values are JSON, never pickle: whoever can write to Redis cannot make a
  worker run code.
- **Redis down means refused, not unprotected.** A signed request is answered
  `503` (gRPC `UNAVAILABLE`) and a keyed write does not run. The answer says
  Redis did not answer; the URL, and its password, appear nowhere.
- A connection or a read that takes more than 2 seconds counts as down, so a
  hung Redis cannot hang every request.

Keys live under `REMOTE_MODEL_REDIS_PREFIX` (`remote_framework`), as
`<prefix>:nonce:` and `<prefix>:idempotency:`. To share a Redis between
services, or between staging and production, give each its own:
`REMOTE_MODEL_REDIS_PREFIX = "orders-staging"` keeps the nonces and kept
answers of one apart from the other's. A store built by hand takes `prefix=`
too, and `url=` or an existing `client=`.

`remote doctor` reports a Redis store with no URL or without the package as
critical, a password written into the URL as a literal secret, and a
`redis://` URL to another host as traffic in clear (use `rediss://`).

**Over Django's cache instead**, if a Redis or Memcached cache is already
configured: `remote_framework.signing.DjangoCacheNonceStore` and
`remote_framework.idempotency.DjangoCacheIdempotencyStore`, named in the same
two settings. Never over `LocMemCache`, which is per process too.

## Undos left behind

A serving hook that records its undos with `undo_later`
([Undos that outlive the process](serving.md#undos-that-outlive-the-process))
needs a journal every process writes to and a job that runs what is left:

```python
REMOTE_MODEL_UNDO_JOURNAL = "remote_framework.redis.RedisUndoJournal"   # <prefix>:undo
REMOTE_MODEL_UNDO_AFTER = 300     # seconds a record waits before reconcile runs it
```

```bash
# every few minutes, from cron or a Kubernetes CronJob, with the service's settings
remote reconcile --import orders.undo_steps --settings orders.settings
remote reconcile --import orders.undo_steps --config remote.toml --env --json
```

`--import` names the modules whose `@undo_step` functions it runs (repeat
it). It prints how many were undone, not needed, failed and still waiting,
and exits 1 when an undo failed, so an alert can watch it. `--dry-run` counts
and runs nothing. A Redis that does not answer refuses the request before its
first step, as the other shared stores do.

## Events waiting to leave

A service that [sends events to a queue](serving.md#events-to-your-queue) runs one
more process, `remote relay orders.events:outbox`. Give it the same settings as
the service and two replicas if a restart must not delay them. It ends at
SIGTERM after the event it is sending. Two things to watch: its errors
(`remote_framework.outbox`), one for each try that failed, and how many rows the
table has, `outbox.waiting()`, which stays near zero when all is well.

A service that [receives events](serving.md#receive-each-event-once) keeps one row
for each in its inbox. Run `inbox.forget(older_than=...)` on a schedule, with more
time than the queue keeps a message.

## Who still uses what is deprecated

A field marked `deprecated=`, or a whole version, can be removed when its last
caller has moved. Clients log a warning, but in another team's log. The service
can keep the other side of it:

```python
# every service that answers, and wherever the report runs
REMOTE_MODEL_USAGE_STORE = "remote_framework.redis.RedisUsageStore"   # <prefix>:usage
```

```bash
remote contract usage contracts.shop:Shop --config remote.toml --env --days 30
```

```text
shop v1, the last 30 days

  Order.gross  IN USE   use total
      read     reports  2026-12-24
      written  web      2026-12-11
  Refund.note  NOBODY   use memo
  Payment.fee  UNKNOWN  use cost
      not known: legacy-billing got records and does not tell what it reads

Not to be removed yet: Order.gross, Payment.fee.
```

It exits 1 until nobody uses any of it, so a script can wait for that.
Callers are named as the door verified them ([Identity between
services](#identity-between-services)), never from a header they wrote.

**What the server sees by itself** is what it is sent: a call to a deprecated
version, a write or an action's parameter that carries the field, a list
filtered or ordered by it.

**A read it cannot see**: every record carries every field, and which ones the
caller looks at happens in the caller. So this library's clients say it. A
record notes that its deprecated field was read, and the next request to that
service carries `X-Remote-Deprecated-Reads: Order.gross`, or `none`. It names
fields of the contract, never a value. That leaves three things to know:

- **A caller that does not send it is `UNKNOWN`, not `NOBODY`**: one in
  another language, or on a version of this library from before the header.
  Any HTTP client can send it.
- **A field inside a `Message`** is never better than `UNKNOWN`: nobody tells
  what is read there. What is sent there is seen.
- **The last read of a process that makes no other call** is not told. A job
  that reads the field after its only request and exits shows as a caller that
  reads nothing. `record.as_dict()`, which hands every value out, counts as
  reading them all.

`NOBODY` also needs the field to have been watched for as many days as you ask
about: pick more days than your least frequent job waits between two runs.

It costs a request almost nothing. Each use is written at most once a minute
by each process, and a Redis that is down fails no request: what was noted is
kept and written later. Without the setting, each process says each use once in
its log (`remote_framework.usage`, at `INFO`). It is a table with the last time
of each use and not a metric with a label per caller, which would be a time
series each: it exists only while something is deprecated, and has a limit of
rows.

## Resilience

| Setting | Default | Production advice |
|:--|:--|:--|
| `REMOTE_MODEL_TIMEOUT` | `30` | Seconds per attempt. Lower it to what the callee's p99 justifies, often 2-5 |
| `REMOTE_MODEL_MAX_RETRIES` | `3` | Retries on network failure, idempotent methods only. 1-2 inside a request |
| `REMOTE_MODEL_RETRY_BACKOFF` | `0.5` | Base of full-jitter exponential backoff |
| `REMOTE_MODEL_DEADLINE` | `None` | The budget an inbound request may use here. Set it at the edge |
| `REMOTE_MODEL_CIRCUIT_FAILURE_THRESHOLD` | `5` | Consecutive failures before calls fail fast with `CircuitOpen` |
| `REMOTE_MODEL_CIRCUIT_RESET_TIMEOUT` | `30` | Seconds before one trial request |
| `REMOTE_MODEL_ACTION_CONFLICT_RETRIES` | `20` | Re-runs of an action that lost a race before a 409, each after a random, growing wait |
| `REMOTE_MODEL_ACTION_CONFLICT_PATIENCE` | `2.0` | Seconds those re-runs may take, never past the deadline |

With the defaults, one call can take two minutes (4 attempts of 30 s, plus
backoff). `remote doctor` prints that worst case; wrap request handling in a
`deadline(...)` so the whole chain shares one budget instead. Only transport
failures and 5xx open the breaker: a 400 is the service working. A 5xx
marked `X-Remote-Dependency: failed` does not either: the service answered,
and what failed was one of its own dependencies
([Serving](serving.md#another-services-error)).

## Running the processes

The library has no server of its own; use your framework's:

```bash
uvicorn inventory.app:app --host 0.0.0.0 --port 8000 --workers 4         # FastAPI, any ASGI app
gunicorn "orders.app:app" -w 4 -b 0.0.0.0:8000                           # Flask, any WSGI app
gunicorn catalog.wsgi -w 4 -b 0.0.0.0:8000                              # Django
```

Configure once, at import time, before the first request. Keep what is the
same in every environment in a committed file, with secrets as references,
and let the environment override the rest:

```toml
# remote.toml
REMOTE_MODEL_SECURITY_PROFILE = "internal"

[REMOTE_SERVICES.inventory]
url = "https://inventory.internal/api"
signing_key = { env = "ORDERS_TO_INVENTORY_KEY" }
signing_key_id = "orders"
```

```python
from remote_framework import configure
from remote_framework.config import FileSource

configure(FileSource("remote.toml"), from_env=True)   # the file, then the environment
```

`from_env=True` reads every setting present in the environment under its own
name, parsing booleans, numbers and JSON (`REMOTE_SERVICES` too); keyword
arguments win over both. What changes between staging and production is
usually where each service lives: `REMOTE_SERVICES__INVENTORY__URL` changes
that one key and keeps the file's credentials and timeouts, so the
deployments cannot drift apart on everything else. In Django,
`load_settings("remote.toml", globals(), from_env=True)` in `settings.py`
reads the same way. Vault and AWS references are built in Python and
passed as keyword arguments. Any object with a `read()` returning
`{setting name: value}` is a source too, for a store of your own.

A gRPC door is a separate port: start `grpc_server(...)` in its own process,
or in the same process next to the HTTP server, and stop it on shutdown
(`server.stop(grace)`). Each process gets its own connection pools and
circuit breakers; that is intended.

### Several replicas over gRPC

gRPC keeps one HTTP/2 connection open and sends every call on it, so a
balancer that shares out *connections* leaves all the work of a client on one
replica. The generated client shares out the *calls*: when the service's name
has several addresses, each call goes to the next one. A replica that refuses
or does not answer is tried last for a few seconds, up to a minute if it keeps
failing, and one that starts gets its share as soon as the name has its
address.

For that the name has to resolve to the replicas. In Kubernetes, that is a
**headless** Service:

```yaml
apiVersion: v1
kind: Service
metadata: {name: inventory-grpc}
spec:
  clusterIP: None              # the name resolves to every ready pod
  selector: {app: inventory}
  ports: [{name: grpc, port: 9002}]
```

```toml
[REMOTE_SERVICES.inventory]
url = "grpcs://inventory-grpc.shop.svc.cluster.local:9002"
```

A normal Service has one address, and each client process stays on the pod
that its connection reached. A mesh (Istio, Linkerd) shares out the calls by
itself, with either kind.

### Connections the network drops

A balancer, a NAT or a node that goes away can drop a connection without
telling either end, and everything sent on it is lost. The generated client
opens another once a connection has left its calls unanswered for 20 seconds,
and logs a warning with the address on `remote_framework.grpc`. Until then those
calls fail with `RemoteTimeout`, each after its own timeout. A service that is
only slow keeps its connection: it is enough that it answered another call, or
began to answer this one.

The client also asks for gRPC's keepalive, with values that every server takes
by default: a ping every five and a half minutes while a call waits, and 20
seconds for its answer. That ends a call with no timeout of its own, and on Linux
it has the kernel close a connection whose packets nobody acknowledges for 20
seconds, whatever the timeout. There is nothing to set on the server.

## Health checks

```yaml
# Kubernetes, HTTP door mounted at /api
livenessProbe:
  httpGet: {path: /api/_health, port: 8000}
readinessProbe:
  httpGet: {path: /api/_ready, port: 8000}
---
# gRPC door
livenessProbe:
  grpc: {port: 9002}
readinessProbe:
  grpc: {port: 9002, service: inventory.v1.Inventory}
```

Both answer without authentication. Over HTTP they say which service and
version answered. Behind `RemoteSignatureMiddleware` that takes
`REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES = ["/api/v"]`, which leaves them
out. Kubernetes' built-in gRPC probe does not speak TLS: on a TLS gRPC
port, probe the HTTP door, or use an `exec` probe with `grpc_health_probe
-tls`.

`/_health` says the process is up, and asks nothing. `/_ready` asks the
service's own state: each store's `ready()` (`SQLAlchemyStore`,
`AsyncSQLAlchemyStore` and `DjangoStore` run one query on their table), the
idempotency store, and the nonce store and undo journal the settings name
(the Redis ones send a `PING`). It answers `200 {"status": "ready"}`, or
`503` with `"failing": ["Product store", "nonce store"]`; the error itself
goes to the log, by its class only. A store of your own takes part by
having a `ready()` method, plain or `async`, that raises or returns `False`.

Over gRPC the standard protocol has one method, and the name asked for tells
the two questions apart:

| `grpc.health.v1.Health/Check` for | Is | Answers |
|:--|:--|:--|
| no name | `/_health` | `SERVING` while the process is up |
| `inventory.v1.Inventory`: the contract's name, its version and its class | `/_ready` | `SERVING`, or `NOT_SERVING` when a store does not answer in 5 seconds, or in the time the probe gives |

Never give the service's name to a **liveness** probe: a database that is down
would restart every pod that uses it, and none would be any better for it. A
gRPC probe does not wait for one of the `max_workers` threads the calls run in,
so a service with all of them busy still answers it. In a `grpc.aio` server of your
own it does: gRPC runs every plain handler there in the `migration_thread_pool`.

Readiness never asks another service. If it did, one service down would take
every service that calls it out of its load balancer too, and a failure
would spread instead of staying where it is. A dependency that is down is
answered request by request, with a 503 and `X-Remote-Dependency: failed`.

## Request size

Every HTTP door reads at most `REMOTE_MODEL_MAX_BODY_SIZE` bytes of a
request body, 1 MiB by default, and answers a bigger one with
`413 Content Too Large`: before reading it when `Content-Length` says so,
and as soon as a chunked body passes the limit otherwise. Without a limit
one request could fill the process's memory. `None` reads any size. Django's
own `DATA_UPLOAD_MAX_MEMORY_SIZE` (2.5 MB) still applies under `serve()`.

A gRPC door does not read this setting: gRPC's own limit for a request is 4 MB.
The caller gets the same error over both, a `RemoteAPIError` whose `status_code`
is 413. An answer has no limit, over HTTP or gRPC: what bounds a page is the
contract's `max_page_size`. A gRPC client that is not this library's
stops at 4 MB until its own channel says otherwise, and so may a proxy between them.

## Rate limits

One caller in a loop can take a service from all the others. A limit per caller
keeps it to its share:

```toml
# remote.toml of the service that answers
REMOTE_MODEL_RATE_LIMITS = "100/s"            # each caller
```

```toml
[REMOTE_MODEL_RATE_LIMITS]                    # or some with their own
"*" = "100/s"
reports = "300/m"
```

A limit is a number of requests and a period: `s`, `m`, `h` or `d`. `100/s`
takes a hundred at once and then one every 10 ms, so a short burst is served.
Without `"*"`, only the callers named are limited. In code it is `limits=`, which
every door takes: `limits="100/s"`, or `limits=False` for a door without them.

What is over the limit is answered `429` with `Retry-After` (gRPC
`RESOURCE_EXHAUSTED`), before its body is parsed or the store asked. The caller
gets [`RemoteRateLimited`](calling.md#errors), with the seconds in
`retry_after`. The client does not wait and retry by itself. If that caller is
serving a request of its own and lets the error escape, it answers `503` with the
same `Retry-After`: [its own caller did nothing wrong](serving.md#another-services-error).

- **Who is a caller:** the identity the door verified, as for `callers=`: a
  signing key, a service token, the user of a bearer token or of DRF. Requests
  that nobody identified share one limit. An address is never used, since behind
  a proxy it is everybody's.
- **What counts:** every request to the contract, whatever it answers. A
  [batch](calling.md#many-at-once) is one. `/_health`, `/_ready`, your own routes
  and requests refused with a 401 do not count. For those, use the limits of your
  proxy.
- **Several workers:** each process and door counts its own, so with four
  workers a caller gets up to four times its limit. To count together:
  `REMOTE_MODEL_RATE_LIMIT_STORE = "remote_framework.redis.RedisRateLimitStore"`,
  with the same `REMOTE_MODEL_REDIS_URL` as the [shared stores](#shared-stores).
- **If that Redis is down**, nobody is refused for it. Each process goes on with
  its own count and says so in the log.

A store of your own is a class with `take(key, count, period)`, plain or
`async`: 0 lets the request in, and any other number is the seconds to wait.

## Observability

Every outbound call carries a W3C `traceparent`, so one user action is one
trace across services, even with no collector. To export spans and metrics:

```python
# pip install "remote-framework[otel]"
REMOTE_MODEL_INSTRUMENTATION = "remote_framework.otel.OpenTelemetryInstrumentation"
```

| Metric | Answers |
|:--|:--|
| `http.client.request.duration` | Latency per service, method and status |
| `remote_framework.client.retries` | Which service is flaky rather than down |
| `remote_framework.client.cache` | Whether `cache=` pays: reads by `outcome`, `hit` or `miss` |
| `remote_framework.circuit.state_changes` | When a breaker opened or closed |
| `remote_framework.circuit.state` | Whether it is open right now |
| `http.server.request.duration` | Latency and errors of what this service answers, per route template, method and status |
| `remote_framework.server.refused` | Requests refused before the contract ran, by `reason`: `signature`, `authentication`, `caller`, `rate` |
| `remote_framework.server.idempotency` | Keyed writes that did not run again, by `outcome`: `replayed`, `waited`, `in_use`, `reused` |
| `remote_framework.server.conflicts` | Actions that lost a race to a concurrent write, by `resource` and `outcome`: `retried`, `exhausted` |

The server metrics are what a request-rate, error-rate and latency dashboard
and its alerts read. None is labelled by path, caller or user: each would be
a time series per value. Which callers still use something deprecated is [a
table of its own](#who-still-uses-what-is-deprecated).

Every door opens a **server span** for the request it serves (`SERVER`
kind, a child of the caller's): the contract doors, the Django, ASGI and WSGI
middlewares and gRPC. It is named after the route, never the id
(`GET /v1/orders/{id}/`, `catalog.v1.Catalog/GetProduct`), carries the status
and is an error only for a 5xx or a gRPC fault: a 404 is the service working.
A service that only answers still shows up in the trace. The default sink,
with no exporter, keeps the caller's trace as it came.

Metric labels are low-cardinality (the path goes on the span, never on a
metric), and query strings are recorded nowhere. A correlation id
(`X-Correlation-Id`) is generated when the caller sent none and echoed back,
so a user can quote it in a bug report.

**Logs and errors carry no credential from a URL.** Wherever the library puts
a URL in a log record or an exception -- a debug line, a retry warning, a
connection error, a redirect -- the password of `user:password@host` and the
value of every query parameter named like a credential (`token`,
`access_token`, `api_key`, `signature`, `X-Amz-Signature`, `sig`, `code` ...)
read `***`. Add your own names in `REMOTE_MODEL_REDACTED_QUERY_PARAMS`. For
the application's own records, add the same rule to a handler:

```python
LOGGING = {
    "version": 1,
    "filters": {"redact": {"()": "remote_framework.logging.RedactingFilter"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "filters": ["redact"]}},
    "root": {"handlers": ["console"], "level": "INFO"},
}
```

**Every line can say which request wrote it.** `ContextFilter` puts on each
record the `correlation_id` (the same in every service a request crossed),
the `trace_id` and `span_id` (OpenTelemetry's when it is configured, so a
line links to its trace), the `caller` (the service whose key signed the
request) and the `user_id` it carries; each is `None` outside a request.
`JsonFormatter` writes one JSON object per line with them, which is what
Loki, CloudWatch or Datadog read. Configuring logging stays the
application's job:

```python
LOGGING = {
    "version": 1,
    "filters": {
        "context": {"()": "remote_framework.logging.ContextFilter"},
        "redact": {"()": "remote_framework.logging.RedactingFilter"},
    },
    "formatters": {"json": {"()": "remote_framework.logging.JsonFormatter",
                            "service": "orders"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "json",
                             "filters": ["context", "redact"]}},
    "root": {"handlers": ["console"], "level": "INFO"},
}
```

```json
{"ts": "2026-12-18T22:31:04.512Z", "level": "INFO", "logger": "orders", "message": "order 7 placed", "service": "orders", "correlation_id": "9f1c...", "trace_id": "4bf92f35...", "span_id": "00f067aa...", "caller": "gateway", "user_id": "42"}
```

Extra keys go in `extra={"data": {"order": 7}}`. Outside Django, pass the
same dictionary to `logging.config.dictConfig`.

## CI gates

```bash
pytest                                                       # your tests, with fake() for every service you call
remote contract diff contracts/catalog.v1.json contracts.catalog:Catalog
remote contract lock --check contracts.catalog:Catalog       # if you serve gRPC
remote export --client contracts.catalog:Catalog -o contracts/catalog_client.py --check   # if you commit the typed client
remote contract map contracts -o docs/services.md --check    # if you commit the map of the services
remote doctor --settings myproject.settings --strict --no-read-secrets   # a Django project
remote doctor --config remote.toml --env --strict --no-read-secrets      # FastAPI, Flask, any other
```

`remote doctor` audits the configuration and exits 1 on a critical finding
(`--strict`: on warnings too). It never prints key material, and makes no
network call unless you pass `--online`. Without Django, `--config` and
`--env` read what `configure()` would, in the same order; when the
configuration is built in code, `--app orders.app` imports the module that
calls `configure()`, `--app orders.app:app` is the same, and
`--app orders.app:create_app` also calls the app
factory -- a Flask factory's `app.config` included. The report's `settings`
line names every source it read.

It audits what the configuration is for. A service that calls others
through `REMOTE_SERVICES` sections, and no `REMOTE_MODEL_BASE_URL`, is
audited section by section, `grpc://` and `grpcs://` URLs included, and a
finding every section shares is said once, naming them all. A service that
only answers -- signing keys and nothing to call -- gets no finding about
calling out. And a run that read no configuration at all says so first, as a
warning, rather than reporting a missing base URL.

## Deploying a contract change

- **Additive change** (a new field, action or lookup): deploy the server
  first, then the clients that use it. Old clients ignore what they do not
  know.
- **Breaking change**: a new version. Serve `v1` and `v2` side by side,
  move the clients, wait until [`remote contract
  usage`](#who-still-uses-what-is-deprecated) says that nobody calls `v1`,
  then remove it. The same goes for a deprecated field.
- **gRPC**: commit the lock in the same change as the contract; a server and
  a client with different locks refuse to start rather than misread data.

## Performance

`python benchmarks/load.py` measures the same record reached several ways:
the handler alone (what the library costs, with no network), then HTTP and
gRPC over loopback, from one thread and from eight, with and without request
signing. On a 2-CPU Linux VM, Python 3.13, client and servers in one process
(December 2026):

| Path | Threads | Requests/s | p50 ms | p95 ms | p99 ms |
|:--|--:|--:|--:|--:|--:|
| handler.get (no network) | 1 | 49,273 | 0.01 | 0.02 | 0.04 |
| HTTP get | 1 | 554 | 1.71 | 2.34 | 3.79 |
| HTTP get | 8 | 525 | 11.82 | 17.86 | 21.76 |
| HTTP list, 50 records | 1 | 343 | 2.80 | 3.82 | 5.58 |
| HTTP get, signed | 1 | 535 | 1.75 | 2.54 | 3.58 |
| HTTP get, signed | 8 | 413 | 13.66 | 19.57 | 24.06 |
| gRPC get | 1 | 922 | 1.00 | 1.53 | 2.78 |
| gRPC get | 8 | 1,050 | 7.21 | 11.65 | 15.18 |
| gRPC get, signed | 1 | 795 | 1.19 | 1.67 | 2.65 |
| gRPC get, signed | 8 | 910 | 8.58 | 12.85 | 16.63 |

How to read it:

- **The library's own work is about 0.02 ms a request**: parsing the key,
  reading the store, checking the record against the contract and building
  its wire form. What a request costs is the network stack around it.
- **The HTTP rows are the standard library's WSGI server**, which opens a
  connection per request and serves it in a thread. A production server with
  keep-alive (gunicorn, uvicorn) does not pay for a new connection each time;
  it was not measured here, so measure yours.
- **gRPC is about twice as fast** for one record: one long-lived HTTP/2
  connection and a binary message.
- **Signing costs 0.05 to 0.2 ms** per request at the median, for an HMAC
  on each side and a nonce check, and more with eight threads; a Redis nonce
  store adds one round trip to Redis.
- With eight threads on two cores, throughput stays flat and latency grows:
  the machine is saturated, client and servers together.

Run it where you deploy, against your own stores; the script prints the
machine it ran on.

### Large exports

`iterator()` reads a list of any length a page at a time, and keeps none. Reading
50,000 records of six fields over HTTP, with 5 ms of network between the two
services, took on the same machine:

| Pages of | Seconds |
|:--|--:|
| 1,000, the default maximum | 1.6 |
| 5,000 | 1.3 |

A page is one trip through the network, so the further apart the services are, the
more a bigger page saves: with 50 ms between them, 4.1 s against 1.8. Let the
contract allow it, and ask for it where you export:

```python
class Order(Resource, operations=["list", "get"], max_page_size=5000):
    ...
```

```python
for order in shop.Order.objects.order_by("id").iterator(chunk_size=5000):
    ...
```

There is no streaming answer. A prototype took 1.0 s in the first case and 1.2 in
the second, and it would hold a connection and a query open for the whole export,
and start again from the beginning when it broke. A page is asked again by itself.

## Known limits

Read these before going live; each is a choice or an open item, not a
surprise:

- Nonce and idempotency stores are per process until you name shared ones
  ([above](#shared-stores)), and so are [rate limits](#rate-limits).
- Traffic through a proxy is not address-pinned: the proxy resolves the
  name. Under `internal` the environment's proxy is ignored unless
  `REMOTE_MODEL_TRUST_ENV_PROXIES = True`.
- Over gRPC, a server does not read the SPIFFE ID of who calls: mTLS lets in
  whoever `client_ca` signed, and `authenticate=` tells them apart.
- Without [`batch=`](calling.md#many-at-once) in the contract, `bulk_create()`, and
  `.update()` and `.delete()` on a queryset, send one request per record. With it, a
  batch is one transaction: a big one holds its rows locked for longer. An action
  has a [`batch=`](calling.md#an-action-on-many) of its own.
- Over HTTP, a record whose key has a `/` in it can be created and listed, but
  not read, updated or deleted by its key. gRPC serves it.
- The deadline, request context and trace do not cross a hand-made
  `ThreadPoolExecutor`, Celery or RQ: use `fan_out()` or
  `capture()`/`restore()`.
- Redaction covers URLs. A credential the application puts in a body, or in
  a message of its own, is the application's to keep out of its logs.
