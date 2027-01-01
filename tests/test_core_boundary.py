"""The framework-free core, held in place by a test instead of by discipline.

The framework rests on one property:
the contract, the transport, the security and the resilience layers work
without Django, so FastAPI and Flask can use them. The property is cheap to
lose -- one ``from django...`` at the top of a module, or one import of a
module that has one, and everything that imports it follows. It was lost that
way once already: ``utils/serializers.py`` inherited from
``DjangoJSONEncoder``, and that single line took the whole HTTP client with it
until it was replaced with :mod:`remote_framework.codec`.

So every module of the package is classified, and the classification is
checked in a subprocess where Django and DRF cannot be
imported at all. Installed-but-unconfigured would not do: a module that
imports ``django.conf`` at the top passes that and fails under FastAPI.
"""
import json
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PACKAGE = ROOT / 'remote_framework'

#: Modules that must import with no web framework installed. This list may
#: only grow: a module leaves it only by moving under a framework subpackage.
CORE = {
    'remote_framework',
    'remote_framework.__main__',
    'remote_framework.asgi',
    'remote_framework.batch',
    'remote_framework.backends',
    'remote_framework.backends.async_http',
    'remote_framework.backends.auth',
    'remote_framework.backends.auth.base',
    'remote_framework.backends.auth.basic',
    'remote_framework.backends.auth.exceptions',
    'remote_framework.backends.auth.jwt',
    'remote_framework.backends.auth.oauth',
    'remote_framework.backends.auth.service_token',
    'remote_framework.backends.auth.token',
    'remote_framework.backends.base',
    'remote_framework.backends.exceptions',
    'remote_framework.backends.http',
    'remote_framework.backends.http_transport',
    'remote_framework.backends.grpc_backend',
    'remote_framework.backends.grpc_relay',
    'remote_framework.backends.grpc_url',
    'remote_framework.client',
    'remote_framework.client_export',
    'remote_framework.call',
    'remote_framework.binding',
    'remote_framework.binding.protobuf',
    'remote_framework.binding.rest',
    'remote_framework.binding.standard',
    'remote_framework.cli',
    'remote_framework.codec',
    'remote_framework.columns',
    'remote_framework.concurrency',
    'remote_framework.config',
    # The public conformance suite: a third party certifies a
    # FastAPI or Litestar adapter with it, in a project with no Django.
    'remote_framework.conformance',
    'remote_framework.conformance._catalog',
    'remote_framework.conformance._suite',
    'remote_framework.conformance._wire',
    'remote_framework.context',
    'remote_framework.contract',
    'remote_framework.contract_diff',
    # Reads Django models or SQLAlchemy tables, and imports either when given one.
    'remote_framework.contract_draft',
    'remote_framework.contract_map',
    'remote_framework.deadlines',
    'remote_framework.doctor',
    'remote_framework.effects',
    'remote_framework.exceptions',
    'remote_framework.fastapi',
    'remote_framework.flask',
    'remote_framework.grpc_reflection',
    'remote_framework.grpc_server',
    'remote_framework.handler',
    'remote_framework.idempotency',
    'remote_framework.inbound',
    'remote_framework.inbox',
    'remote_framework.limits',
    'remote_framework.logging',
    'remote_framework.observability',
    'remote_framework.openapi',
    'remote_framework.outbox',
    'remote_framework.otel',
    'remote_framework.pipeline',
    'remote_framework.pydantic',
    'remote_framework.query',
    'remote_framework.querystring',
    'remote_framework.read_cache',
    'remote_framework.redis',
    'remote_framework.related',
    'remote_framework.remote_model',
    'remote_framework.resilience',
    'remote_framework.saga',
    'remote_framework.scopes',
    'remote_framework.secret',
    'remote_framework.security',
    'remote_framework.serving',
    'remote_framework.signing',
    'remote_framework.sqlalchemy_store',
    'remote_framework.testing',
    'remote_framework.tls',
    'remote_framework.bearer',
    'remote_framework.tokens',
    'remote_framework.typed',
    'remote_framework.transport',
    'remote_framework.usage',
    'remote_framework.utils',
    'remote_framework.utils.serializers',
    'remote_framework.wire',
    'remote_framework.wsgi',
}

#: Modules that belong in the core and do not import without Django yet. The
#: debt: it may only shrink, and the test below fails as soon as one of them
#: imports cleanly, so that it moves to CORE and stays there.
NOT_YET_CORE = {
    # Empty: every module that belongs in the core imports
    # without Django. Name, then reason, if one ever has to come back here.
}

