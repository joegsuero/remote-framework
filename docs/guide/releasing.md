# Releasing 0.5.0

How the first release reaches PyPI, what has been verified, and what is
still the maintainer's to decide. This page is for whoever ships the library.

## Where it stands

| | State |
|:--|:--|
| Name | `remote-framework` on PyPI; `import remote_framework` |
| Version | `0.5.0`, beta (`Development Status :: 4 - Beta`). `0.4.0` was never published; its changes ship in `0.5.0` |
| Test suite | About 4,070 tests, meant to be green on every supported pair: Python 3.10 to 3.14 by Django 4.2 to 6.1 (21 Django jobs, plus the FastAPI and Flask floors, lint and the clean-wheel job). CI and the release workflow run only once the account's Actions billing allows jobs to start |
| Lint | `ruff check .` clean, in CI |
| Package | The wheel installs into a clean virtualenv and passes the `package` CI job: extras, imports without Django, a contract served and called, a Django model declared from a contract |
| Real use | A four-service shop (Django, FastAPI, Flask; HTTP and gRPC) built on it: [microservices-demo](https://github.com/joegsuero/microservices-demo). Its findings are fixed |
| Docs | This site, built from `docs/guide/`; its runnable examples run in CI |
| Release automation | `.github/workflows/release.yml`, triggered by a `v*` tag |
| Docs hosting | `.github/workflows/docs.yml` pushes `docs/site/` to the `gh-pages` branch |

## Decisions before the tag

These are the maintainer's; the release works with either answer.

The distribution name is settled: `remote-framework` (decided on
2026-12-15; the repository was renamed from `django-remote-framework`, which
no longer described a library that serves FastAPI, Flask and gRPC too). The
import name is `remote_framework`, as it was.

Both were taken on 2026-12-18:

1. **Python 3.10 to 3.14.** 3.9 reached end of life in October 2025 and is
   not supported; 3.14 is.
2. **No `mock_remote_model`, no DRF mixin, no `remote_framework.models`
   alias.** All three predated the contract, and nothing was ever published
   under either name, so removing them before the first release breaks no
   installed code.

## One-time setup

The release workflow publishes with PyPI **trusted publishing**: GitHub
proves the workflow's identity to PyPI, so no API token is stored anywhere.

1. **Merge** the release branch into `master` once CI is green.
2. **PyPI**: sign in at pypi.org, open *Your account → Publishing*, and add a
   *pending publisher* (the project does not exist yet):
   owner `joegsuero`, repository `remote-framework`, workflow
   `release.yml`, environment `pypi`.
3. **TestPyPI**: the same at test.pypi.org, with environment `testpypi`.
4. **GitHub**: *Settings → Environments*: create `testpypi` and `pypi`. Give
   `pypi` a required reviewer, so publishing waits for a person after the
   TestPyPI install has passed.
5. **Docs**: *Settings → Pages*: source *Deploy from a branch*, branch
   `gh-pages`, folder `/`. The site appears at
   `https://joegsuero.github.io/remote-framework/` on the next push
   to `master` that touches `docs/`.
6. **Security reports**: *Settings → Code security → Private vulnerability
   reporting*: enable. `SECURITY.md` sends reporters there.

## Cutting the release

```bash
git checkout master && git pull
grep -n '^version' pyproject.toml        # version = "0.5.0"
grep -n '^## \[0.5.0\]' CHANGELOG.md     # the section exists; date it
git tag -a v0.5.0 -m "0.5.0"
git push origin v0.5.0
```

The tag starts `release.yml`, which:

1. **verifies**: the tag is `v` + the version in `pyproject.toml` and in
   `remote_framework.__version__`; `CHANGELOG.md` has the section; the whole
   suite passes; `ruff` is clean; the sdist and wheel build, pass `twine check
   --strict`, and the wheel installs into a clean virtualenv and imports;
2. **publishes to TestPyPI**, then installs `remote-framework==0.5.0`
   from there into a clean virtualenv and runs a contract end to end;
3. **waits for the `pypi` reviewer**, then **publishes to PyPI**;
4. **creates the GitHub release** with the files and the CHANGELOG section as
   notes.

The account's artifact storage is full, so jobs do not hand files to each
other. Each job rebuilds from the tag, and checks the build is the one the
first job verified: the wheel by its SHA-256 (it is reproducible), the sdist
by a digest of every member's name, mode and bytes (setuptools stamps build
times into it).

## After the release

```bash
python -m venv /tmp/check && /tmp/check/bin/pip install "remote-framework[fastapi]==0.5.0"
/tmp/check/bin/python -c "import remote_framework; print(remote_framework.__version__)"
```

- Point the demo's `pyproject.toml` at `remote-framework==0.5.0`
  instead of a commit.
- Open the next section in `CHANGELOG.md` (`## [0.5.1] — Unreleased`).
- If the release is broken: **yank** it on PyPI (it stays installable by
  exact pin, and leaves resolution), fix, and release `0.5.1`. A version
  number is never reused.

## What 0.5.0 promises, and what it does not

- **Promises**: the contract syntax, the doors, the client, `fake()`, the
  settings and the CLI documented here work as documented, on every
  supported Python and Django, and every change is in the CHANGELOG.
- **Does not promise**: API stability until 1.0. A `0.x` minor version may
  change the API, and says so in its CHANGELOG. The
  [known limits](production.md#known-limits) are known, not solved.

## Versions and deprecations

How this library changes once it is published, so that a service can pin it
with confidence:

- **Before 1.0** (now), a minor version (`0.6.0`) may change the API; a patch
  version (`0.5.1`) only fixes. Pin `remote-framework~=0.5.0` for fixes alone.
- **From 1.0**, [semantic versioning](https://semver.org): a breaking change
  waits for the next major version.
- **Nothing is removed without a warning first.** What is leaving raises a
  `DeprecationWarning` for at least one minor version, naming what replaces
  it, and the changelog lists it under **Deprecated** before it appears under
  **Removed**. The three pieces removed before 0.5.0 are the exception:
  nothing had been published yet.
- **Security fixes** go to the latest minor version (and, from 1.0, the one
  before it). See [SECURITY.md](https://github.com/joegsuero/remote-framework/blob/master/SECURITY.md).
- **Python and Django versions** follow their own support windows: one that
  reaches its end of life may be dropped in the next minor version, and the
  changelog says so.

A contract has its own rules for change, independent of the library's version:
[Evolving contracts](evolving-contracts.md).

