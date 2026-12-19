# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.0] — Unreleased

**The first release published to PyPI**, as a beta. `0.4.0` was prepared and
never published: everything below it ships here.

**Version deliberately moved down from `1.0.0`.** The previous number promised a
stability the library did not have: the main code path did not work, the
published package did not import, and one backend was a stub. Declaring `0.x`
makes the fixes below possible without pretending they are anything other than
what they are.

### Fixed

- **`SQLAlchemyStore` no longer drops a step it cannot run** (ADR-046). A
  `with_the_write()` step that returned a coroutine was called and its
  coroutine thrown away: the record was stored without the event, and
  nothing said so. It is now refused with `ConfigurationError`, and the
  write is rolled back with it.
- **`fastapi.signed()` behind the ASGI signature middleware takes the caller
  the middleware verified.** It checked the signature a second time, which
  spent the request's nonce on the first check: with a nonce store the
  workers share (Redis, as the production guide recommends), every good
  request was refused as a replay. Flask's `signed()` already did this. Found
  by the mixed example.
- **A door behind the context middleware keeps its calls under this service's
  span.** The door adopted the caller's trace a second time, putting the
  caller's span back in front of the server span, so a call made while
  serving hung off the caller and the service dropped out of the trace tree.
  The door now reuses what the middleware opened, and names it by its route
  when the middleware could not; the ASGI middleware names it by the route
  Starlette matched (`scope['route']`). Found by the mixed example.

- **Deferred work no longer inherits a spent deadline** (P-11, ADR-044).
  `capture(deadline=False)` leaves the request's deadline behind and
  `capture(deadline=300)` gives the task a budget of its own; `capture()`
  still carries what is left, for work the request waits on.
- **An outbox needs no store subclass** (P-09, ADR-044). A hook or an action
  calls `with_the_write(step)`, and `SQLAlchemyStore`, `DjangoStore` and
  `MemoryStore` run `step(record, connection)` inside their own transaction:
  if it fails, the record is not written either. A store of your own opts in
  with `runs_steps_with_the_write` and `handler.take_steps()`; one that does
  not refuses the write instead of storing the record without its event.
- **A hook knows the record it wrote and the request it serves** (P-06,
  ADR-044). `record = yield values` gives a generator hook the record as
  stored, with its id, and `request_key(step)` is the same on every repeat of
  a request with one `Idempotency-Key` and caller: the key for a step that is
  kept, and a name for the order before it has an id.
- **A verb of the whole resource has a place in the contract** (P-23, ADR-043).
  `@action(on="collection")` is served at `POST /v1/<resource>s/<name>/`, with
  no key, and answers a `Message` or nothing: a quote for a cart no longer has
  to be declared on a made-up record. Every door, gRPC, the client
  (`orders.Order.quote(lines=...)`), `RemoteModel` and the Django model (as a
  class method), the OpenAPI document and `contract diff` know it; moving an
  action between the record and the collection is a breaking change.
- **A list can say how many items it holds** (P-22, ADR-043).
  `Field(min_items=1, max_items=50)` on a list field or parameter refuses an
  order with no lines in the contract, not in a hook; the handler, the check
  of an answer, the client, OpenAPI (`minItems`/`maxItems`), Pydantic and
  `contract diff` judge it alike.
- **A signing key can rotate with no window of 401s** (P-20, ADR-043). A key id
  in `REMOTE_MODEL_SIGNING_KEYS` may hold a list of secrets, every one a
  reference of its own; a request signed with any of them is accepted, and
  every one is compared, in constant time.
- **One destination's URL can come from the environment without repeating
  the rest** (P-05, ADR-042). `REMOTE_SERVICES__<NAME>__<KEY>`
  (`REMOTE_SERVICES__CATALOG__URL=https://...`) changes one key of a
  destination already configured and keeps its credentials, its timeouts and
  the other destinations; before, `REMOTE_SERVICES` from the environment
  replaced the file's whole. An unknown destination or key refuses to start.
  `REMOTE_MODEL_TIMEOUT` is now a float, so `1.5` in the environment is read.
- **Django services read the same `remote.toml`** (P-04, ADR-042).
  `remote_framework.django.load_settings("remote.toml", globals(),
  from_env=True)` in `settings.py` loads the files and the environment, checked
  as `configure()` checks them, where `configure()` refuses.
- **An undo a hook could not run is no longer lost** (P-13, ADR-041). A
  serving hook records how to undo a step with `undo_later(name, **args)`
  before taking it, in the journal `REMOTE_MODEL_UNDO_JOURNAL`
  (`remote_framework.redis.RedisUndoJournal` to share it). When the write is
  committed the records are forgotten; when it fails, every recorded undo runs,
  last first, under `compensating()`. One that fails, or one a dead process
  never ran, is run by the new `remote reconcile` after
  `REMOTE_MODEL_UNDO_AFTER` seconds (300), once the step's `still_needed`
  says the write did not hold. Undos register with `@undo_step(name,
  still_needed=...)`; arguments are JSON, never pickle.
- **A dependency that fails no longer opens the caller's circuit to a
  healthy service** (P-19, ADR-040). A 5xx caused by a service this one calls,
  or by a shared store that is down, carries `X-Remote-Dependency: failed`
  (`x-remote-dependency` trailing metadata over gRPC) at every door, and a
  client that sees it gives the breaker's slot back instead of counting a
  failure. With Redis down, the gateway stopped cutting the reads that never
  touched it.
- **FastAPI's 422 is read by field** (P-16, ADR-040):
  `RemoteValidationError.error_dict` is `{field: [message]}`, not one error
  with no field. `install_error_handlers` keeps the 422, nests errors once,
  and answers in the service's own words, with the other service's text in
  the log, as the doors already did.
- **`from remote_framework import client` can be called** (P-17, ADR-040):
  `client(Catalog)` used to fail with "module object is not callable".
- **`REMOTE_MODEL_REDIS_PREFIX`** (P-21, ADR-040) puts the Redis stores' keys
  under a prefix of the deployment's choosing, so staging and production can
  share a Redis without sharing nonces and kept answers. The default keeps
  the keys as they were.
- **`remote contract lock` records which actions are idempotent** (P-25,
  ADR-040). `--check` fails when one stops being idempotent, and writing the
  lock refuses it within a version: a client retries such an action after a
  network failure and would now act twice.
- **The guide documents `DependencyFailed`** and the statuses another
  service's failure is answered with (P-24).
- **A retry of a keyed write that times out no longer leaves the work done
  and the caller with an error** (HALLAZGOS_PRODUCCION P-10, ADR-037). A repeat
  that reached the server while the first request was still running was
  answered `409` (`KeyInUse`), which the client did not retry: the first
  request went on to authorize a charge for an order the user never saw. The
  server now waits for the first request's answer, up to the repeat's own
  deadline and `REMOTE_MODEL_IDEMPOTENCY_WAIT` (10 s), and answers with it; if
  the first fails meanwhile, the repeat runs. A `409` that remains carries
  `Retry-After: 1` at every HTTP door, and the client asks again after it,
  within `REMOTE_MODEL_MAX_RETRIES` and the deadline. A `409` without
  `Retry-After` is a conflict and is still not retried.
- **A stopped service is a 503, not a 500** (P-08, ADR-038). Under the
  `internal` profile a name that did not resolve raised `SecurityError`: not
  retried, not counted by the breaker, a 500 upstream. It is now
  `UnresolvableHost`, a `RemoteConnectionError` retried for any method (nothing
  was sent), counted by the breaker, and a 503 from a door. A name that
  resolves to a forbidden address is still a `SecurityError`.
- **Undoing a failed write gets time of its own** (P-26, ADR-038). The code
  after a generator hook's `yield` ran under the request's deadline, which a
  timeout had already spent, so its calls were cut before being sent and the
  reservation stayed held. It now runs under `REMOTE_MODEL_COMPENSATION_GRACE`
  (5 s); `remote_framework.compensating()` gives the same budget elsewhere.
- **Every door opens a server span** (P-01, ADR-038): contract doors, the
  Django, ASGI and WSGI middlewares and gRPC, named by route template, with
  the status, an error only for a 5xx. Services that only answer now show up
  in a trace.
- **The end user survives the first hop** (P-14, ADR-038).
  `REMOTE_MODEL_TRUST_IDENTITY_HEADERS` takes a list of callers: their
  identity headers are believed, and the user they name becomes the
  request's `user_id`, only when their signature covers them. The signer adds
  `X-Signature-Identity`, an HMAC bound to the nonce that verifiers on older
  versions ignore. `True` behaves as before.
- **A secret sent to a service no longer comes back** (P-02, ADR-039).
  `Field(write_only=True)` is accepted on create and as an action's parameter
  and is in no answer: OpenAPI marks it `writeOnly` and leaves it out of the
  record's `required`, the protobuf record and the Pydantic read model leave
  it out, and `contract_diff` calls becoming write-only breaking. It cannot be
  a primary key, read-only, filtered, searched, ordered or inside a `Message`.
- **The idempotency fingerprint is keyed** (P-03, ADR-039). With
  `REMOTE_MODEL_IDEMPOTENCY_SECRET` it is an HMAC-SHA256 of the body. Without
  it, a body carrying a write-only value is served without being remembered,
  with a warning in the log, so no unsalted hash of a password reaches Redis.
  `remote doctor` notes a missing secret and warns about a weak one.
- **`remote doctor` judges each service by its role** (P-07). A service that
  only answers needs no `REMOTE_MODEL_BASE_URL`, outbound checks run only when
  it calls out, `grpc://` and `grpcs://` are accepted, identical findings are
  grouped, and reading no configuration at all is a warning.
- **A hot row waits instead of failing** (P-15, ADR-039). An action that meets
  an optimistic conflict waits a random, growing pause (5 ms doubling to
  200 ms) before trying again, up to `REMOTE_MODEL_ACTION_CONFLICT_RETRIES`
  (now 20, was 3) and `REMOTE_MODEL_ACTION_CONFLICT_PATIENCE` (2 s), never past
  the request's deadline. 20 concurrent orders on one product went from 16
  conflicts to none.
- **Another service's error is answered in the framework's own words** (P-18,
  ADR-039). A downstream conflict or validation error no longer carries
  internal service names to the caller; the chain is logged with the
  correlation id. Field errors still pass through.
- **A repeat of a write that failed and was compensated no longer confirms it
  with nothing behind it** (P-12, ADR-037). The guide showed a hook reserving
  with a key derived from the order; when the charge failed and the hook
  released the reservation, the repeat got the released reservation's answer
  and the order was confirmed without stock. `remote_framework.attempt_key(step)`
  gives a step a key that is the same within one run of the write and new on
  the next, and the guide says which steps take it.
- **The five defects mypy found while the type hints went in** (ADR-034),
  each with a regression test:
  - `BaseBackend.count()` returned 2 for any query: it took the `len()` of
    the `{'results', 'count'}` that `list()` answers. It now returns the
    service's `count`, and counts the rows only when the service gave no
    total. Every backend shipped here already had its own `count()`; a
    hand-written backend that inherited it gets the right number.
  - `GrpcBackend(service, 'grpcs://...')` raised `TypeError: got multiple
    values for argument 'base_url'`: any positional after the contract
    landed on `base_url` twice. The URL is now the one positional after the
    contract, as it is `HttpBackend`'s first; everything else is
    keyword-only, so a third positional is refused by the signature.
  - `BaseBackend.delete()` declares `get_instance=False`, and Django's
    `RemoteModel.delete()` passes it only when asked for it. A backend
    written against the old abstract method used to fail every delete with
    `TypeError`; it now deletes, and `delete(get_instance=True)` still
    reaches the backends that support it.
  - `from_openapi` reports a list query parameter with no name, or a
    parameter that is not an object, in its `ContractError` with the path,
    instead of raising `AttributeError`.
  - `remote contract lock` for a class with no source file (built at
    runtime, or in a module with no `__file__`) and no `--output` exits 2
    and asks for `--output`. It used to crash with `TypeError` from
    `open(None)`, and `--check` said there was "no lock at None".

