# For AI agents

This page is for an agent writing or changing code that uses
`remote_framework`. It is also plain Markdown: fetch `llms.txt` for the
index of every page, or `llms-full.txt` for all of them in one file.

## Ground rules

1. **The contract is the source of truth.** Declare or change the
   `@service` class first; the server, client, fake, Django model, OpenAPI
   and protobuf all follow from it. Never hand-write a client, a DRF
   serializer or a `RemoteModel` field list for a service that has a contract.
2. **Do not invent API.** Every name used on these pages exists and is
   tested. If you need something not listed in the [Reference](reference.md),
   read the module's source before using it.
3. **Let it refuse.** `ContractError`, `ConfigurationError`, `InvalidFilter`
   and `RemoteValidationError` name the problem and the fix. Read the
   message and change the code or the contract; do not catch these to make a
   test pass.
4. **Test with `fake()`, never with HTTP mocks** (`responses`, `httpretty`,
   `unittest.mock` on the backend). A fake runs the real server code.
5. **Never weaken security to make something work.** Do not set
   `REMOTE_MODEL_SECURITY_PROFILE = "dev"`, `REMOTE_MODEL_TLS_VERIFY =
   False`, `anonymous=True` or `REMOTE_MODEL_TRUST_IDENTITY_HEADERS = True`
   outside a local example, and say so when you use them there.
6. **Secrets are references.** `EnvSecret("NAME")`, never a literal key in
   code or settings. One signing key per pair of services.
7. **Restrict with `callers=`, not in code.** Who may call a resource or an
   action is part of its contract, checked by every door; do not compare
   the caller's identity by hand in an action or a hook.
8. **Writes need idempotency keys** when they may be retried:
   `idempotency_key=f"<what makes it one write>-{id}"`, derived, not random
   per attempt.

## Which pattern for which task

