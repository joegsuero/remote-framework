"""mypy reads a contract as it is written (ADR-052).

A contract is classes with annotations, and the generated client answers
records of those very classes, so a service's own type checking is only as
good as what mypy makes of a declaration. Runs mypy itself, on the files in
``tests/typecheck``; skipped where mypy is not installed (it is in ``[lint]``).
"""
import pathlib
import re

import pytest

api = pytest.importorskip('mypy.api')

HERE = pathlib.Path(__file__).parent / 'typecheck'
ROOT = pathlib.Path(__file__).parent.parent


def mypy(path):
    stdout, stderr, status = api.run([
        str(path), '--python-version', '3.10', '--no-incremental',
        '--config-file', str(ROOT / 'pyproject.toml'), '--hide-error-context',
        '--no-error-summary', '--show-error-codes'])
    errors = [line for line in stdout.splitlines() if ': error:' in line]
    return errors, stderr


def test_a_contract_as_the_guide_writes_it_has_no_error():
    errors, stderr = mypy(HERE / 'typed_contract.py')

    assert errors == [] and not stderr.strip()


def test_records_and_values_built_wrong_are_refused_where_they_are_wrong():
    errors, _ = mypy(HERE / 'mistyped_contract.py')
    text = (HERE / 'mistyped_contract.py').read_text(encoding='utf-8').splitlines()
    expected = {(number, match.group(1)) for number, line in enumerate(text, start=1)
                for match in [re.search(r'# error: ([a-z-]+)$', line)] if match}
    found = set()
    for error in errors:
        number, code = re.search(r':(\d+): error: .*\[([a-z-]+)\]$', error).groups()
        found.add((int(number), code))

    assert found == expected
