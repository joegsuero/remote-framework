# Installation

```bash
pip install remote-framework              # the core: contract, client, CLI
```

The core depends only on `requests`. Everything else is an extra, so a
FastAPI or Flask service does not install Django to call a Django one.

| Extra | Install it on | What it adds |
|:--|:--|:--|
| `django` | Django projects | `RemoteModel`, its manager, the Django middlewares |
| `server` | a Django service that serves a contract | `serve()` (DRF), the DRF mixin |
| `fastapi` | a FastAPI service | `contract_router`, `remote_client`, `signed()` for `Depends` |
| `sqlalchemy` | a service storing in SQLAlchemy | `SQLAlchemyStore` |
| `grpc` | either side of a gRPC call | `grpc_server`, the gRPC backend (no `protoc` needed) |
| `async` | an async caller outside FastAPI | `AsyncHttpBackend` |
| `jwt` | callers authenticating with JWT | the `jwt` auth method |
| `otel` | services sending telemetry | the OpenTelemetry sink |
| `aws` | services reading AWS Secrets Manager | `AWSSecret` |
| `redis` | services with more than one worker or replica | `RedisNonceStore`, `RedisIdempotencyStore` |

Combine them as usual:

```bash
pip install "remote-framework[fastapi,sqlalchemy,grpc]"
```

## Before 0.5.0 is on PyPI

Install a commit from GitHub, pinned so that a deploy never picks up a newer
one by surprise:

```bash
pip install "remote-framework[django] @ git+https://github.com/joegsuero/remote-framework@<commit>"
```

## Requirements

- Python 3.9 to 3.13.
- Django 4.2 to 6.1, when you use the `django` or `server` extras.
- The `grpc` extra needs `grpcio>=1.60` and `protobuf>=5.26`.

## Check the install

```bash
remote --help                       # the CLI: doctor, export, contract
python -c "import remote_framework; print(remote_framework.__version__)"
```