| Task | Do this | Page |
|:--|:--|:--|
| Describe a service | `@service(name=, version=)` class with `Resource` subclasses | [Contracts](contracts.md) |
| A contract for a service that has its tables already | `remote contract draft shop.models -o contracts/shop.py`, then edit it: delete what no caller needs, add `callers=`, open filters and writes one by one. Never run it over a contract that exists | [Contracts](contracts.md#from-the-models-you-have) |
| A field with rules | `Field(ge=, le=, max_length=, pattern=, filterable=[...])` | [Contracts](contracts.md#fields) |
| A nested structure | `class Line(Message)`, used as `list[Line]` or `Optional[Line]` | [Contracts](contracts.md#messages) |
| A business verb | `@action()` method with `...` body; implementation in the door | [Contracts](contracts.md#actions), [Serving](serving.md#actions) |
| A business rule that refuses | `class OutOfStock(DomainError, status=409)`, listed in `@action(errors=[...])` or the resource's `errors={"create": [...]}`; raise it in the implementation, `except OutOfStock` in the caller. Never a sentence to parse | [Contracts](contracts.md#business-errors) |
| Serve from FastAPI | `contract_router(Service, stores, dependencies=[Depends(signed())], actions=...)` | [Serving](serving.md#fastapi) |
| Serve from Flask | `RemoteFramework(app)`, then `app.register_blueprint(contract_blueprint(Service, stores, authenticate=signed(), ...))` | [Serving](serving.md#flask) |
| Serve from any WSGI server | `wsgi_app(Service, stores, authenticate=signed(), ...)` | [Serving](serving.md#any-wsgi-server) |
| Serve from Django | `include(serve(Service, Resource=Model.objects))`, with the manager and not a queryset of it, and `RemoteSignatureMiddleware` | [Serving](serving.md#django) |
| Signature, context and deadline on your own routes | `RemoteSignatureMiddleware`, `RemoteContextMiddleware`, `RemoteDeadlineMiddleware` from `remote_framework.asgi`, `.wsgi` or `.middleware` (Django) | [Serving](serving.md#your-own-routes-the-middlewares) |
| Serve over gRPC | `remote contract lock`, commit, then `grpc_server(...)` | [Serving](serving.md#grpc) |
| Store in SQL | `SQLAlchemyStore(Service.Resource, table, engine)` | [Serving](serving.md#stores) |
| Store in SQL, awaited | `AsyncSQLAlchemyStore(Service.Resource, table, async_engine)` | [Serving](serving.md#async) |
| Side effect on create | a generator hook: work, `yield values`, compensate in `except` | [Serving](serving.md#hooks) |
| Something other services have to know | `class OrderPlaced(DomainEvent)` inside the `@service` class. A field added later needs a default or `Optional`: events written before it are still in a queue | [Contracts](contracts.md#events) |
| An event sent when a record is written (outbox) | `outbox.add(lambda order: Orders.OrderPlaced(order=order["id"]))` in the hook or action and `remote relay module:outbox` as a process. Never publish to the queue from the hook: the write may still fail | [Serving](serving.md#events-to-your-queue) |
| An event received | `Event.from_json(raw).read(Orders)`: an instance of its class, or `None` when the contract has no such event | [Serving](serving.md#events-to-your-queue) |
| An event that must not be applied twice | `inbox.once("bill-order", event, handle)`, with everything `handle(event, connection)` writes going through `connection`, and the message acknowledged after it returns. Calls to other services from there carry `idempotency_key=f"bill-{event.id}"` | [Serving](serving.md#receive-each-event-once) |
| Anything else written with the record (a ledger line) | `with_the_write(step)` in the hook or action | [Serving](serving.md#writes-that-go-with-the-record) |
| Call a service | `client(Service)` with a `REMOTE_SERVICES[name]` section | [Calling](calling.md) |
| Calls a type checker can check | `remote export --client module:Service -o service_client.py`, commit it, `client(ServiceClient)`. Export it again after changing the contract; never edit it | [Calling](calling.md#with-types-for-the-editor-and-mypy) |
| Call from async code | `client(Service, asynchronous=True)`, `await ...aget()`, `async for` | [Calling](calling.md#async) |
| A record that saves itself | `class X(RemoteModel, contract=Service.Resource)`, `from remote_framework import RemoteModel` | [Calling](calling.md#a-record-that-saves-itself-without-django) |
| A Django model of a remote resource | the same, `from remote_framework.django import RemoteModel` | [Calling](calling.md#a-django-model-from-the-contract) |
| Bound the time of a request | `with deadline(seconds):` | [Calling](calling.md#deadlines) |
| Calls in threads or Celery | `fan_out(...)`, `capture()` / `restore()` | [Calling](calling.md#several-calls-at-once-and-task-queues) |
| Deferred work that outlives the request | `capture(deadline=False)` or `capture(deadline=seconds)` | [Calling](calling.md#several-calls-at-once-and-task-queues) |
| Each user sees only their own records | `scopes={"Order": {"customer": lambda: current_context().user_id}}` in the door, never an `if` after a `get` in each caller | [Serving](serving.md#each-user-their-own-records) |
| A Django field from another table (`item__sku`), or under another name | `serve(..., sources={"Stock": {"item_sku": "item__sku"}})` and `Field(read_only=True)`, never a query per record or a store of your own | [Serving](serving.md#a-field-from-another-table-or-under-another-name) |
| Read a record, decide, write it back | `update(pk, ..., if_unchanged={"field": value_read})` or `record.save(if_unchanged=["field"])`; better, an action that decides in the service | [Calling](calling.md#two-that-write-at-once) |
| Test code that calls a service | `with fake(Service, seed=..., actions=...) as served:` | [Testing](testing.md) |
| Test what happens when that service is down | `with served.failing(503):`, `with served.failing(RemoteTimeout, on="Stock.reserve", work_done=True):` | [Testing](testing.md#a-service-that-is-down) |
| Change a contract safely | `remote contract diff old.json module:Class` in CI | [Evolving contracts](evolving-contracts.md) |
| Remove a deprecated field or version | `remote contract usage module:Class` must exit 0 first. `UNKNOWN` is not `NOBODY`: ask the caller it names | [Production](production.md#who-still-uses-what-is-deprecated) |
| Know who calls a service before changing it | `remote contract map contracts`: one page with every service, what it offers and who may call it | [Contracts](contracts.md#every-service-on-one-page) |
| Look at a running service | `remote call module:Service Resource get KEY --config remote.toml`; a write happens for real | [Calling](calling.md#from-a-terminal) |
| Prepare a deploy | the checklist, then `remote doctor --strict` | [Production](production.md) |

## When you see this error, do this

| Message (start) | Cause | Fix |
|:--|:--|:--|
| `... is not a valid contract:` | The contract contradicts itself | Fix each listed field as the line says |
| `<field> has a plain value (...)` | `name: T = value` in a `Resource` | `name: T = Field(default=value)` |
| `'<lookup>' does not apply to <type>` | A lookup the type cannot honour | Use one of the lookups the message lists |
| `<param>: not a filter of <Resource>, which allows ...` | `InvalidFilter`: the query uses an undeclared filter | Use a listed filter, or add the lookup to the field's `filterable=[...]` in the contract |
| `<Resource> does not allow '<operation>'` | The operation is not in `operations=[...]` | Add it to the contract, or do not call it |
| `<Resource>.<action>() takes ...; missing: ...` | Wrong action parameters | Pass exactly the declared parameters |
| `RemoteValidationError` with `status_code=None` | The client refused a value before sending | Fix the value; `error.error_dict` says which field and why |
| `<service> cannot be served: no authenticate= and no anonymous=True` | A door built without `authenticate=` | `authenticate=signed()`; `anonymous=True` only behind something that authenticates |
| `<Resource>: no implementation for the action '<name>'` | An action declared and not implemented | `actions={"Resource": {"name": fn}}` on the door and the fake |
| `generate={'<field>' ...` | A read-only, never-null field nobody fills | `generate={"Resource": {"field": fn}}`, or a create hook |
| `... was about to leave for the real '<service>', while a fake of it is open` | `RealServiceCalled`: a test opened `fake(Service)`, and the code under test has a client nobody replaced | Put the fake in its place, as [Testing](testing.md#testing-your-own-service) shows for each framework; do not catch it |
| `The seed is not what the service would store:` | A seed record misses or breaks a field | Add the field; a seed is a stored record, nothing fills it in |
| `The 'internal' profile requires an identity ...` | No signing key, token or client certificate | Give the section a `signing_key` and `signing_key_id` |
| `<service> <version> has no protobuf lock` | gRPC without the committed lock | `remote contract lock module:Class` and commit the file |
| `<Resource>.<op> is only for the callers its contract names, and this request was not authenticated as any` | A 401: `callers=` names who may call, and the request carried no identity | Sign the request (a `signing_key` and `signing_key_id`); in a test, `fake(..., caller="<id>")` |
| `'<id>' is not among the callers the contract of <Resource>.<op> allows` | A 403: authenticated, not named | Add the caller to `callers=` if it should be allowed, which is a contract change; never use another service's key |
| `The service refused the request with an error its own contract does not declare` | A 500: an action or hook raised a `DomainError` its operation does not list | Add it to that operation's `errors=`, as the service's log says; do not turn it into another exception |
| `callers names who may call some operations, not <op>` | A `callers={...}` mapping leaves an operation out | Name it, with the callers that may call it |
| `... cannot be the remote model of ...` | A `RemoteModel(contract=...)` body contradicts the contract | Remove the field or attribute named; keep `Meta` and methods |
| `... so it is a Django model, and remote_framework.RemoteModel is now ...` | A Django model (a `Meta` or Django fields) imports the model that needs no framework | `from remote_framework.django import RemoteModel` |

## Checking your work

- Run the tests that use `fake()` for every service the code calls.
- If you changed a contract: `remote contract diff <committed json>
  <module:Class>` must not report a breaking change within the version,
  and `remote contract lock --check` must pass when gRPC is served.
- If you changed configuration: `remote doctor --strict` (Django),
  `remote doctor --config remote.toml --env --strict` (a file), or
  `remote doctor --app module:create_app --strict` (configured in code); see
  [Production](production.md#ci-gates).
- Report what you ran and what it said, including what you could not run.
