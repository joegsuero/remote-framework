# Working on remote-framework

Serve and call Python microservices from one declared contract. Distributed
as `remote-framework` (renamed from `django-remote-framework` on 2026-12-15),
imported as `remote_framework`; the repository is `joegsuero/remote-framework`.
Python 3.9–3.13, Django 4.2–6.1. Version `0.5.0`, beta, the first release meant
for PyPI — the number was deliberately moved *down* from `1.0.0`, and
`CHANGELOG.md` says why. How it gets published: `docs/guide/releasing.md`.

## Read these first

| File | What it is |
|:--|:--|
| `.context/state/STATE.md` | Where the project stands: last task, next steps, open defects, technical debt |
| `TODO.md` | The roadmap, in order. Phases 0 to 3 are done, and gRPC from phase 4 |
| `docs/PLAN_FRAMEWORK_MICROSERVICIOS.md` | **The plan being executed.** Ordered, commit-sized tasks from here to a framework-free core serving Django, FastAPI and Flask over HTTP and gRPC. Every decision in its §6 is approved; each ADR a task announces, and any decision the plan did not foresee, still needs the maintainer's approval before code is written |
| `docs/ANALISIS_PRODUCTO.md` | The product analysis this work follows. §7 specifies Phase 3, §8 is the roadmap, §11 is what the project deliberately declines |
| `.context/INDEX.md` | Map of the wiki: one `logic/*.md` per flow, explaining **why** each decision is what it is |
| `docs/GLOSARIO.md` | Every term in the code explained (HMAC, SPIFFE, nonce, deadline, cardinality…) |
| `docs/CAMBIOS.md` | What changed commit by commit, and what it means |

**The user documentation** is `docs/guide/*.md`, in English (it is the
published package's); `python docs/build.py` writes `docs/site/` from it, and
`tests/test_docs.py` fails when the site is stale, an example stops running or
a link leads nowhere. Change behaviour, change the guide in the same commit.

**Phase 3, the contract, is done**: a `@service` decorator with
`Resource`/`Field` as the single source from which the server, the client,
test fakes and the schema are generated. It is the piece that unblocks gRPC
and protobuf, both of which are blocked by design rather than by effort. The
contract is declared and validated in memory (`remote_framework/contract.py`,
decisions in `.context/decisions/ADR-004-contrato.md`) and exported as OpenAPI
3.1 by `remote export --openapi` (`remote_framework/openapi.py`, whose REST
binding is `.context/decisions/ADR-005-openapi.md`), which `from_openapi` reads
back into the same contract (`.context/decisions/ADR-006-importar-openapi.md`),
`remote contract diff` fails CI on a breaking change within a version
(`remote_framework/contract_diff.py`, `.context/decisions/ADR-007-cambios-incompatibles.md`),
and `serve()` generates the DRF server, with output validation
(`remote_framework/server.py`, `.context/decisions/ADR-008-servidor.md`).
Since the framework plan's stages 0-2 (ADR-009 to ADR-015): the contract says
what a write requires and how big a page is; the server is a framework-free
`ResourceHandler` over a `Store` (`handler.py`), served by DRF, ASGI
(`asgi.py`) or WSGI (`wsgi.py`); `testing.fake()` serves it from memory; and
`client.client()` is the typed client, without Django.
`tests/conformance/` is the exam every server, store and fake passes; its
battery is the public `remote_framework.conformance` kit (ADR-036), which the
rows there inherit, so a new test goes in the kit, not in the row file.

The wiki and `docs/` are in Spanish; the code, its comments and the commit
messages are in English.

## Commands

```bash
python -m venv .venv && . .venv/Scripts/activate   # or bin/activate
pip install -e ".[dev]"

pytest -q                  # about 2800 tests, about 25 seconds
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
- **Every function is annotated, and `mypy` must pass** (ADR-034, the
  maintainer's decision of 2026-12-16). Every module starts with
  `from __future__ import annotations`, because Python 3.9 is supported;
  `config.py`, `fastapi.py` and `conformance/_catalog.py` are the exceptions,
  since their annotations are read at runtime, and are written in a form 3.9 evaluates (`t.Optional`).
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
4. Update, in the same commit: `CHANGELOG.md` (the facts), `TODO.md`,
   `.context/state/STATE.md` (bump `ultima_sincronizacion` -- a test fails if
   the library changed and it did not), the relevant
   `.context/logic/<flow>.md`, and `docs/CAMBIOS.md` (what it means).
   `tests/test_wiki.py` enforces what can be enforced: every module named by a
   flow document, every flow document in the index and carrying frontmatter,
   every new module with a docstring, and the state file no older than the
   code. Documentation that cannot be checked eventually lies, which is why
   there is no hand-maintained file map.

**Never run `git checkout -- <file>` to undo work in progress.** It silently
destroyed uncommitted work once in this repository. Copy the file aside
instead, and restore from the copy.

## Known defects and traps

- `auth_method='session'` was removed (task 0.2). Asking for it raises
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
  carry them across a task queue (ADR-021).
- gRPC is the generated client's and `RemoteModel(contract=...)`'s
  (`GrpcBackend`, `grpc_server`, ADR-025, ADR-031): a hand-written
  `RemoteModel` is HTTP only, and refuses a gRPC section with the reason. Over gRPC, a SPIFFE requirement on
  the peer and `TLS_VERIFY=False` are refused, and certificate rotation is
  not watched. The protobuf lock is committed next to each contract.

## Reporting back

The maintainer writes in Spanish; reply in Spanish. Say what was verified and
what was not. If tests fail, show the output. If something is still broken,
say so plainly rather than describing the part that worked.