- **Calling an action on a record of the generated client no longer loses
  the write in silence.** A record is an instance of the declared resource,
  so `record.cancel()` ran the declaration's `...` body: it returned `None`
  and sent nothing. A record the client answers now sends it (see the
  framework-free `RemoteModel` below); a record built by hand from the
  declaration raises a `TypeError` that says to call
  `client.Order.cancel(<pk>, ...)` or to use a `RemoteModel(contract=...)`.
- **A configured nonce store protects every door, not only Django's
  middleware.** `REMOTE_MODEL_SIGNATURE_NONCE_STORE` was read by
  `RemoteSignatureMiddleware` alone: `signed()` for the WSGI, ASGI, FastAPI and
  gRPC doors kept a per-process store whatever the setting said, so behind
  several workers a replay to any of them was accepted. Likewise a door's
  `idempotency=True` was always per process; it now uses
  `REMOTE_MODEL_IDEMPOTENCY_STORE` when set. A path in either setting that
  does not import refuses to start.
- **`python docs/build.py` is current after one run.** A settings change
  rewrote the reference page after the page's digest had been taken from the
  old one, so the site needed a second build to pass `tests/test_docs.py`.
- **gRPC fails over between the addresses a name resolves to, as HTTP
  does.** The channel dialled only the first approved address, so a name with
  several records -- a headless service with one pod gone, or `localhost`
  resolving to `::1` for a server on `127.0.0.1` -- failed where the HTTP
  transport tried the next. The next address is dialled only when no
  connection was made, which proves nothing was sent; the one that answered is
  dialled first from then on. Found by the CI matrix, where `localhost` is
  `::1` first.
- **A `RemoteModel(contract=...)` over gRPC finds its committed protobuf
  lock.** It handed the backend the contract's spec, which does not know the
  module the lock sits next to, so every such model without `protobuf_lock`
  in its settings refused to build. It now keeps the `@service` class in
  `remote_contract`. Found by the microservices demo.
- **An action no longer loses a concurrent write.** `ResourceHandler.act`
  read the record, ran the implementation and wrote what it returned, with
  nothing tying the three together: two reservations at once read the same
  value and the second write erased the first. A four-service shop sold its
  last ten units thirty times over, without an error. The write is now
  conditional on the record being what the implementation saw
  (`Store.update(pk, values, expected=...)`, one statement in SQL), and the
  cycle runs again on a conflict, up to `REMOTE_MODEL_ACTION_CONFLICT_RETRIES`
  times, before a 409. An implementation may therefore run more than once;
  what it does besides returning the changes has to be safe to repeat
  (ADR-024).
- **A signing service can run under the `internal` profile.** The backend
  demanded an auth method or a client certificate and ignored request
  signing, though a signature names its key and proves possession of it on
  each request, and `serving.signed()` already took it as the caller's
  identity. A signed service had to add a bearer token, the weaker
  credential, just to start. Signing now satisfies the requirement, in the
  backend and in `remote doctor` (`identity.missing`).
- **An async client no longer blocks the event loop on writes and actions.**
  `AsyncHttpBackend` inherited `HttpBackend`'s synchronous methods, and the
  generated client used them for `update()`, `delete()` and every action: a
  blocking `requests` call inside the loop, outside the async transport, and
  from a fake's async client a request to the real network. The async backend
  now refuses synchronous calls with `AsyncOnly`, naming the method to await.
- **A GET that fails with retries turned off no longer blames the method.**
  With `REMOTE_MODEL_MAX_RETRIES = 0` the error said "GET is not idempotent"
  and suggested an `Idempotency-Key`. It now says retries are off.
- **Chained `.exclude()` and repeated `.filter()` no longer lose a
  condition.** `.exclude(a=...).exclude(b=...)` against `RemoteFrameworkMixin`
  left out neither: the mixin applied every `exclude__` parameter in one
  `exclude(**all)`, which leaves out only the records matching all of them at
  once. It now applies each on its own, which is what chained calls mean. And
  `.filter(x__gt=5).filter(x__gt=1)` kept only the last value, since the
  queryset stored conditions in a dict. The wire cannot carry either of the
  two remaining cases, so both are now refused with `InvalidFilter`: a second
  value for a filter already on the queryset, and `.exclude(a=..., b=...)` in
  one call, which in the ORM means "not both at once".
