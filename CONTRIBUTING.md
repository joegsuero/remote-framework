# Contributing

Thanks for looking. This is a `0.x` project with a small maintenance budget, so
the bar for merging is less about size and more about whether a change leaves
the library easier to trust.

## Setup

```bash
git clone https://github.com/joegsuero/django-remote-framework
cd django-remote-framework

python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

pip install -e ".[dev]"
```

## The loop

```bash
pytest                             # the whole suite, ~150 tests, under a second
pytest tests/core                  # unit tests
pytest tests/integration           # end-to-end, through a mocked HTTP layer
ruff check .                       # lint
```

Before opening a pull request:

```bash
pytest --cov=remote_framework --cov-report=term-missing
ruff check .
```

## Every fix comes with the test that would have caught it

This is the one rule worth stating outright, because ignoring it is how the
library ended up shipping a main code path that did not work. The two
integration test files existed but were **empty**, and the unit tests injected a
`MockBackend` directly into the queryset — so no test ever exercised the manager
that every real user goes through.

So: when you fix a bug, add the test at the level where the bug lived.

- A bug in the manager's backend resolution needs a test that starts from
  `Model.objects`, not one that hands a queryset a backend.
- A packaging bug needs a test that inspects the built artefact, not the source
  tree.
- A bug that only appears with a real HTTP round trip belongs in
  `tests/integration/`, using [`responses`](https://github.com/getsentry/responses).

If a test passes both before and after your fix, it is not testing the fix.

## Test layout

```
tests/
  core/           unit tests, MockBackend
  integration/
    backend/      the HTTP backend against a mocked transport
    end_to_end/   Model.objects downward, nothing injected
  test_packaging.py
```

`tests/models.py` holds `FakeProduct`, the shared concrete `RemoteModel`, and
`SAMPLE_PRODUCTS`. Use them rather than declaring new models unless the test is
specifically about model declaration.

## Style

- Match the surrounding code; there is no formatter in CI yet, deliberately —
  reformatting the tree would bury behavioural changes in noise.
- `ruff check .` must pass. The rule set is in `pyproject.toml`.
- Comments explain *why*, not *what*. A comment that restates the line above it
  is worse than none.
- Docstrings on anything public. Say what it does and what it costs — this is a
  library where a one-line call can be a network round trip, and hiding that is
  the main risk of the whole design.

## Scope

The project is deliberately narrow: **Python services talking to Python
services**, with the contract, the testability and the security defaults as the
things it does better than a hand-rolled client.

Changes that widen the scope — service discovery, an API gateway, event queues,
third-party API support, a full ORM over the network — are likely to be declined
even if they work. `docs/ANALISIS_PRODUCTO.md` sections 5 and 11 explain why.

If you are unsure whether something fits, open an issue before writing it.

## Reporting a security issue

Please do not open a public issue. Email the maintainer instead, and give a
description of the class of problem plus enough detail to reproduce it.

The known gaps are listed under "Known limitations" in
[CHANGELOG.md](CHANGELOG.md); those are tracked, not news.

## Commits and pull requests

- One concern per pull request. A behavioural fix and a formatting pass in the
  same diff makes both harder to review.
- Explain in the description what was broken and how the new test fails without
  the fix.
- Add a `CHANGELOG.md` entry under the unreleased heading, in the right section
  (`Fixed`, `Security`, `Changed`, `Added`, `Removed`).
