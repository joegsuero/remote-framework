# Working on remote-framework

Serve and call Python microservices from one declared contract. Distributed
as `remote-framework` (renamed from `django-remote-framework` on 2026-12-15),
imported as `remote_framework`; the repository is `joegsuero/remote-framework`.
Python 3.10–3.14, Django 4.2–6.1. Version `0.5.0`, beta, the first release meant
for PyPI — the number was deliberately moved *down* from `1.0.0`, and
`CHANGELOG.md` says why. How it gets published: `docs/guide/releasing.md`.

## Where things are

| Path | What it is |
|:--|:--|
| `remote_framework/` | The package. Each module's docstring says what it is for and why |
| `docs/guide/*.md` | The user documentation, in English |
| `tests/conformance/` | The exam every server, store and fake passes |
| `CHANGELOG.md` | What each version changed |

**The user documentation** is `docs/guide/*.md`; `python docs/build.py`
writes `docs/site/` from it, and `tests/test_docs.py` fails when the site is
stale, an example stops running or a link leads nowhere. Change behaviour,
change the guide in the same commit.

The contract is the source: a `@service` class with `Resource`/`Field`
declarations, from which the servers (DRF, ASGI, WSGI, FastAPI, Flask, gRPC),
the typed client, the test fakes, OpenAPI and protobuf are generated. The
server is a framework-free `ResourceHandler` over a `Store` (`handler.py`);
`testing.fake()` serves it from memory; `client.client()` is the typed client.
`tests/conformance/` runs the public `remote_framework.conformance` kit
against every row, so a new test goes in the kit, not in the row file.

The code, its comments and the commit messages are in English.

## Commands

```bash
python -m venv .venv && . .venv/Scripts/activate   # or bin/activate
pip install -e ".[dev]"

pytest -q                  # the whole suite
REMOTE_TEST_POSTGRES_URL=postgresql://... pytest -q   # again on PostgreSQL, as CI does
ruff check .               # must be clean
mypy                       # must be clean; configured in pyproject.toml
remote doctor --settings myproject.settings   # audits a configuration
python -m build --wheel
```

## How this codebase is written

- **Comments say why, not what.** Every non-obvious decision has its reason
  beside it, and the reason is usually a failure that would otherwise be
  invisible. Match that density; do not narrate the code.
- **Error messages name the consequence and the fix**, not just the fact.
  "TLS verification is off" is a fact; "any host on the path can read and
  rewrite every request" is why somebody acts on it.
- **A security control fails loudly or not at all.** Nothing degrades
  silently: `RemoteSignatureMiddleware` with no keys refuses to start rather
  than serve unverified traffic. Where the library cannot detect its own
  absence, `remote doctor` asks the question instead.
- **Secrets never reach a log, a `repr`, an exception or a report.** See
  `remote_framework/secret.py` and the `TestNothingLeaks` classes.
- **Every function is annotated, and `mypy` must pass.** Every module starts with
  `from __future__ import annotations`, so that no annotation costs anything
  at import or fails on a forward reference;
  `config.py`, `fastapi.py` and `conformance/_catalog.py` are the exceptions,
  since their annotations are read at runtime.
  A `# type: ignore` names its error code and says why. A public name added
  to `remote_framework/__init__.py` goes in its `TYPE_CHECKING` block too, or
  users' type checkers read it as `Any` (`tests/test_packaging.py` checks).
- Line length 100. Ruff rules `E,F,W,I,UP,B,C4`. `ruff format` has
  deliberately not been run: it would touch every file and deserves its own
  commit, separate from any behaviour change.
- One module, one test file of the same name. `tests/core/` is unit-level,
  `tests/integration/` uses real sockets, real TLS handshakes and real Django
  requests.
- Test names are sentences stating the property
  (`test_a_failed_signature_does_not_burn_the_nonce`). When a case is subtle,
  a comment says why it matters.

## The bar a change has to clear

1. `ruff check .` and `mypy` clean, and the whole suite green. Run it twice if anything
   is time- or order-dependent.
2. **Mutation-test any subtle guarantee**: break the code on purpose, confirm
   the specific test fails, restore the file byte for byte. A green test that
   would stay green with the feature removed proves nothing. Several real
   defects here were found this way. Run the mutated tests with
   `PYTHONDONTWRITEBYTECODE=1`, or delete `__pycache__` after restoring: a
   `.pyc` records the source's mtime in whole seconds, so a mutation of the
   same size restored within the same second keeps running from the cache.
3. Anything touching packaging, imports or optional dependencies: build the
   wheel, install it into a genuinely clean virtualenv, and run the snippets
   from the `package` job in `.github/workflows/ci.yml`. That job has caught a
   circular import and a missing subpackage that the local suite could not
   see.
4. Update `CHANGELOG.md` and the guide in the same commit.

**Never run `git checkout -- <file>` to undo work in progress.** It silently
destroyed uncommitted work once in this repository. Copy the file aside
instead, and restore from the copy.

## Known defects and traps

- `auth_method='session'` was removed. Asking for it raises
  `RetiredAuthMethod`, and `remote doctor` keeps reporting it under the old
  code, `auth.session-unusable`. Do not bring it back: a browser session is
  not a service identity.
- The default nonce store is per-process, so behind several workers a replay
  landing on another worker is not seen as one. `DjangoCacheNonceStore` with a
  shared cache fixes it, but has to be configured.
- Auth-method credentials (`token`, `basic`, `jwt`, `oauth2`) are
  `Credential` attributes: they keep the secret reference and resolve it on
  each read, as signing does, so a rotation needs no restart. They are still
  read once while the backend is built (`check_credentials`), so a missing
  secret fails at startup.
- Traffic that leaves through a proxy is not address-pinned: the proxy
  resolves the name itself. Under `internal` the environment's proxy is
  ignored and an explicit one refused, unless
  `REMOTE_MODEL_TRUST_ENV_PROXIES = True`.
- The deadline, the request context, the trace and the address pin all live in
  `contextvar`s, which a `ThreadPoolExecutor`, Celery or RQ do not inherit.
  `concurrency.fan_out()` copies them into threads; `capture()`/`restore()`
  carry them across a task queue.
- gRPC is the generated client's and `RemoteModel(contract=...)`'s
  (`GrpcBackend`, `grpc_server`): a hand-written
  `RemoteModel` is HTTP only, and refuses a gRPC section with the reason. Over gRPC,
  `TLS_VERIFY=False` is refused. `grpcio` matches a certificate to a DNS name and
  nothing else, so with a SPIFFE requirement on the peer the TLS is Python's, in
  `backends/grpc_relay.py`; without one it is `grpcio`'s. The protobuf lock is
  committed next to each contract.

## Reporting back

Say what was verified and what was not. If tests fail, show the output. If
something is still broken, say so plainly rather than describing the part that
worked.
