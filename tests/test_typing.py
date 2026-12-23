"""mypy reads a contract as it is written.

A contract is classes with annotations, and the generated client answers
records of those very classes, so a service's own type checking is only as
good as what mypy makes of a declaration -- and of the typed client that
``remote export --client`` writes, ``orders_client.py`` here. Runs mypy itself, on the files in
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


@pytest.mark.parametrize('name', ['typed_contract.py', 'typed_client.py', 'orders_client.py'])
def test_a_contract_and_its_typed_client_have_no_error(name):
    errors, stderr = mypy(HERE / name)

    assert errors == [] and not stderr.strip()


@pytest.mark.parametrize('name', ['mistyped_contract.py', 'mistyped_client.py'])
def test_what_is_wrong_is_refused_on_the_line_that_is_wrong(name):
    errors, _ = mypy(HERE / name)
    text = (HERE / name).read_text(encoding='utf-8').splitlines()
    expected = {(number, match.group(1)) for number, line in enumerate(text, start=1)
                for match in [re.search(r'# error: ([a-z-]+)$', line)] if match}
    found = set()
    for error in errors:
        number, code = re.search(r':(\d+): error: .*\[([a-z-]+)\]$', error).groups()
        found.add((int(number), code))

    assert found == expected