#: Modules that are Django by nature and will live in the Django adapter.
DJANGO = {
    'remote_framework.manager',      # a models.Manager
    'remote_framework.django',       # the Django adapter's package
    'remote_framework.django.models',  # a models.Model
    'remote_framework.django.outbox',  # another
    'remote_framework.django.inbox',  # and another
    'remote_framework.model_fields',  # the Django field of each contract field
    'remote_framework.server',       # serve(): DRF views over querysets
    # Imports without Django, but reads request.META and builds an
    # HttpResponse: a Django middleware that happens to import lazily. The
    # ASGI and WSGI middlewares are the framework-free version.
    'remote_framework.middleware',
}

#: Top-level packages a core module may not need.
FRAMEWORKS = ('django', 'rest_framework')

_PROBE = """
import importlib, json, sys

class Refuse:
    def find_spec(self, name, path=None, target=None):
        if name.split('.')[0] in {frameworks!r}:
            raise ImportError('framework-free import of ' + name)

sys.meta_path.insert(0, Refuse())
for name in [m for m in sys.modules if m.split('.')[0] in {frameworks!r}]:
    del sys.modules[name]

results = {{}}
for name in {modules!r}:
    # Start each module from nothing. A failed import leaves behind the
    # submodules it managed to import before failing, and one of those would
    # otherwise pass on the strength of its parent's half-import.
    for loaded in [m for m in sys.modules if m.split('.')[0] == 'remote_framework']:
        del sys.modules[loaded]
    try:
        importlib.import_module(name)
        results[name] = None
    except Exception as e:
        results[name] = type(e).__name__ + ': ' + str(e)
print(json.dumps(results))
"""


def all_modules():
    names = set()
    for path in PACKAGE.rglob('*.py'):
        parts = path.relative_to(ROOT).with_suffix('').parts
        if parts[-1] == '__init__':
            parts = parts[:-1]
        names.add('.'.join(parts))
    return names


def import_without_frameworks(modules):
    """Import each module in a fresh interpreter with no framework importable.

    One interpreter for all of them, with the package purged from
    ``sys.modules`` between modules: as exact as one interpreter per module,
    and a fraction of the time.
    """
    code = _PROBE.format(frameworks=FRAMEWORKS, modules=sorted(modules))
    result = subprocess.run([sys.executable, '-c', code], cwd=ROOT,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.fixture(scope='module')
def imported():
    return import_without_frameworks(all_modules())


class TestTheCoreNeedsNoFramework:
    def test_every_core_module_imports_without_django(self, imported):
        failed = {name: imported[name] for name in sorted(CORE) if imported[name]}

        assert failed == {}, (
            'these core modules need a web framework to import: '
            f'{json.dumps(failed, indent=2)}. Import it lazily, inside the '
            'function that needs it, or move the module under a framework '
            'subpackage.')

    def test_everything_the_package_offers_by_star_needs_no_framework(self):
        # `import *` reads each name of __all__: one that needs Django made the
        # whole line fail in a FastAPI or Flask service.
        import remote_framework
        code = _PROBE.format(frameworks=FRAMEWORKS, modules=[]) + (
            'from remote_framework import *\n'
            'assert service and client and RemoteModel')
        result = subprocess.run([sys.executable, '-c', code], cwd=ROOT,
                                capture_output=True, text=True, timeout=120)

        assert result.returncode == 0, result.stderr
        assert remote_framework.RemoteManager       # still there by its name

    def test_the_debt_only_shrinks(self, imported):
        # A module that now imports cleanly has to move to CORE, or the next
        # change can break it again without anyone noticing.
        fixed = sorted(name for name in NOT_YET_CORE if imported[name] is None)

        assert fixed == [], (
            f'these modules now import without Django: {fixed}. Move them '
            'from NOT_YET_CORE to CORE.')


class TestEveryModuleIsClassified:
    def test_no_module_is_left_out(self):
        unclassified = sorted(all_modules() - CORE - set(NOT_YET_CORE) - DJANGO)

        assert unclassified == [], (
            f'these modules are in no list: {unclassified}. A new module '
            'belongs in CORE unless it is Django by nature.')

    def test_no_module_is_in_two_lists(self):
        lists = (CORE, set(NOT_YET_CORE), DJANGO)
        twice = sorted(name for name in all_modules()
                       if sum(name in group for group in lists) > 1)

        assert twice == []

    def test_no_list_names_a_module_that_is_gone(self):
        gone = sorted((CORE | set(NOT_YET_CORE) | DJANGO) - all_modules())

        assert gone == [], f'these modules no longer exist: {gone}'
