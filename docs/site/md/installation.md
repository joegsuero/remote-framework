# Installation

```bash
pip install remote-framework              # the core: contract, client, WSGI and ASGI doors, CLI
```

Version 0.5.0 is not on PyPI yet, so that line finds nothing: until it is,
[install it from GitHub](#before-050-is-on-pypi).

The core depends only on `requests`, and on no web framework: a Flask app or
any WSGI server, Starlette or any ASGI server, a worker or a script serves and
calls contracts with it alone. A framework with idioms worth an adapter has an
extra of its own, so no service installs another framework to call one built
with it.

| Extra | Install it on | What it adds |
|:--|:--|:--|
| *(none)* | any Python service | the contract, the client, a `RemoteModel` that saves itself, `wsgi_app`, `asgi_app`, `fake()`, `remote doctor` |
| `fastapi` | a FastAPI service | `contract_router`, `remote_client`, `signed()` for `Depends` |
| `flask` | a Flask service | `RemoteFramework`, `contract_blueprint`, `remote_client`, `signed()` for `before_request` |
| `pydantic` | a service validating with Pydantic | `model_of()`: Pydantic models generated from the contract |
| `django` | a Django project | the Django `RemoteModel` (`remote_framework.django`), its manager, the Django middlewares |
| `server` | a Django service that serves a contract | `serve()` (DRF) |
| `grpc` | either side of a gRPC call | `grpc_server`, the gRPC backend (no `protoc` needed) |
| `sqlalchemy` | a service storing in SQLAlchemy | `SQLAlchemyStore`; `AsyncSQLAlchemyStore` with `sqlalchemy[asyncio]` and an async driver |
| `redis` | services with more than one worker or replica | `RedisNonceStore`, `RedisIdempotencyStore` |
| `async` | an async caller outside FastAPI | `AsyncHttpBackend` |
| `jwt` | JWT on either side | the `jwt` auth method when calling; `bearer()` to verify users' tokens when serving |
| `otel` | services sending telemetry | the OpenTelemetry sink |
| `aws` | services reading AWS Secrets Manager | `AWSSecret` |
| `toml` | services on Python 3.10 reading a `remote.toml` | `tomli`, for `FileSource`; 3.11 and later read TOML themselves |

Combine them as usual:

```bash
pip install "remote-framework[fastapi,sqlalchemy,grpc]"
```

## Before 0.5.0 is on PyPI

Install it from GitHub, with the extras you need in brackets, or none:

```bash
pip install "remote-framework @ git+https://github.com/joegsuero/remote-framework"
pip install "remote-framework[fastapi,sqlalchemy] @ git+https://github.com/joegsuero/remote-framework"
```

For anything you deploy, pin a commit, so that a build never picks up a newer one
by surprise:

```bash
git ls-remote https://github.com/joegsuero/remote-framework HEAD      # the latest commit
pip install "remote-framework[django] @ git+https://github.com/joegsuero/remote-framework@<commit>"
```

## Requirements

- Python 3.10 to 3.14.
- Django 4.2 to 6.1, when you use the `django` or `server` extras.
- The `grpc` extra needs `grpcio>=1.60` and `protobuf>=5.26`.

## Type checking

The package ships type hints and a `py.typed` marker, so mypy and pyright
check your calls against it: a wrong argument to `configure()`, `client()` or
a `RemoteModel` manager is reported in your code. For the fields, actions
and filters of a service, write its
[typed client](calling.md#with-types-for-the-editor-and-mypy). Django, DRF and gRPC have
no types of their own, so what comes from them reads as `Any`.

## Check the install

```bash
remote --help                       # the CLI: doctor, export, contract, reconcile
python -c "import remote_framework; print(remote_framework.__version__)"
```
