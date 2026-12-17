"""Guards against shipping a package that cannot import itself.

The published wheel once contained only the root package: every subpackage was
missing, so ``pip install django-remote-framework`` (its name then) produced something that
failed on first import. These tests keep the package list and the declared
version honest without needing a full build.
"""
import importlib
import pkgutil
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import remote_framework

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _all_subpackages():
    """Every subpackage under ``remote_framework``, by dotted name."""
    return [
        name
        for _, name, is_pkg in pkgutil.walk_packages(
            remote_framework.__path__, prefix='remote_framework.')
        if is_pkg
    ]


def test_there_are_subpackages_to_check():
    # A sanity check on the test itself: if walk_packages returns nothing,
    # the parametrised test below would vacuously pass.
    assert len(_all_subpackages()) >= 3


@pytest.mark.parametrize('package_name', _all_subpackages())
def test_every_subpackage_imports(package_name):
    assert importlib.import_module(package_name) is not None


def _top_level_modules():
    """Every module directly under ``remote_framework``."""
    root = Path(remote_framework.__path__[0])
    return sorted(f'remote_framework.{path.stem}' for path in root.glob('*.py')
                  if path.stem != '__init__')


def test_no_module_needs_another_one_imported_first():
    """Each module must import on its own, in a fresh interpreter.

    A cycle between two modules is invisible in a test suite, because
    something always imports the other one first. It shows up as an
    ImportError for the one person whose first line is the module in the
    middle -- which is how `remote_framework.tls` reaching into
    `remote_framework.backends.exceptions` got caught, by the clean-install
    job rather than by anything here.

    One subprocess, with ``sys.modules`` purged between imports so each one is
    genuinely first.
    """
    script = textwrap.dedent("""
        import importlib
        import os
        import sys

        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'tests.settings')
        import django
        django.setup()

        for name in sys.argv[1:]:
            for loaded in [m for m in sys.modules if m.startswith('remote_framework')]:
                del sys.modules[loaded]
            importlib.import_module(name)
        print('ok')
    """)
    result = subprocess.run(
        [sys.executable, '-c', script, *_top_level_modules()],
        capture_output=True, text=True, cwd=str(PROJECT_ROOT))

    assert result.returncode == 0, result.stderr


def test_version_matches_pyproject():
    pyproject = (PROJECT_ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    declared = re.search(r'^version = "([^"]+)"',
                         pyproject, re.MULTILINE).group(1)

    assert remote_framework.__version__ == declared


def test_the_console_script_points_at_something_callable():
    # A wrong entry point does not fail at build time or at install time. It
    # fails the first time somebody types `remote`, in their environment.
    pyproject = (PROJECT_ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    declared = re.search(r'^remote = "([^"]+)"', pyproject,
                         re.MULTILINE).group(1)
    module_path, _, name = declared.partition(':')

    module = importlib.import_module(module_path)

    assert callable(getattr(module, name))


def test_the_cli_runs_without_arguments():
    # argparse exits the process on a usage error; `main` has to return the
    # code instead, or `python -m remote_framework` would raise SystemExit
    # through its own entry point.
    from remote_framework.cli import main

    assert main([]) == 2


def test_requirements_file_is_utf8_readable():
    # It used to be UTF-16 with a BOM, which pip cannot read.
    content = (PROJECT_ROOT / 'requirements.txt').read_text(encoding='utf-8')

    assert 'Django' in content
    assert '\x00' not in content


@pytest.mark.parametrize('name', [
    'RemoteModel', 'RemoteManager', 'RemoteQuerySet',
    'MockBackend', 'mock_remote_model',
    'RemoteAPIError', 'RemoteConnectionError', 'SecurityError',
    'deadline', 'Deadline', 'DeadlineExceeded',
    'request_context', 'RequestContext',
    'Instrumentation', 'Span', 'TraceContext', 'set_instrumentation',
    'TLSConfig', 'SpiffeVerifier', 'ConfigurationError',
    'ServiceToken', 'TokenManager', 'RequestSigner', 'SignatureVerifier',
    'service', 'Resource', 'Message', 'Field', 'contract_of', 'ContractError',
    'InvalidFilter',
])
def test_public_names_are_reachable_from_the_root_package(name):
    assert getattr(remote_framework, name) is not None


# --- TYPE INFORMATION (ADR-034) ----------------------------------------------

def test_the_package_says_it_is_typed():
    # PEP 561: without the marker shipped in the wheel, a type checker treats
    # the installed package as untyped and ignores every annotation in it.
    assert (PROJECT_ROOT / 'remote_framework' / 'py.typed').is_file()
    pyproject = (PROJECT_ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    assert re.search(r'remote_framework = \["py\.typed"\]', pyproject)


def _names_imported_for_type_checkers(path):
    import ast
    tree = ast.parse(path.read_text(encoding='utf-8'))
    found = set()
    for node in tree.body:
        # A function defined in the package itself is as visible as an import.
        if isinstance(node, ast.FunctionDef) and not node.name.startswith('_'):
            found.add(node.name)
        if (isinstance(node, ast.If) and isinstance(node.test, ast.Name)
                and node.test.id == 'TYPE_CHECKING'):
            for statement in ast.walk(node):
                if isinstance(statement, ast.ImportFrom):
                    found |= {alias.asname for alias in statement.names
                              if alias.asname == alias.name}
    return found


def test_every_public_name_is_visible_to_a_type_checker():
    # The root package hands out its names through __getattr__, so that
    # importing it has no side effects. A type checker cannot follow that: a
    # name missing from the TYPE_CHECKING block reads as Any in users' code,
    # and every mistake made with it goes unreported.
    visible = _names_imported_for_type_checkers(
        PROJECT_ROOT / 'remote_framework' / '__init__.py')
    missing = set(remote_framework.__all__) - {'__version__'} - visible
    assert not missing, f'add to the TYPE_CHECKING block of __init__.py: {sorted(missing)}'
    django = _names_imported_for_type_checkers(
        PROJECT_ROOT / 'remote_framework' / 'django' / '__init__.py')
    from remote_framework import django as django_package
    assert set(django_package.__all__) <= django


def test_every_module_but_three_defers_its_annotations():
    # Python 3.9 is supported, and `X | None` in an evaluated annotation is a
    # TypeError there. config.py, fastapi.py and the conformance contract are
    # the exceptions, because their annotations are read at runtime
    # (RemoteSettings' types by the environment parser, endpoint signatures by
    # FastAPI, the fields of a contract by `@service`), and are written in a
    # form 3.9 evaluates.
    evaluated = {'remote_framework/config.py', 'remote_framework/fastapi.py',
                 'remote_framework/conformance/_catalog.py'}
    missing = []
    for path in sorted((PROJECT_ROOT / 'remote_framework').rglob('*.py')):
        relative = path.relative_to(PROJECT_ROOT).as_posix()
        text = path.read_text(encoding='utf-8')
        if relative in evaluated or not text.strip():
            continue
        if 'from __future__ import annotations' not in text:
            missing.append(relative)
    assert not missing, missing