- **`count()` no longer downloads the table to count it.** It sends `limit=0`,
  which DRF's `LimitOffsetPagination` reads as no limit at all, so
  `RemoteFrameworkMixin` answered every row and the client counted them: the
  right number, at the cost of the whole table. The mixin now paginates with
  `RemoteLimitOffsetPagination`, where `limit=0` answers the count alone with
  no rows and no `next` link (DRF's would point back at the same request).
  Without a `limit` the answer is still every row: the client does not follow
  `next` yet, so paging by default would truncate silently.
- **A `Decimal` reaches the server exactly.** The request encoder turned it
  into a float, which holds about 17 significant digits:
  `Decimal('1234567890.1234567891')` was stored by a DRF `DecimalField` as
  `1234567890.1234567000`, with no error. It now travels as a string, which is
  how DRF sends one back and what its `DecimalField` reads exactly.
- **Four filters no longer return the wrong rows against the library's own
  server.** The client and `RemoteFrameworkMixin` with `dj-url-filter` read the
  query string differently, and where they disagreed the answer was quietly
  wrong rather than an error:
  `.filter(id__in=[1, 2])` went out as `id__in=1&id__in=2`, and the server kept
  the last value, returning only the rows matching 2 (the README's own
  `sku__in=[...]` example did this); `.filter(id__in=[])` went out as no
  parameter at all and returned every row; `.filter(last_login=None)` went out
  as `last_login=null`, compared with the text `null` or dropped as invalid,
  where the ORM means `IS NULL`; and on the server, `.exclude(id__in=[...])`
  handed the ORM the comma-joined string, which it iterated character by
  character, excluding nothing. The encoding now lives in
  `remote_framework.querystring`: sequences travel comma-separated, equality
  with `None` travels as `__isnull=true`, an empty `in` is answered empty
  without a request, and the server's exclusion path splits `in` and `range`
  as the inclusion path does. What cannot be encoded is refused with the new
  `InvalidFilter` (a `ValueError`, like the ORM's own refusal): `None` with
  any lookup but `exact`/`iexact`, and a value containing a comma inside a
  sequence, which the server would split. `InvalidFilter` passes through every
  layer as itself instead of being reported as a `RemoteConnectionError`.
  A new end-to-end test runs `Model.objects` against the real mixin over a
  real table, and compares each answer with the local ORM's.
- **A refreshed credential is now the one that gets retried.** Authentication
  was applied once, before the retry loop. A request-level header wins over a
  session one, so after a 401 the backend refreshed the credential and then
  sent the *old* one again — the whole refresh-and-retry path spent an attempt
  and changed nothing. Auth is now applied on every attempt.
- **`Model.objects` now works at all.** `get_backend()` returned a built
  *instance*, which `RemoteManager` and `RemoteQuerySet` then called as if it
  were a class. Every query against a real service raised
  `TypeError: 'HttpBackend' object is not callable`, which the surrounding
  `except Exception` reported as a misleading `RemoteConnectionError`. The
  factory is now split into `get_backend_class()` and `build_backend()`.
- **The published package contains its own subpackages.**
  `find_packages(include=['remote_framework'])` shipped only the root package,
  so `pip install django-remote-framework` produced something that failed on
  first import. CI now builds the wheel, installs it into a clean environment
  and imports every subpackage.
- **`requirements.txt` is UTF-8.** It was UTF-16 with a BOM, which `pip` cannot
  read.
- **`QuerySet.get()` no longer reports "no match" as a connection failure.** A
  generic `except Exception` caught the `ObjectDoesNotExist` the method had
  just raised and re-wrapped it as `RemoteConnectionError`.
- **`save()` on a new instance creates instead of failing.** Django initialises
  an unset `CharField` primary key to `''`, not `None`, so every new instance
  looked like an existing one and issued a `PUT` against a URL with no id.
- **`save()` and `delete()` no longer flatten API errors.** A 400 with per-field
  validation detail arrived as a bare "connection failed"; `RemoteAPIError` now
  propagates with its `status_code` and body intact.
- **`len(qs)` no longer costs an extra request.** It called `count()`, and since
  `list()` uses `__len__` as a length hint, every materialisation made two
  round trips. It now evaluates and caches once, matching Django. It also no
  longer disagrees with `len(list(qs))` when a limit is in play.
- **`RemoteFrameworkMixin.ordering_fields` and `.search_fields` no longer
  recurse infinitely.** Each was a property that read the attribute it was named
  after, so it called itself. The only classes it did not break were the ones
  that overrode it — that is, the ones that did not need it.
- **`remote_id` declares a `max_length`,** which raised the `fields.E120` system
  check on database backends without unlimited `CharField` support.
- **The manager honours the configured backend.** It hard-coded `'http'`, so
  neither `REMOTE_MODEL_BACKEND` nor a per-model preference had any effect.
- **`remote_framework.logging` no longer claims to redact anything.** Its
  docstring promised "all logged data is sanitized to avoid leaking
  credentials" over a module that is a `logging.getLogger()` wrapper and
  nothing else. A false security guarantee is worse than none, because it is
  the reason nobody adds the filter that would actually do it. The docstring
  now says what the module does and shows the filter to add.

### Security

- **Auth-method credentials rotate without a restart.** `token`, `basic`,
  `jwt` and `oauth2` read their secrets once, when the backend was built, so
  a rotated token or password reached a running service only with a
  restart -- and a team that has to restart to rotate rotates less. They now
  keep the reference and resolve it on each request, through its cache, as
  request signing always did; they are still read once at build time, so a
  missing secret fails at startup naming it. A reference in a model's
  `remote_auth_config` no longer reaches the header as its `repr`.
- **Credentials in URLs are redacted from every log record and exception
  the library writes.** A token in a query string, or the signature of a
  presigned URL followed through a redirect, was logged at debug on every
  request, at warning on every retry and inside every connection error --
  the texts that get pasted into issues. The password in `user:password@` and
  every query parameter named like a credential (`token`, `api_key`,
  `X-Amz-Signature`, `sig`, `code` ...) now read `***`;
  `REMOTE_MODEL_REDACTED_QUERY_PARAMS` adds names, and
  `remote_framework.logging.RedactingFilter` applies the rule to an
  application's own handlers. Prose is never touched: only what follows `?`,
  `&` or `;`. A deprecated service is named by host and port, never by a
  netloc that could carry userinfo.
- **Each remote model now has its own backend cache.** Django gives every
  model that inherits `objects` from the abstract `RemoteModel` a shallow
  copy of the manager, and the copy shared the dictionary of cached
  backends. Every remote model in the process therefore shared one cache
  under one key: the first model to build a backend lent it to all the
  others, with its `remote_auth_config` -- its token -- and its timeouts. A
  model whose token was meant for one service sent it to every other.
  `RemoteManager.__copy__` now gives each copy its own cache and lock.
- **Under the `internal` profile, traffic no longer leaves through the
  environment's proxy.** A proxied connection never reaches the pinned
  connection class: the proxy resolves the name and connects wherever it
  likes, so with `HTTPS_PROXY` set -- often an accident of the base image --
  the address pin and the rebinding protection silently stopped applying.
  `internal` now sets `trust_env = False` on its session, and refuses a proxy
  passed explicitly with a `ConfigurationError` instead of ignoring it.
  `REMOTE_MODEL_TRUST_ENV_PROXIES = True` turns proxies back on;
  `public` and `dev` behave as before. `remote doctor`'s `transport.proxy`
  is now a note when the proxy is ignored and a warning naming the setting
  when it is turned back on under `internal`. **Behaviour change:** a
  deployment that relied on a proxy under `internal` has to set the setting.
  `trust_env = False` also stops `requests` reading `.netrc`.
- **A CA bundle in the environment no longer replaces the configured one.**
  `requests` reads `REQUESTS_CA_BUNDLE` (and `CURL_CA_BUNDLE`) on every call
  and lets it override `session.verify`, so wherever the variable was set --
  corporate images, CI containers -- a private CA configured with
  `REMOTE_MODEL_TLS_CA_BUNDLE` was ignored. Servers the private CA never
  vouched for were accepted on the word of whatever the environment bundle
  trusts, and servers it did vouch for were refused. The backend now passes
  the trust store on every request. With no bundle configured, the
  environment bundle still counts, as the stand-in for the system store.
- **Short-lived service tokens, with the audience checked before they are
  sent.** `REMOTE_MODEL_AUTH_METHOD = 'service_token'` reads a token from a
  file the platform rotates, or from a callable. A token minted for the
  catalog service and attached to a request to billing hands billing a
  credential it can replay against catalog — nothing looks wrong at either
  end, and the confused deputy is the client — so a token whose `aud` does not
  contain `REMOTE_MODEL_TOKEN_AUDIENCE` is not sent, and neither is one with
  no audience at all. Refresh happens *before* expiry rather than after, since
  refreshing after it guarantees a window of failures on every rotation, and
  exactly one thread refreshes at a time: a stampede of concurrent refreshes
  can invalidate a rotating credential for all of them. A thread that still
  holds a usable token is never held up by someone else's refresh.
- **Signed requests, with replay protection that is not optional.**
  `REMOTE_MODEL_SIGNING_KEY` signs method, path, query, timestamp, nonce and a
  hash of the body on the *prepared* request — the only place the query string
  and body are what will actually be sent. `RemoteSignatureMiddleware` is the
  answering half. A signature alone is replayable, so age and nonce are
  checked as part of verification rather than as an extra; the nonce is
  recorded only after the signature verifies, so nobody can burn a nonce with
  unsigned traffic. The host is deliberately not signed — a proxy may rewrite
  it — which means a signing key belongs to exactly one pair of services.
- **mTLS, with the rotation that makes it survive contact with SPIFFE.**
  `REMOTE_MODEL_TLS_CLIENT_CERT`, `_CLIENT_KEY`, `_CA_BUNDLE` and `_VERIFY`
  expose the client certificate and the trust store, checked when the backend
  is built so a wrong path is a `ConfigurationError` naming it rather than an
  opaque `SSLError` on the first request. `REMOTE_MODEL_TLS_VERIFY = False` is
  refused outside the `dev` profile. A client certificate now satisfies the
  `internal` profile's identity requirement — it proves possession of a
  private key that never left the process, which a header cannot. And because
  a workload certificate is short-lived by design, the backend watches the
  files: `requests` reads the path per request but the handshake happens once
  per connection, so without this a pooled connection keeps presenting the
  certificate it was opened with until that one expires — with the files on
  disk fresh and nothing in the configuration changed.
- **Workload identity: the peer's SPIFFE ID is verified.**
  `REMOTE_MODEL_SPIFFE_TRUST_DOMAIN` and `REMOTE_MODEL_SPIFFE_ALLOWED_IDS`
  require the peer to present an SVID from a given authority, or one exact
  identity. A SPIFFE ID lives in the certificate's URI SAN, where ordinary
  TLS verification does not look — it matches a hostname against the DNS SANs,
  which a workload certificate often does not have at all. So configuring an
  identity **replaces** the hostname check rather than relaxing it: the
  connection is refused, and the request never sent, unless a verified SVID
  matches. Requiring an identity while verification is off is refused
  outright, since an identity read from an unverified chain proves nothing.
- **The connection goes to the address that was validated.** Resolving a name,
  approving what came back and then handing the *name* to the socket layer
  leaves the two lookups free to disagree. An attacker who controls DNS for a
  name this service can be made to fetch answers the first query with a public
  address that passes every check, and the second — milliseconds later — with
  `169.254.169.254`; the check passes and the connection lands on the metadata
  service. Validating the name more carefully does not close that window, so
  `URLValidator.approve()` now returns the addresses it cleared and
  `remote_framework.transport` dials them. The hostname still builds the `Host`
  header, still travels as TLS SNI and is still what the certificate is
  verified against — only the TCP destination is fixed. A name with several
  records keeps its failover; traffic through a proxy is not pinned, because
  the proxy resolves the origin and nothing this process does to a socket
  changes that. `REMOTE_MODEL_PIN_ADDRESS` turns it off.
- **Security profiles replace the loose booleans.**
  `REMOTE_MODEL_SECURITY_PROFILE` is one of `public`, `internal` or `dev`.
  `REQUIRE_HTTPS = True` plus a blanket block on private ranges rejected
  exactly the traffic this library exists to serve — intra-cluster calls run
  over `10.x` and are usually plain HTTP behind a mesh — so the only sensible
  reaction was to switch both off globally. `internal` allows private
  addresses and plain HTTP, and in exchange refuses `auth_method = 'none'`: if
  the transport carries no identity, the request must. An explicit
  `REMOTE_MODEL_REQUIRE_HTTPS` still overrides the profile.
- **The rejection message points at a profile, not at an off switch.** It used
  to say "set `REMOTE_MODEL_REQUIRE_HTTPS=False`", which disables the check
  everywhere. A defence everybody switches off is worse than no defence.
- **SSRF validation resolves the host and checks every resulting address.** The
  previous check matched a regex against the hostname *text*, and eight of
  eleven probes walked through it: `127.0.0.1` (only `^0\.` was blocked, not
  `127.0.0.0/8`), `localhost`, every IPv6 address including `::1` and
  `fd00::/8`, all four obfuscated notations of an IPv4 address
  (`http://2130706433/`, `0x7f000001`, `0177.0.0.1`, `127.1` — every one of
  them `127.0.0.1`), and any DNS name pointing at a private host, including
  `metadata.google.internal`. All eleven are now blocked under `public`.
- **Link-local addresses and metadata hostnames are blocked in every profile**,
  including `dev`. `169.254.169.254` and `metadata.google.internal` hand out
  cloud credentials and are never a legitimate destination here.
- **Redirects are revalidated hop by hop.** `requests` followed them on its own
  and nothing rechecked the destination, so a 302 to
  `http://169.254.169.254/` passed every check the original URL had to clear.
  `allow_redirects` is now off and the chain is walked explicitly.
- **Security failures are no longer retried.** A refused destination was retried
  `max_retries` times and then re-wrapped as `RemoteConnectionError`, hiding
  both that it was a security decision and why.
- **Error response bodies are truncated before reaching a message.** The whole
  body went into the exception text, and from there into logs and Sentry.
  `RemoteAPIError.response_data` now carries the *parsed* JSON when it parses,
  so a DRF 400 stays a dict of field errors instead of being flattened to text.
- **The server mixin no longer exposes every model field.** It auto-discovered
  all of them for filtering, searching and ordering — on a `User` viewset that
  published `password` as a filterable field, and `?password__startswith=...`
  turns that into an oracle for the hash. Exposure is now an explicit whitelist
  via `remote_fields`; omitting it raises `ImproperlyConfigured`.
- **`exclude__` parameters honour the same whitelist as inclusions.** They
  bypassed it entirely, which reopened the leak above from the other side.
- **Sensitive field names stay excluded even under `remote_expose_all_fields`.**
  Names containing `password`, `secret`, `token`, `hash`, `signature` and
  similar are never auto-discovered.

### Changed

- The Flask adapter reads `app.config` through `MappingSource`, so its
  settings report `Flask app.config` as their origin.
- **Breaking for Django users: `remote_framework.RemoteModel` is the model
  that needs no framework, and the Django model moved to
  `remote_framework.django`** (ADR-032, the maintainer's decision). Change
  `from remote_framework import RemoteModel` to
  `from remote_framework.django import RemoteModel` in a Django project. A
  class that still imports the old name and has a `Meta` or Django fields is
  refused when it is declared, with that import in the message; one declared
  with only `contract=` gives no signal and becomes the core model, which
  queries and saves the same way but is no Django model (no forms, no admin).
  `from remote_framework.models import RemoteModel` still gives the Django
  model until 1.0, with a `DeprecationWarning`; importing the module alone,
  as Django does when it loads apps, does not warn.
- **The documentation, README and package description say what the library
  is: framework-agnostic.** They led with Django (first in every list, a
  "Django model" beside the servers in the hero) as if it were the framework
  the library was for. The core depends on no web framework; FastAPI, Flask,
  Django, any ASGI or WSGI app and gRPC are served by one handler, and the
  Django model and FastAPI dependencies are adapters for those frameworks'
  idioms. The introduction now says so in a section of its own.
- **The README is the package's page, and short.** It opened with a
  hand-written `RemoteModel` and `mock_remote_model`, repeated a settings
  table that had fallen behind `config.py`, and ran to 1,246 lines. It now
  opens with a contract, serves, calls and tests it in a minute, lists what
  production needs, and links the documentation for the rest. Its examples
  run in `tests/test_docs.py`, and its links are absolute, since PyPI shows
  it away from the repository.
- **`mock_remote_model()` warns that it is leaving** (`DeprecationWarning`,
  pointing at the test that called it), as the testing guide already said:
  it interprets filters itself, so a test can pass against behaviour the
  service does not have. `fake()` replaces it; it is removed in 0.6.0.
- **The distribution is `remote-framework`**, and the repository
  `joegsuero/remote-framework`. `django-remote-framework` no longer described
  a library that serves FastAPI, Flask and gRPC as much as Django; it was
  never published under either name, so nothing installed breaks. The import
  name is `remote_framework`, as before, and every `pip install` hint in an
  error message names the new distribution.
- **A hand-written `RemoteModel` whose `REMOTE_SERVICES` section is gRPC**
  is refused with the reason (it speaks HTTP; declare it with `contract=`),
  instead of failing on the first request.
- **`fake().attach()`** serves a model declared with `contract=` at the
  versioned path its endpoint carries, and one written by hand as before.
- **The generated client's `objects.create()`** checks the operation and
  judges the values before the request, as `.create()` on the resource did;
  `objects.get(pk=...)` alone fetches the record by its key.
- **An action's implementation gets a deep copy of the record**, and
  `MemoryStore` hands out and keeps deep copies. A nested value edited in
  place inside a shallow copy reached the answer without being stored.
- **A `Resource` used as a field's type** is refused with
  `Field(ref='Categoria')` as the advice, now that a nested structure has its
  own name (`Message`).

- **Plaintext gRPC under a profile that requires TLS is refused when the
  backend is built**, naming `grpcs://`. It used to be refused at the first
  call, in words about an `http` URL nobody wrote.
- **DRF scopes an `Idempotency-Key` by the key id that signed the request**
  (`request.signed_by`), then by the authenticated user. Behind
  `RemoteSignatureMiddleware` DRF has no user, so every caller shared one
  scope (ADR-028).

- **`idempotency_key` is a reserved field and parameter name**: the generated
  client takes it as the write's key.

- **`contract diff` judges a tighter `max_length` by the field, not the
  resource.** A shorter `max_length` on a read-only field of a writable
  resource was reported breaking, though no client writes it. It is now
  compatible there, as the new constraints are (ADR-027).

- `MemoryStore`'s `generate=` fills only what a create does not bring, so a
  create hook can compute a read-only field. Whether such a field is filled at
  all is checked by `ResourceHandler` when it is built (a create hook counts),
  no longer by the store's constructor.
- **`RemoteSettings` refuses a name the library does not read**, naming the
  closest one. It used to drop it: `REMOTE_MODEL_SIGNNG_KEY` left requests
  unsigned without a word. Nine settings read with a default at their call
  site (the auth methods' credentials and options) are now declared as real
  names in `config.READ_WITH_A_DEFAULT`.
- `contract_router` puts its `dependencies` on each contract route instead
  of the router, so the health route stays reachable by a probe.
- The `User-Agent` is `remote-framework/<version>`; it read a setting,
  `REMOTE_MODEL_VERSION`, that never existed.
- A store whose `update()` takes no `expected` can no longer serve a resource
  with actions: `ResourceHandler` refuses to build, rather than serve them
  without the guarantee. On `DjangoStore`, an action's write is a
  `QuerySet.update()` and no longer runs `save()` or its signals; `auto_now`
  columns are still set.
- **The generated server runs on a framework-free core (ADR-013).**
  `remote_framework.handler.ResourceHandler` decides everything that is not
  HTTP and not storage -- page sizes, what a write carries, wire forms, output
  validation -- over a five-method `Store`; `MemoryStore` is the in-memory one
  the fakes will use, and `remote_framework.server.DjangoStore` the queryset
  one. The query string is read by `binding.rest.parse_list`, the inverse of
  the client's encoder, with a property test sending random filters through
  both. `serve()` is now a DRF `ViewSet` over the handler with the same
  routes, statuses and errors; its existing tests pass unchanged. Dates in
  filters are parsed with the standard library instead of `django.utils`.

- **Django is now an extra: `pip install "remote-framework[django]"`.**
  The contract, the HTTP client, the security and resilience layers and the
  CLI work without it, and a service in another framework should not have to
  install Django to call a Django one. **If you installed the package with no
  extras and use `RemoteModel`, add `[django]`.** `[server]` pulls Django in
  itself. Importing `remote_framework.models`, `.manager`, `.mixins` or
  `.server` without what they need raises an `ImportError` naming the extra
  to install. A CI step installs the bare wheel and checks the core works
  there.

- **The HTTP backend is three pieces now (ADR-010), with no change in
  behaviour.** The REST binding -- URLs, list parameters, the page envelope --
  is pure functions in `remote_framework.binding.rest`. The request policy --
  retries, backoff, the circuit breaker, the deadline, the auth refresh,
  redirect revalidation, spans and metrics -- is `remote_framework.pipeline`,
  written once as a generator that asks for `Send` and `Sleep` effects
  instead of performing them, so an asynchronous client can drive the same
  policy. `requests` and `urllib3` are confined to
  `backends.http_transport.RequestsTransport`, which translates network
  failures into `TransportError` / `TransportTimeout`; `RemoteConnectionError`
  is still chained to the library's original exception, and the retry
  metric's `error.type` is still the library's type. The policy imports
  without `requests`. `HttpBackend`'s constructor, methods and `session` are
  unchanged.

- **The HTTP client no longer needs Django to import.** The request body
  encoder, `remote_framework.codec`, replaces the `DjangoJSONEncoder`
  subclass in `utils/serializers.py`, whose single import made the whole
  client -- `backends`, `query`, `testing` -- unimportable outside Django.
  Every value keeps its wire form (tested against the old encoder); `Enum`
  now travels as its value, and a value with no JSON form raises a
  `TypeError` that says what to convert it to. Model instances and lazy
  translation strings are still understood, without importing Django.
  `remote_framework.utils.serializers` remains, as aliases.

- **BREAKING: retries are limited to idempotent methods.** Every method was
  retried, `POST` included. A timeout after the server processed a write
  created a second resource — one order became two. `GET`, `HEAD`, `OPTIONS`,
  `TRACE`, `PUT` and `DELETE` are retried; `POST` and `PATCH` are not, unless
  the caller sends an `Idempotency-Key` header asserting the server
  deduplicates by it. The exhaustion message says so.
- **Retries back off exponentially with full jitter.** There was no backoff at
  all: three immediate retries against a service that is already struggling is
  a retry-storm generator, not a mitigation. The delay is drawn from
  `[0, base * 2**attempt]`, because a fixed delay re-synchronises every client
  that failed together. Tunable via `REMOTE_MODEL_RETRY_BACKOFF` and
  `REMOTE_MODEL_RETRY_BACKOFF_MAX`.
- **A 401 refresh no longer consumes a network retry.** The two were sharing
  one counter, so an expired token could eat the budget a real network failure
  needed. A 401 means the server answered, so an auth refresh is retried
  whatever the method.
- **BREAKING:** ViewSets using `RemoteFrameworkMixin` must declare
  `remote_fields` (or a per-capability `remote_filter_fields` /
  `remote_search_fields` / `remote_ordering_fields`). Set
  `remote_expose_all_fields = True` to restore the previous behaviour, minus
  the sensitive names.
- **BREAKING:** minimum supported versions are now Python 3.9 and Django 4.2.
  Python 3.7 and Django 3.2 are both out of support upstream.
- **PyJWT is an optional dependency.** It was imported at module level and was
  therefore required by every install; it is now imported on demand and lives
  behind the `jwt` extra.
- **`django.contrib.sessions` is no longer pulled in unconditionally.** Auth
  classes resolve lazily, so an install that only uses token auth no longer
  imports the session backend.
- **The core imports without Django configured.** Seven modules imported
  `django.conf.settings` at module level, contradicting the framework-agnostic
  `config.py`. Settings now resolve through a lazy proxy that reads Django on
  every access when it is available.
- **Settings resolve on access, not at import time.** The global `SETTINGS`
  object was a snapshot taken when the module was first imported, so importing
  before `django.setup()` — or changing settings in a test — had no effect.
- Packaging moved from `setup.py` to `pyproject.toml`.
- `RemoteQuerySet` builds its backend lazily, so one constructed without an
  injected backend now works instead of raising `AttributeError`.
- **A half-open circuit no longer gets stuck.** The breaker admits exactly one
  trial request while recovering, and the slot was only released by recording a
  success or a failure. Any other way out of the request -- a redirect refused
  by the URL validator, a spent deadline, a bug in the caller -- left the trial
  marked in flight forever, so the circuit stayed half-open and rejected every
  subsequent call without ever admitting another trial. `CircuitBreaker.release()`
  now gives the slot back without counting it as evidence about the host.

### Added

- **The SQLAlchemy table, declared from the contract** (ADR-053).
  `table_for(Catalogo.Producto, metadata)` returns the table
  `SQLAlchemyStore` checks for: a column per field of the type it needs, NULL
  only where the contract allows it, the key as primary key (autoincrement or
  `uuid4` when the server assigns it), and an index on every field a client
  may filter or order by. `types=`, `unique=` and `name=` say what the
  contract does not. Then `metadata.create_all(engine)`, or Alembic.
- **Contracts that mypy and pyright read as written** (ADR-052). `Field` is
  typed as a function answering the annotation's type, as
  `dataclasses.field()` is, and `Resource` and `Message` carry
  `dataclass_transform`, so `precio: Decimal = Field(ge=0)` is a `Decimal`
  and a record or a message built with a wrong type, an unknown field or a
  missing one is a type error. An action may return its resource as
  `'Catalogo.Producto'` or `typing.Self`, which a type checker resolves. At
  runtime the class is `FieldOptions` and `Field` its alias; nothing else
  changes.
- **Users' bearer tokens verified at the edge** (ADR-051).
  `remote_framework.bearer.bearer(issuer=, audience=, jwks_url=)` is an
  `authenticate` for any door, and `remote_framework.fastapi.bearer` and
  `remote_framework.flask.bearer` its dependency and `before_request`. The
  algorithms are the service's (RS256 and ES256; never `none`, never HMAC
  beside a key set), `exp`, `iss` and `aud` are required, the provider's keys
  are cached and fetched again for an unknown key id at most once per 30
  seconds, and a provider that is down is a 503 from a dependency, not a 401.
  The caller is the token's subject, with its claims. `secret=` checks HS256
  tokens instead. A refused token's 401 carries `WWW-Authenticate`.
- **Another service's errors answered in Django and in any ASGI or WSGI app**
  (ADR-050). `RemoteErrorMiddleware` in `remote_framework.middleware`,
  `remote_framework.asgi` and `remote_framework.wsgi` answers an error of the
  generated client that escapes a view by whose fault it is, as FastAPI's and
  Flask's `install_error_handlers` already did: 400 or 422 by field, 404, 409,
  503 or 504 with `X-Remote-Dependency: failed`, or 502.
- **Log lines that say which request wrote them** (ADR-049).
  `logging.ContextFilter` adds `correlation_id`, `trace_id`, `span_id`
  (OpenTelemetry's when it is configured), `caller` and `user_id` to every
  record, and `logging.JsonFormatter` writes one JSON object per line with
  them. Configuring logging stays the application's; the production guide
  has a `dictConfig`.
- **Server metrics** (ADR-049): `http.server.request.duration` by method,
  route template and status for every request a door serves, and the
  counters `remote_framework.server.refused` (by reason),
  `remote_framework.server.idempotency` (by outcome) and
  `remote_framework.server.conflicts` (by resource and outcome). No metric is
  labelled by path, caller or user.
- **A limit on the request body** (ADR-048). Every HTTP door reads at most
  `REMOTE_MODEL_MAX_BODY_SIZE` bytes, 1 MiB by default, and answers a bigger
  body `413`: before reading it when `Content-Length` says so, and as soon as
  a chunked body passes the limit otherwise. The signature middlewares and
  the FastAPI and Flask `signed()` check it too. `None` reads any size.
- **`GET <mount>/_ready`**, a readiness probe at every HTTP door (ADR-048):
  `200` when the service's own stores, its idempotency store and the shared
  nonce store and undo journal answer, `503` naming those that do not. It
  never asks another service. `SQLAlchemyStore`, `AsyncSQLAlchemyStore`,
  `DjangoStore` and the Redis stores have `ready()`; a store of your own
  takes part by having one.
- **Python 3.14** is supported and in the CI matrix, with Django 5.2 to 6.1
  (ADR-047). The settings parser reads `X | None` as it reads `Optional[X]`.
- **`AsyncSQLAlchemyStore`** (ADR-046, accepted): the SQLAlchemy store over
  an `AsyncEngine`, awaited on the loop by `asgi_app()` and
  `contract_router()` instead of sent to a thread. It shares every check,
  conversion and statement with `SQLAlchemyStore`, so the two answer a query
  alike, and it passes `AsyncStoreConformance` and the door battery. A
  `with_the_write()` step that is an `async def` gets the `AsyncConnection`
  and is awaited; a plain one gets a `Connection` on the same transaction,
  so an outbox step written for `SQLAlchemyStore` runs unchanged. Needs
  `sqlalchemy[asyncio]` and an async driver. Each store now refuses the
  other's engine when built, naming the right store.
- **Serving on an event loop** (ADR-045, accepted). A store's methods, a
  hook (a coroutine function or an async generator), an action, the
  idempotency store, `authenticate` and an undo step's `undo` and
  `still_needed` may be `async`. `asgi_app()` and `contract_router()` await
  them and run every plain call in a thread of its own; an app with nothing
  `async` is served as before, each request in one thread.
  `ResourceHandler.alist/aget/acreate/aupdate/adelete/aact` and
  `ContractApp.ahandle()` are the awaitable forms; `AsyncStore`,
  `AsyncMemoryStore`, `saga.aundo_later()`, `saga.areconcile()` and
  `conformance.AsyncStoreConformance` are new. `wsgi_app()`, Flask's
  `contract_blueprint()`, DRF's `serve()` and `grpc_server()` refuse to start
  with an `async` part, naming it, as does `ContractApp.handle()`; recording
  an `async` undo step without a loop is refused before the step is taken.
  The handler's rules are written once, as a generator of effects with a
  blocking and an async driver (`remote_framework.effects`), so the two
  cannot drift apart.

- **A mixed example, `examples/django-fastapi`** (task 4.3). A Django catalog
  (`serve()` over a model, settings from `remote.toml`) and a FastAPI orders
  service (`contract_router` over SQLAlchemy, core `RemoteModel`, the ASGI
  middlewares, no Django) call each other in both directions, each direction
  signed with its own key, under the `internal` profile: placing an order
  reserves stock in the catalog and compensates if the order fails, retiring
  a product asks orders whether one is still placed. `docker compose up` runs
  both with Jaeger; `smoke.py` walks through it; a CI job of its own starts
  the services as processes, checks the trace's shape, then runs compose.

- **A public conformance suite, `remote_framework.conformance`** (ADR-036,
  accepted). The exam every built-in store, door and fake passes now ships in
  the wheel, so a store written over another database or an adapter for
  another framework can sit it: inherit `StoreConformance` and write
  `make_store(resource, rows)`, or inherit `AdapterConformance` and write
  `make_app(service, stores, actions)`, and pytest collects the whole battery.
  The real generated client calls the piece in the same process, through an
  ASGI scope or a WSGI environ, against a fixed contract and answers written
  out by hand. pytest is not a dependency: the module asks for it by name.
  The repository's own suite now runs on these classes, and gains a Flask
  row. Experimental: a later version can add a test a piece does not pass.
- **Type hints across the package, checked by mypy** (ADR-034). Every
  function and method of `remote_framework` is annotated, and the wheel ships
  `py.typed`, so mypy and pyright read the types of the installed package: a
  `configure(from_env='yes')` or a misplaced argument to `client()` is now
  reported in the caller's code. The names the root package hands out lazily
  are declared for type checkers too. `mypy` is configured in
  `pyproject.toml`, added to the `lint` extra and run in CI. No runtime
  behaviour changes; Python 3.9 still imports every module.
- **Configuration from sources, for services without Django** (ADR-033).
  `configure(FileSource('remote.toml'), from_env=True, **settings)` applies
  a TOML file (`[tool.remote_framework]` in `pyproject.toml`), the
  environment and keyword arguments in that order, the last one winning;
  everything is checked before anything is set, so a misspelt name in any
  source leaves nothing half applied. `EnvironmentSource`, `MappingSource`
  and a `Source` base for a project's own. In a file, a secret is a
  reference, `{ env = "NAME" }` or `{ file = "/path" }`, converted only where
  a secret belongs. `settings.origin(name)` and `settings.sources()` say where
  each value came from. TOML needs `tomllib` (Python 3.11+) or the new `toml`
  extra. Django's `settings.py` is read first, as before. Every source uses
  the same `REMOTE_MODEL_*` names, a prefix the maintainer decided to keep.
- **`remote doctor` without Django**: `--config FILE` (repeatable), `--env`
  and `--app MODULE[:FUNCTION]` configure the library as the service's
  startup would and audit that. They cannot be combined with `--settings`. A
  secret that came from the environment is no longer reported as written into
  the settings, one written in a file is named with the file, and the summary
  lists the sources.
- **A `RemoteModel` that needs no web framework**, now
  `remote_framework.RemoteModel` (ADR-032):
  `class Stock(RemoteModel, contract=Inventory.Stock)` is a record of the
  declaration that saves and acts on itself in FastAPI, Flask or a script.
  `save()` sends only the fields that changed, as a `PATCH`, and nothing when
  none did, so a change someone else made meanwhile survives; a new record is
  created with the fields it was given. `delete()`, `refresh()`, every action
  as a method, and the awaited `asave()`, `adelete()`, `arefresh()` and
  `a<action>()`. A changed read-only field is refused instead of dropped.
  **The records `client()` answers are now such models**, bound to that
  client's backend: `client(Inventory).Stock.get(pk).save()` works. They
  still equal a record of the declaration with the same values, and a pickle
  carries them as one. `fake()` used as a context attaches to these models
  too.
- **Pydantic models generated from a contract**, `remote_framework.pydantic`
  (the `pydantic` extra): `model_of(Inventory.Stock)` for an answer,
  `purpose='create'` for what a create carries and `purpose='update'` for a
  `PATCH`, with the contract's types, nullability, choices, bounds, lengths,
  patterns and defaults. A record validates as it is, so the model works as
  a FastAPI `response_model`.
- **The signature, context and deadline middlewares for any ASGI or WSGI
  app**: `RemoteSignatureMiddleware`, `RemoteContextMiddleware` and
  `RemoteDeadlineMiddleware` in `remote_framework.asgi` (FastAPI, Starlette,
  Litestar, Quart) and `remote_framework.wsgi` (Flask, any WSGI app), the
  same three Django has. Until now only the contract's own routes got the
  deadline, the request context and the signature check outside Django; an
  app's own routes got none of them. Their rules live once, in
  `remote_framework.inbound`, which Django's middlewares, these and every
  door now share, so no framework can believe a header another refuses.
  Django's middlewares keep their names, settings and behaviour. The
  signature middleware reads the body, checks it and hands the same bytes on;
  the key id that signed is `current_caller()` while the app serves the
  request, `request.state.remote_caller` in Starlette and FastAPI and
  `environ['remote.signed_by']` in WSGI. A door or a `contract_router`
  behind it takes that caller instead of verifying again, which would have
  found the nonce spent and refused the request as a replay. A request that
  arrives with no correlation id keeps the one the context middleware made
  for it: the door used to make a second one, so the handler's logs carried
  an id the caller never received.
- **A Flask adapter, `remote_framework.flask`** (the `flask` extra), with the
  same pieces FastAPI has. `contract_blueprint(...)` serves a contract as a
  `Blueprint` over the shared `ContractApp`, so it answers exactly as the
  other doors do, under any prefix and behind `DispatcherMiddleware`; who
  calls is decided by `authenticate=`, by Flask `before_request` functions
  that leave the caller in `g.remote_caller`, or by `anonymous=True` in so
  many words. `RemoteFramework(app)`, or `init_app` in a factory, reads the
  `REMOTE_MODEL_*` and `REMOTE_SERVICES` keys of `app.config`, wraps the app
  in the WSGI context and deadline middlewares (and the signature one with
  `signatures=True`), and answers the generated client's errors that escape
  the app's own routes with 400, 404, 409, 503, 504 or 502. Settings stay
  process-wide, so two apps in one process that give the same setting
  different values are refused rather than one silently winning.
  `remote_client(Service)` gives one client per app and service, which
  `remote.override(...)` replaces with a fake in tests. The error table is
  now shared with FastAPI's `install_error_handlers` in
  `remote_framework.inbound`.
- **A load benchmark**, `benchmarks/load.py`: the handler alone, then HTTP
  and gRPC over loopback, from one and eight threads, signed and not, with
  p50/p95/p99. Its numbers and how to read them are in the production guide;
  `tests/test_benchmarks.py` keeps the script running.
- **Project policy for a published package**: `SECURITY.md` (private
  reporting through GitHub, supported versions, response time), Dependabot
  for the dependencies and the actions, issue and pull-request templates,
  and a versions-and-deprecations policy in the release guide.
- **Authorization by caller, in the contract.** `class X(Resource,
  callers=[...])` names the identities that may call every operation and
  action of a resource; a mapping names them per operation (and must name
  every one, with `'actions'` as the default for actions); `@action(callers=
  [...])` narrows one action. Every door -- `serve()`, `contract_router`,
  `wsgi_app`, `asgi_app`, `grpc_server` and `fake()` -- answers `401` to a
  request it did not authenticate and `403` to a caller the contract does
  not name, in the handler, before the record or the body is looked at. The
  caller is the identity the door verified (the key id that signed, the user
  DRF authenticated, `request.state.remote_caller` in FastAPI), kept in its
  own context variable that never travels to the next service and is never
  read from a header. Exported as `x-remote-callers` on each OpenAPI
  operation, with its 401 and 403, and read back; `remote contract diff`
  calls removing a caller or restricting an open operation breaking.
  `fake(..., caller=...)` and `served.calling_as(...)` test it.
- **Nonces and idempotency keys shared in Redis** (`redis` extra,
  `remote_framework.redis`). `RedisNonceStore` and `RedisIdempotencyStore`
  are the Django-cache stores over a four-call adapter: `SET NX EX` for an
  atomic claim, JSON rather than pickle, two-second socket timeouts. Three
  settings turn them on for every door: `REMOTE_MODEL_REDIS_URL` (a secret
  reference is accepted), `REMOTE_MODEL_SIGNATURE_NONCE_STORE` and the new
  `REMOTE_MODEL_IDEMPOTENCY_STORE`. A Redis that does not answer refuses the
  request with `503` (`UNAVAILABLE` over gRPC) through
  `SharedStoreUnavailable`: a signed request is never served without its
  replay check, a keyed write never runs unprotected, and the URL never
  appears in the error. `remote doctor` reports a Redis store without a URL or
  without the package (critical), a password written into the URL (literal
  secret) and a `redis://` URL to another host (traffic in clear). Tested
  against fakeredis and, in CI, against a real Redis 7.
- **A documentation site**, from `docs/guide/*.md`: a quickstart that runs as
  written, contracts, serving, calling, testing, evolving contracts, a
  production checklist, the release plan, a reference with every setting
  (generated from `config.py`) and a page for AI agents. `python
  docs/build.py` writes one self-contained `docs/site/index.html`, plus
  `llms.txt`, `llms-full.txt` and each page as Markdown; `tests/test_docs.py`
  fails when any of it is out of date, runs every runnable example in a fresh
  interpreter, and checks every link between pages.
- **Release automation**: a `v*` tag verifies the version, the suite and the
  files, publishes to TestPyPI, installs from there, publishes to PyPI after a
  reviewer approves (trusted publishing, no stored token), and creates the
  GitHub release. `docs.yml` publishes the site to `gh-pages`.
- **`fake()` checks its seed when it is built**: a record missing a field the
  contract says is never null, or holding a value it rules out, is named by
  resource, position and field. It used to be a 500 on the first read and a
  line in a log.
- **`MemoryStore` and `DjangoStore` take the `Resource` class**, as
  `SQLAlchemyStore` already did, or its spec.
- **`RemoteModel(contract=...)`: the Django model of another service's
  resource, from its contract** (ADR-031). `class Existencia(RemoteModel,
  contract=Inventario.Existencia)` gets a Django field per field of the
  contract (`model_fields.django_field`: kind, null/blank, default, choices,
  `editable`, a `Decimal` without invented precision, lists and messages as
  `JSONField`), and its key, endpoint and service from it. It uses its
  service's transport, gRPC included; its queryset is the generated client's,
  so an undeclared filter or ordering is refused before the request; `save()`,
  `objects.create()` and `delete()` check the operation and judge the
  writable values before sending, and send only writable fields; `clean()`
  gives a form the same problems field by field; each action is a method
  (`existencia.reservar(cantidad=2)`); `objects.get(pk=...)` fetches by key
  and a 404 is `Model.DoesNotExist`. A field, `pk_field`, `remote_endpoint`
  or `remote_service` declared in the class body, or `managed = True`, is
  refused when the module is imported.
- **`remote_framework.E001`**: a hand-written `RemoteModel` with a
  `primary_key=True` field is told to use `pk_field`, instead of Django's
  `models.E026`.
- **Messages: structures without identity in the contract** (ADR-030).
  `class Linea(Message)` declares fields as a resource does, without a key or
  operations. A message can be a field (`lineas: list[Linea]`, `envio:
  Optional[Direccion]`), an action parameter, or what an action answers
  (`-> Cotizacion`; the implementation returns it, or `(changes, message)`).
  It is written whole, stored in a JSON column in its wire form, and judged
  field by field everywhere a field is: the handler names the element and the
  field (`element 1: cantidad: ...`), every answer is checked, and the
  generated client judges before sending and answers instances of the
  declared class. Exported to OpenAPI as a `components` schema with
  `x-remote-message` and read back; a nested protobuf message, in the lock;
  `contract diff` compares it field by field where it is used.
- **A reference to another service** (ADR-029): `Field(ref='catalogo.Producto')`.
  Checked for its spelling only (the other contract is not here), exported as
  `x-remote-ref` and read back. This service's own name with a dot is refused;
  `serve()` refuses a ForeignKey for one.
- **Django 6.0 and 6.1** in the CI matrix (Python 3.12 and 3.13) and the
  classifiers. The whole suite passed on 6.0.11 and 6.1.4 before the change.
- **An `in` member with a comma** (H-17): a server generated from a contract
  reads an `__in` parameter sent more than once as one member per occurrence,
  unsplit, and the generated client (HTTP, async, gRPC) sends such a member
  that way. A hand-written `RemoteModel` still refuses it: dj-url-filter
  would keep the last parameter and answer with the wrong rows.
- **Every server keeps the `Idempotency-Key` promise** (ADR-028, task 7.1).
  A `create` or action sent again under the same key gets the first answer
  without running again, on every door (DRF, ASGI, WSGI, FastAPI, gRPC by
  metadata, `fake()`). Keys are scoped by resource, operation, record and
  caller, tied to the body (another body is a 422), held while running (a
  repeat is a 409) and released on failure. `remote_framework.idempotency`:
  `MemoryIdempotencyStore` (per process, the default) and
  `DjangoCacheIdempotencyStore`; each door takes `idempotency=True | False |
  store`.
- **The generated client takes the caller's key**: `create(...,
  idempotency_key=...)` and any action, sync and async, over HTTP and gRPC.
  With a key, the POST is retried after a network failure.
- **Value constraints in the contract** (ADR-027): `Field(ge=, gt=, le=, lt=,
  min_length=, pattern=)`, on fields and on action parameters
  (`cantidad: Annotated[int, Field(ge=1)]`, or `cantidad: int = Field(ge=1,
  default=1)`). One judge, `contract.constraint_problem`, used by the handler
  on every write and action (400 by field), by the check of every answer, by
  the generated client before sending (`RemoteValidationError` with no
  request, `status_code=None`) and on a field's default and choices. Exported
  to OpenAPI as `minimum`/`exclusiveMinimum`/`maximum`/`exclusiveMaximum`,
  `minLength` and `pattern` (`x-remote-ge`... for a `Decimal`, which travels
  as text), never on filter parameters, and read back. `contract diff` calls
  a tighter constraint on a written field breaking. `Annotated[T, Field(...)]`
  with any other metadata is refused: nothing would enforce it.
- **`Field(read_only=True, initial=0)`** (ADR-027): what every create stores
  in a field no client sends. The handler sets it before any hook;
  `MemoryStore` needs no `generate=` for it and `serve()` no column default.
  Exported as `x-remote-initial`.
- **Write hooks** (ADR-026): `hooks={'Pedido': {'create': fn, 'update': fn,
  'delete': fn}}` on every door and on `fake()`, run after the contract's
  checks and before the store. A generator hook compensates: what follows its
  `yield` runs after the write, or receives the exception if it failed.
  `update`/`delete` hooks run in the same conditional cycle as actions.
- **Another service's failure is answered, not a 500.** A generated-client
  error escaping a hook or an action becomes this request's 400 (with the
  other service's errors by field), 409, 503, 504 or 502.
  `fastapi.install_error_handlers(app)` does the same for an app's own routes.
- **gRPC, from the contract** (`[grpc]` extra, ADR-025). `grpc_server(...)` /
  `grpc_handlers(...)` serve a contract over gRPC from the same stores and
  handlers as the HTTP doors; `GrpcBackend` is the generated client's backend,
  chosen by a `grpcs://`/`grpc://` url or `transport='grpc'` in
  `REMOTE_SERVICES`. Messages are built in memory: no `protoc`. Datetimes
  travel as `google.protobuf.Timestamp`; writes carry a field mask. The
  backend is the HTTP backend with another transport, so retries, the
  breaker, deadlines, auth, signing, traces and metrics are shared; the
  destination is validated and the channel dials the approved address.
  `grpc.health.v1` is answered without authentication.
- `remote contract lock TARGET [--check]` writes the committed protobuf lock
  (field numbers never change; a removed field's is reserved), and
  `remote export --proto` the `.proto` for other languages.
- `client(..., asynchronous=True)`, `client.backend_for()` and
  `transport_of()`; `transport` and `protobuf_lock` in `REMOTE_SERVICES`.
- `remote_framework.configure(**settings)` and `configure(from_env=True)`:
  configure the library in a process without Django (FastAPI, Flask, a
  worker), refusing unknown names and bad `REMOTE_SERVICES` sections at
  startup. `config.settings_from_env()` reads each setting by its name, typed
  by its declaration; JSON for `REMOTE_SERVICES`.
- `remote_framework.fastapi.signed()`: the framework's HMAC signature as a
  FastAPI dependency; the caller lands in `request.state.remote_caller`.
- `objects.search(...)` on the generated client, for `searchable` fields.
- `GET <mount>/_health` on every door (DRF, ASGI, WSGI, FastAPI), answered
  without authentication for liveness probes; `ping()`/`aping()` on the
  generated client.
- `Conflict` (409) in `remote_framework.handler`, and `expected=` on
  `Store.update` of `MemoryStore`, `SQLAlchemyStore` and `DjangoStore`.
  `REMOTE_MODEL_ACTION_CONFLICT_RETRIES` (3).
- `aupdate()`, `adelete()`, `aact()` and `a<action>()` on the generated
  client (`await pedidos.Pedido.acancelar(7)`).
- `backend.act(model, pk, action, params)` and `aact(...)`: how an action
  travels belongs to the backend, so one on another transport implements
  that method instead of URLs.
- `AsyncOnly` (a `TypeError`), raised by a synchronous call on an async-only
  backend and passed through the queryset untouched.
- **FastAPI support (ADR-023).** `remote_framework.fastapi.contract_router(service,
  stores, dependencies=[...])` serves a contract as an `APIRouter` whose routes
  are FastAPI's own -- its `Depends` authenticate them and `/docs` describes
  each one as `remote export --openapi` does, schemas inlined -- while the
  work is `ContractApp`'s, as in the ASGI and WSGI doors: Pydantic validates
  nothing, so a FastAPI server cannot accept what a Django one refuses. With
  no `dependencies`, `anonymous=True` has to be said or the router is not
  built. Links carry whatever the router is mounted under, counted from the
  end of the URL, so a prefix that itself holds `/v1/` works.
  `remote_client(service)` is a dependency giving the service's async client;
  `close_clients()` closes them from the lifespan. `fastapi` extra. Two more
  rows in the conformance suite: FastAPI over memory and over SQLAlchemy.
- **A store over SQLAlchemy (ADR-022).**
  `remote_framework.sqlalchemy_store.SQLAlchemyStore(resource, table, engine)`
  serves a contract from a SQLAlchemy Core table, for FastAPI or Flask without
  Django (`sqlalchemy` extra). Its answers are the Django ORM's -- `exclude`
  keeps NULLs, text lookups escape their wildcards -- date-times in a column
  without time zone are stored and read as UTC, lists live in a JSON column,
  and a duplicate in a unique column is a 400. What the table cannot honour
  is refused when the store is built. Two more rows in the conformance suite:
  ASGI and WSGI over SQLAlchemy.

- **Concurrent calls, and the context carried into threads and queues
  (ADR-021).** `remote_framework.concurrency.fan_out(*calls)` runs callables
  in threads, each under a copy of the caller's context -- deadline, tenant,
  correlation id, trace -- and raises the first error once all have
  finished; `gather()` is the async counterpart. `capture()` turns the
  context into a JSON-safe dict for a task queue, without the backend
  overrides and extra headers that can hold credentials, and `restore()`
  installs it in the worker, re-anchoring the deadline on the worker's clock.

- **An asynchronous HTTP backend (ADR-020).**
  `remote_framework.backends.async_http.AsyncHttpBackend` drives the same
  request policy with `drive_async` over `httpcore` (the new `async` extra):
  `alist`, `aget`, `acreate`, `aupdate`, `apatch`, `adelete`, `arequest`. A
  network backend of its own dials the address the validator approved and a
  stream of its own checks the peer's SPIFFE ID after the handshake, before
  the request is written; tested against real sockets and TLS handshakes. It
  never uses a proxy. `RemoteQuerySet` gains Django's async names -- `async
  for`, `acount`, `aget`, `afirst`, `aexists`, `acreate` -- and the generated
  client checks the contract before an awaited request too. `Fake` gains
  `async_backend()` and `async_client()`.

- **Deprecation (ADR-019).** `Field(deprecated='use x')` travels in OpenAPI
  (`deprecated: true` plus the reason) and makes the generated client warn
  once per process when the field is filtered, ordered or written.
  `@service(..., deprecated=..., sunset='YYYY-MM-DD')` makes the doors and
  `serve()` answer with `Deprecation: true` and an RFC 8594 `Sunset`, and the
  HTTP backend logs and warns once per host when it sees them. **`remote
  contract diff` now fails on removing a field that was never deprecated,
  even across a major version**; deprecating it first is what makes the
  removal pass.

- **Actions: operations that are not CRUD (ADR-018).** `@action(idempotent=...)`
  on a method of a resource declares `POST .../{pk}/<name>/`; its annotated
  parameters are the body and it returns the record or nothing. A server
  (`serve`, `asgi_app`, `wsgi_app`, `fake`) takes `actions={'Pedido':
  {'cancelar': fn}}`, where `fn(record, **params)` returns the changes to
  store, and refuses to start if one is missing. The generated client calls
  `catalogo.Pedido.cancelar(pk, ...)` and sends an `Idempotency-Key` only for
  idempotent actions, which is what makes them retryable. OpenAPI carries
  them (`x-remote-idempotent`), and `contract diff` knows which changes to an
  action break callers.

- **References between resources (ADR-017).** `categoria: int =
  Field(ref='Categoria')`: the service checks the target is one of its
  resources and that its key has the field's type. It travels as the key,
  never nested. `serve()` accepts a `ForeignKey` serving a reference --
  read, written, filtered and ordered by its key column, not by the related
  model's ordering -- and still refuses any other relation. OpenAPI carries
  it as `x-remote-ref`; pointing a reference at another resource is a
  breaking change.

- **Enumerations and lists in the contract (ADR-016).** `Literal['a', 'b']`
  or an `Enum` (reduced to its values, text or integers only) gives
  `FieldSpec.choices`: filtered by equality only, a default among them, a
  value outside them refused on write, on filter and on output. `list[int]`
  gives `FieldSpec.many`: never filtered, searched or ordered, elements never
  null, stored by `DjangoStore` in a `JSONField` in wire form so that lists of
  decimals or dates survive JSON. OpenAPI writes `enum` (with `null` for a
  nullable one) and `type: array`, and reads both back. `contract diff`: a
  removed choice, choices imposed on a free field, and a value turned into a
  list or back are breaking; an added choice is compatible.

- **The client a contract generates: `remote_framework.client.client`
  (ADR-015).** `client(Catalogo).Producto.objects.filter(...)` with the ORM's
  query API, plus `get(pk)`, `create`, `update` and `delete`, configured from
  `REMOTE_SERVICES[name]`, and without Django. Records are instances of the
  resource class the contract declares, with values in their contract types
  (`Decimal`, offset-aware `datetime`, `UUID`). A filter, ordering or
  operation the contract does not allow raises `InvalidFilter` before any
  request. `Resource` subclasses can now be instantiated, as records with
  exactly their declared fields; their `repr` shows the key only.
  `Fake.client()` returns one over the fake.

- **Fakes generated from the contract: `remote_framework.testing.fake`.** The
  `ResourceHandler` over a `MemoryStore`, reached through the client's real
  `HttpBackend` with an in-process transport: it refuses what the server
  refuses, receives filters exactly as the client encodes them, records every
  call, and passes the conformance suite as one more row. As a context
  manager it attaches to every `RemoteModel` declaring the service's
  `remote_service`. `MockBackend` and `mock_remote_model` stay for one
  version.

- **ASGI and WSGI doors (ADR-014).** `remote_framework.asgi.asgi_app` and
  `remote_framework.wsgi.wsgi_app` serve a contract over any `Store`, for
  FastAPI, Starlette, Flask or a bare server, through a shared
  `serving.ContractApp`: the binding's routes, a 405 with `Allow`, the same
  400/404/500 answers as `serve()`, and an unexpected error as a generic 500
  and a log line. A door refuses to start without `authenticate=` or an
  explicit `anonymous=True`; `serving.signed()` verifies request signatures
  over the full path, mount point included. Each request runs under the
  caller's deadline (capped by `REMOTE_MODEL_DEADLINE`), correlation id
  (echoed) and trace; identity headers count only when trusted. A
  conformance suite (`tests/conformance/`) sends the real client to DRF,
  ASGI and WSGI over Django and memory, and requires the same answers.

- **Pagination is part of the contract, and the client follows the pages
  (ADR-012).** `class X(Resource, page_size=50, max_page_size=500)`; 100 and
  1000 by default. The generated server pages every answer: without a
  `limit`, `page_size` records; a `limit` above `max_page_size` is cut down,
  with `next` saying there is more. `HttpBackend.list` keeps asking until its
  `limit`, until the server stops saying `next`, or until `count` rows have
  been seen -- each page with its own parameters and a larger `offset`, never
  by following the `next` URL, which a compromised service could point at an
  internal host. The exported `limit` parameter carries `default` and
  `maximum`; lowering `max_page_size` is a breaking change.

- **The contract says what a write requires (ADR-011).** `Field(read_only=True)`
  for what the server sets, `Field(default=...)` for what a create that omits
  the field stores, validated strictly against the field's type. A field is
  required on create when it is writable, never null and has no default
  (`FieldSpec.required`). **The primary key is read-only by default**: the
  server assigns it unless `Field(pk=True, read_only=False)`. The OpenAPI
  export moves to binding 2: `X.Create`, `X.Write` (PUT) and `X.Patch` replace
  the single `X.Write`, with `required`, `default` and `readOnly`; binding-1
  documents still import. `remote contract diff` reports a newly required
  field, a field turned read-only and a removed or changed default as
  breaking. `serve()` builds its serializer from the contract instead of the
  model, ignores read-only fields a client sends, never moves a record to
  another key on update, and refuses to start where the model contradicts
  the contract. A default on a resource without `create` or `update` is
  refused.

- **Per-service configuration: `REMOTE_SERVICES`.** One section per service
  the process calls, keyed by the service's name; each key is an existing
  setting, lower-case and without the prefix, plus `url` and `profile`. A
  model picks its section with `remote_service = 'catalogo'`. Unset keys come
  from the global settings, so nothing that exists changes. A misspelt key
  raises `ConfigurationError` -- ignored, it would leave the global value in
  force, and for a signing key that is another service's -- and a model whose
  service has no section refuses to build. Auth methods now read their
  credentials from the backend's settings (`BaseAuth(settings=...)`) instead
  of always from the global ones. `remote doctor` audits each service
  (`services.malformed`, findings prefixed `[service]`) and warns when one
  credential is inherited by several destinations
  (`services.shared-credential`). ADR-009.

- **A DRF server generated from the contract** (`remote_framework.server`):
  `urlpatterns = [path('api/', include(serve(Catalogo,
  Producto=Producto.objects.all())))]`. Each resource is served where the
  binding puts it, with the operations it declares and a 405 for the rest.
  The query string of `list` is read exactly as the exported document
  declares it -- both use `openapi.filter_parameters()` -- so the per-lookup
  whitelist the contract promises is finally enforced; an undeclared,
  repeated or ill-typed parameter is a 400 naming what can be used, where the
  mixin ignores an unknown one and a filter nobody applied looks like an
  empty result. `dj-url-filter` is not used. Every answer to `list` is a page;
  without a `limit` it holds every row, since the client does not follow
  `next` yet. **Output validation:** every record is checked against the
  contract before it is sent (`remote_framework.wire`), and one that breaks
  it is a 500 plus a log line naming the resource, the record and the field,
  never the value. The wire form wins over the project's DRF settings: a
  `Decimal` is a string and dates are ISO 8601 whatever
  `COERCE_DECIMAL_TO_STRING` or `DATETIME_FORMAT` say. What a write requires,
  and a `Decimal`'s precision, come from the model. `serve()` refuses to start
  on anything it could not honour -- a missing queryset, a field that is not a
  model column of a compatible type, a NULL column for a field that is never
  null, a column longer than the contract's `max_length`, a key that is not
  unique, date-times without `USE_TZ` -- all reported at once. Without Django
  REST framework the import names the `server` extra. The library's own
  client, pointed at a generated server, gets the local ORM's answer for
  every query of the oracle test. Decisions in
  `.context/decisions/ADR-008-servidor.md`.
- **`remote contract diff OLD NEW`: failing CI on a breaking change**
  (`remote_framework.contract_diff`). It compares two versions of a contract
  -- each an exported `.json` or a `module:Class` -- and sorts every difference
  into breaking or compatible for a client built against the old one. Removing
  a resource, an operation, a field, a lookup, a search or an ordering breaks
  it, and so does changing a type, letting a field become null or identifying
  records by another field; a shorter `max_length` and a field that no longer
  takes null break only a resource that accepts writes. Adding or loosening
  anything is compatible. A breaking change within one version exits 1 and
  says what to do (undo it, or publish the next version and keep serving this
  one); in a new major version the same changes are expected and exit 0.
  Anything that prevents comparing -- an invalid contract, an unreadable
  document, two different services, versions the wrong way round -- exits 2,
  so that 1 only ever means a breaking change. `--json` for tooling. The rules
  and why are in `.context/decisions/ADR-007-cambios-incompatibles.md`.
- **Reading an exported document back into its contract**
  (`remote_framework.openapi.from_openapi`, `loads`). Exact:
  `from_openapi(to_openapi(spec)) == spec` for every valid contract, which the
  tests check on 300 contracts drawn at random over every type, lookup,
  capability and subset of operations. Prose (descriptions, summaries,
  operation ids, tags) is not read, so it can be edited by hand; everything
  that is contract has to follow the binding, and every place that does not is
  reported at once, as a `ContractError` naming where in the document. Only
  documents written under the binding (`x-remote-binding: 1`) are read: a
  foreign document with other paths or pagination would become a contract
  describing a service the client cannot talk to, and the contract cannot yet
  express those differences. This is what `remote contract diff` will compare
  a committed export with. Decisions in
  `.context/decisions/ADR-006-importar-openapi.md`.
  Two changes make the import exact. The exported resource schema names its
  primary key (`x-remote-primary-key`), which was only implied by the item
  path, and a resource with neither `get`, `update` nor `delete` has none.
  And **a contract now refuses a filterable, searchable or orderable field on
  a resource without `list`**: those only ever apply to `list`, so they were
  promises nothing could keep, and ones an export could not carry.
- **`remote export --openapi`: the contract as an OpenAPI 3.1 document**
  (`remote_framework.openapi`). It writes down the REST binding -- how a
  contract travels over HTTP -- in the form code generators, gateways and API
  catalogues read, and it is the specification the server generated from a
  contract will have to meet. Paths are `/v1/productos/` and
  `/v1/productos/{id}/`, the rule `RemoteModel` already uses for an endpoint;
  `list` answers a page; each allowed lookup is a query parameter, with an
  `exclude__` twin, and `in` is one comma-separated parameter; a `Decimal` is a
  string, a `datetime` is RFC 3339 with its offset, a nullable field is
  `[type, "null"]`. Answers require every declared field and stay open to
  fields added later; writes require nothing the contract does not say. The
  same contract gives the same bytes, so the file can be committed and diffed.
  The command imports `module:Class` from the working directory (which the
  console script, unlike `python -m`, does not put on the path) and exits 1
  for an invalid contract and 2 for a usage error. Tests check the document
  with the reference validator (`openapi-spec-validator`, a new test
  dependency), against every parameter the client's encoder can send, and
  against a record serialised by DRF. The rules and why are in
  `.context/decisions/ADR-005-openapi.md`.
- **The contract, in memory** (`remote_framework.contract`) — the first step of
  Phase 3. A service is declared once, with `@service(name=..., version=...)`
  around `Resource` classes whose annotated attributes are fields and whose
  `Field(...)` gives them options: `pk`, `filterable`, `searchable`,
  `orderable`, `max_length`. `contract_of()` returns the contract as frozen,
  comparable, hashable specs (`ServiceSpec`, `ResourceSpec`, `FieldSpec`)
  that validate themselves, so a contract built with no class behind it --
  from an OpenAPI document, for a diff -- obeys the same rules. Nothing is
  derived from it yet: no server, client, schema or fakes.
  It is a whitelist in every direction. `filterable=True` allows `exact` and
  `in` only; range and text lookups must be named, and are checked against the
  field's type (`isnull` only on an `Optional` field). A resource is read-only
  unless its class header says otherwise
  (`class Producto(Resource, operations=['list', 'get', 'create'])`). Types
  come from a closed vocabulary -- `bool`, `int`, `float`, `Decimal`, `str`,
  `date`, `datetime`, `UUID`, alone or `Optional` -- because each has one JSON
  form, an OpenAPI type and a protobuf equivalent; relations, lists, enums and
  dicts are refused for now.
  A declaration is checked when it is imported, and every problem in it is
  reported at once as a `ContractError`. It refuses field names containing
  `__` or ending in `_` (they would split wrongly at the lookup separator),
  non-ASCII names, and names that share the query string with the filters
  (`limit`, `offset`, `ordering`, `search`, `format`, `exclude`) or are taken
  (`pk`, `objects`); a primary key that is missing, doubled, nullable or not
  `int`/`str`/`UUID`; a `Field` with no annotation, a plain default, a stray
  constant or a Django-style `class Meta`, rather than ignoring them; resource
  inheritance, a service that inherits from another class (it would silently
  drop the parent's resources), a resource under an alias, and a resource
  claimed by two services. Rejected values are named by type, never echoed.
  The module imports nothing from Django: a test proves it declares a service
  with `django` made unimportable. The decisions are recorded in
  `.context/decisions/ADR-004-contrato.md`.
- **Secret providers** (`remote_framework.secret`). A setting that holds key
  material can now hold a reference to it -- `EnvSecret`, `FileSecret`,
  `VaultSecret` (KV v1/v2 over Vault's HTTP API, no client library) or
  `AWSSecret` (extra: `aws`, with boto3 imported only on first read). Until
  now every signing key and credential came from `settings.py`, which puts it
  in the repository and in every image built from it, with no expiry and no
  record of who read it.
  References are objects rather than `'env:NAME'` strings, so a password that
  happens to start with `env:` can never be looked up instead of used, and
  their `repr` names the source, never the value; they refuse to be pickled,
  since a pickle would carry the cached value with it. `get_value()` resolves
  a reference, so every existing reader accepts one unchanged; `get_raw()`
  returns it as written.
  A reference that cannot be read fails at build time, as a
  `ConfigurationError` naming it. After that a value is reused for its `ttl`,
  and a failed re-read keeps serving the last good value, logs, and retries
  in thirty seconds: an outage of the secret store must not become an outage
  of every service reading from it. Refresh is single-flight, and never makes
  a thread that holds a usable value wait.
  **The signer and the verifier resolve their key per request**, through that
  cache, which is what lets a rotated signing key take effect without
  rebuilding a backend or restarting a process. Vault errors never quote the
  response body: on success it *is* the secret.
  `remote doctor` gains five checks: `secret.literal` for key material
  written into settings, `secret.unreadable`, `secret.remote-unchecked` for
  Vault and AWS references it did not read offline, `secret.vault-no-address`
  and `-no-token`, and `secret.aws-missing`. It reads raw settings, so
  auditing never calls a secret store, and `--no-read-secrets` is for CI,
  where production's variables legitimately do not exist.

- **`remote doctor`** (`remote_framework.doctor`, `remote_framework.cli`), a
  command that audits the configuration and reports what is unsafe, missing,
  or quietly doing nothing. It exists because the dangerous settings do not
  fail loudly: without `REMOTE_MODEL_SIGNING_KEY` nothing is signed, without
  `REMOTE_MODEL_TOKEN_AUDIENCE` the confused-deputy check never runs, and
  `REMOTE_MODEL_SIGNING_KEYS` with no middleware installed verifies nothing at
  all -- each one a security control present in `settings.py` and absent from
  the running process, which is the worst combination there is. Forty-nine
  checks across profile, destination, identity, TLS, SPIFFE, tokens, signing,
  resilience, transport and observability. It exits 1 on a critical finding so
  it can gate a deploy, and `--strict` promotes warnings for teams that have
  cleared them.
  Three rules shape it. **The report carries no secrets**: key material is
  described -- its length, whether it parses -- and never printed, and a
  password in the base URL is masked before the summary block. **No network by
  default**: `--online` opts into DNS, because a check that fails when CI
  cannot resolve a production hostname is a check the team turns off. **A
  finding names its consequence**, not just the fact: "any host on the path
  can read and rewrite every request" is what makes somebody act.
  Two checks earn their keep immediately. `token.expired` reads the *claims*
  of the token actually on disk -- never the token -- which is the commonest
  cause of "it authenticated yesterday", visible without sending a request.
  `resilience.worst-case` computes the number nobody works out until an
  incident forces them: four attempts of thirty seconds plus backoff is two
  minutes of a blocked worker, and nothing caps it without a deadline.
  Findings carry stable, greppable codes, and a check that raises becomes a
  finding rather than taking the run down with it. `--json` for machines.
  Available as `remote doctor`, and as `python -m remote_framework doctor`
  where the console script is not on the path.
  Auditing a settings module Django has already loaded something else from is
  refused outright: `--settings` would be accepted and silently ignored, and a
  report describing a configuration nobody asked about is worse than no report.

- **Observability** (`remote_framework.observability`). Three separate things,
  enabled independently. *Trace propagation* is on by default and needs no
  collector: every outbound request carries a W3C `traceparent`, so the twelve
  calls one user action produced group into one tree -- including in the
  callee's logs, which is where it pays for itself even if nothing is collected
  locally. *Spans* measure each logical request, retries included, turning "the
  page takes 4s" into "3.6s of it is billing, which retried twice". *Metrics*
  aggregate: latency per service, retries, and circuit transitions.
  `CircuitBreaker.snapshot()` had always exposed the last one with nothing
  publishing it, so a circuit could sit open for half an hour unnoticed.
  `Instrumentation` is the sink; the default drops spans and metrics, which is
  what keeps the library free of a telemetry dependency.
- **`remote_framework.otel.OpenTelemetryInstrumentation`** (extra: `otel`), an
  adapter that forwards all of it to a real collector, plus an observable gauge
  reporting whether each circuit is open *right now* -- the question a counter
  of transitions cannot answer. Point `REMOTE_MODEL_INSTRUMENTATION` at it.
  Propagation is delegated to the sink in both directions, because whoever
  mints span ids must be whoever writes them on the wire; two components doing
  it independently is how a trace tree ends up with two roots.
- **`RemoteContextMiddleware` adopts an inbound `traceparent`**, so a service
  continues the caller's trace instead of starting a second one next to it.
- **Per-request context** (`remote_framework.context`). The backend is cached
  on the manager, which Django builds once per model per process -- right when
  configuration is global, wrong the moment it varies per request, because
  then every tenant shares one base URL and one token.
  `with request_context(tenant='acme', user_id='7'):` carries identity and a
  correlation id to the callee as headers, and `backend={...}` overrides give
  that context its own backend instance, keyed by a digest of the overrides so
  no credential ends up in a cache key. With no overrides the key is constant
  and you get the single cached backend you always had. The cache is bounded
  by `REMOTE_MODEL_BACKEND_CACHE_SIZE` and evicts least-recently-used, since
  each entry owns a connection pool.
- **`RemoteContextMiddleware`**, which populates that context from
  `request.user` and `request.tenant`, and generates a correlation id when the
  caller sent none -- echoing it back on the response. It deliberately does
  **not** believe an inbound identity header: a deadline header is safe to
  adopt because the worst a caller can do is shorten its own budget, while
  `X-User-Id: 1` is an impersonation primitive for any service that takes it at
  face value. `REMOTE_MODEL_TRUST_IDENTITY_HEADERS` opts in, and is correct
  exactly behind a gateway that strips and re-sets those headers.
- **`RemoteManager.set_backend()`**, the supported way to inject a double.
  `mock_remote_model` used to reach in and assign `_cached_backend` directly.
- **Propagated deadlines** (`remote_framework.deadlines`). A timeout is per
  call; a deadline is per operation, and only the second one bounds a chain.
  `with deadline(2.0):` gives every query inside the block one shared budget:
  it clamps each socket timeout to whatever is left, ends the retry loop when
  the backoff no longer fits, and refuses to send once spent, raising
  `DeadlineExceeded` -- which, like `CircuitOpen`, promises nothing reached the
  network. A budget that expires mid-flight still surfaces as `RemoteTimeout`,
  because there the server may have done the work. Nesting can only shrink a
  budget, never extend it, which makes `with deadline(...)` safe inside a
  function that does not know its caller.
- **`RemoteDeadlineMiddleware`**, the other half of that: it reads the
  remaining budget off the inbound request and installs it, so a service's own
  outbound calls inherit the remainder instead of starting a fresh 30 seconds.
  The budget travels as remaining milliseconds in `X-Request-Deadline-Ms`,
  never as a timestamp -- the same reason only the delta-seconds form of
  `Retry-After` is read. The adopted budget is the tighter of the caller's and
  `REMOTE_MODEL_DEADLINE`, so an untrusted client cannot pin a worker by
  claiming fifteen minutes.
- **A typed exception hierarchy**, split by what the caller can conclude.
  `RemoteAPIError` means the service answered, so the request definitely
  arrived: `RemoteValidationError` (400/422, with `.error_dict` and
  `.messages`), `RemoteAuthenticationError` (401), `RemotePermissionDenied`
  (403), `RemoteNotFound` (404), `RemoteConflict` (409), `RemoteRateLimited`
  (429, with `.retry_after` read from the header), `RemoteServerError` (5xx)
  and `RemoteUnavailable` (502/503/504). `RemoteConnectionError` means the
  request may never have arrived, with `RemoteTimeout` as the case where the
  server may have done the work and only lost the race to answer. Everything
  subclasses one of the two original types, so existing handlers keep working.
- **A per-service circuit breaker** (`remote_framework.resilience`), on by
  default. After `REMOTE_MODEL_CIRCUIT_FAILURE_THRESHOLD` consecutive failures
  the circuit opens and calls fail immediately with `CircuitOpen` instead of
  each caller paying the full timeout against a service that is down. After
  `REMOTE_MODEL_CIRCUIT_RESET_TIMEOUT` exactly one trial request is admitted --
  releasing the whole backlog is how a service that just recovered goes down
  again. Keyed by `scheme://host:port` and shared process-wide, so every model
  pointing at one host trips together. Only transport failures and 5xx count:
  a 400 or a 404 is the service working and refusing, and counting those would
  let one client sending bad input take a healthy service offline.
- **Error bodies are redacted by key**, not just truncated. Values under
  `password`, `token`, `secret`, `signature` and similar are masked, while
  per-field validation messages survive intact.
- `REMOTE_MODEL_CIRCUIT_BREAKER`, `REMOTE_MODEL_CIRCUIT_FAILURE_THRESHOLD` and
  `REMOTE_MODEL_CIRCUIT_RESET_TIMEOUT` settings; `circuit_breaker=` on
  `HttpBackend` for per-backend control.
- `REMOTE_MODEL_SECURITY_PROFILE`, `REMOTE_MODEL_MAX_REDIRECTS`,
  `REMOTE_MODEL_RETRY_BACKOFF` and `REMOTE_MODEL_RETRY_BACKOFF_MAX` settings.
- `HttpBackend.is_retryable(method, headers)`, `IDEMPOTENT_METHODS`.
- `remote_framework.security`: `SecurityProfile`, `PROFILES`, `get_profile()`,
  `parse_ip_literal()`, `resolve_hostname()`, `classify_address()`,
  `clear_dns_cache()`, and `URLValidator.validate_redirect()`.
- `RemoteManager.reset_backend()` to drop the cached backend when configuration
  changes at runtime.
- Per-model `remote_backend` to select a transport for a single model.
- End-to-end tests that start from `Model.objects` against a mocked HTTP layer,
  with nothing injected. The previous integration test files were empty, which
  is why none of the above was caught.
- Tests for the server mixin, for packaging, and for the whitelist.
- CI: Python 3.9–3.13 × Django 4.2–5.2, `ruff`, coverage, and a job that
  installs the built wheel into a clean environment.
- `CHANGELOG.md` and `CONTRIBUTING.md`.

### Tests

- **CI tests each web framework in a job of its own** (ADR-035). Django,
  FastAPI and Flask each have a job, so a failure names the framework it is
  in, and the FastAPI and Flask jobs test the floor their extra declares as
  well as the newest release: FastAPI 0.100, 0.115 and the latest; Flask 2.2,
  2.3, 3.0 and 3.1. The tests are split by the pytest markers `fastapi` and
  `flask` (registered, with `--strict-markers`); the Django job runs the rest.
  FastAPI 0.100's own test client fails with httpx 0.28 and later, which it
  predates, so that job pins `httpx<0.28`; the adapter does not use httpx.
  `tests/test_ci.py` keeps the split honest: a test file that imports a
  framework carries its marker, the jobs cover the suite once, and each
  floor stays tested. The coverage artefact no longer includes the two
  adapters, which run in their own jobs.
- **The suite no longer depends on the machine's proxy.** With `HTTPS_PROXY`
  set, `requests` sent the requests to the local TLS test servers through the
  proxy and fourteen mTLS tests failed. An autouse fixture clears the proxy
  and CA variables `requests` reads from the environment before every test.
- **The framework-free core is checked, not assumed.**
  `tests/test_core_boundary.py` classifies every module of the package as
  core, not-yet-core or Django, and imports each one in an interpreter where
  Django, DRF and `dj-url-filter` cannot be imported. A core module that
  starts needing a framework fails the suite; a not-yet-core module that
  stops needing one has to move to core. Today: 24 core, 16 not yet, 5 Django.

### Removed

- **`mock_remote_model()`, the DRF mixin (`remote_framework.mixins`) and the
  `remote_framework.models` alias** (ADR-047). All three predated the
  contract, and nothing had been published under either name, so removing
  them before the first release breaks no installed code. Use
  `testing.fake(Service)`, or `Model.objects.set_backend(MockBackend())`;
  `serve()`; and `from remote_framework.django import RemoteModel`. The
  `server` extra no longer installs `dj-url-filter` and `six`.
- **Python 3.9** (ADR-047): it reached its end of life in October 2025.
- `ProtobufBackend` and the `'protobuf'` backend name: a stub that could not
  work under a REST-shaped `RemoteModel`. gRPC is `GrpcBackend` (ADR-025).
- **`auth_method='session'`.** It never worked: it built a Django
  `SessionStore` and asked it for HTTP headers, raising `AttributeError`
  before the first request. Asking for it now raises `RetiredAuthMethod` (an
  `AuthError` and a `ConfigurationError`), whose message names the
  replacements: `service_token`, request signing or a client certificate.
  `remote doctor` reports it as critical under the same code as before,
  `auth.session-unusable`, and no longer also as an unknown method. Removing
  it also takes `django.contrib.sessions` out of `backends.auth`.

- **The phantom GraphQL backend.** It was registered in the factory as an
  available backend, but the module never existed, so `get_backend('graphql')`
  raised on import.

### Known limitations

What 0.5.0 does not do yet; the guide's production page has the rest.

- `.update()` and `.delete()` on a queryset issue one request per object.
- A server authenticates a calling service by its HMAC signature
  (`signed()`); checking an end user's token is the application's job.
