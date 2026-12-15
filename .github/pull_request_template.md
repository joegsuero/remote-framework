## What was wrong, or missing

<!-- What a user saw, or could not do. -->

## How the new test fails without this change

<!-- Name the test. For a subtle guarantee, say which mutation it catches
     (CONTRIBUTING.md). -->

## Checklist

- [ ] `pytest -q` and `ruff check .` pass
- [ ] `CHANGELOG.md` has an entry in the right section
- [ ] The guide (`docs/guide/`) says what changed, and `python docs/build.py` was run
- [ ] A change to packaging or optional dependencies was tried from a built wheel in a clean virtualenv
