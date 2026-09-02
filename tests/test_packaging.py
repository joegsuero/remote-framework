"""Guards against shipping a package that cannot import itself.

The published wheel once contained only the root package: every subpackage was
missing, so ``pip install django-remote-framework`` produced something that
failed on first import. These tests keep the package list and the declared
version honest without needing a full build.
"""
import importlib
import pkgutil
import re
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


def test_version_matches_pyproject():
    pyproject = (PROJECT_ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    declared = re.search(r'^version = "([^"]+)"',
                         pyproject, re.MULTILINE).group(1)

    assert remote_framework.__version__ == declared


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
])
def test_public_names_are_reachable_from_the_root_package(name):
    assert getattr(remote_framework, name) is not None
