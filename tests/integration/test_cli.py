"""The `remote` command: what it prints, and what it exits with.

The exit code is the part that has to be right. `remote doctor` is meant to
gate a deploy, so "1 when something is critical, 0 otherwise" is its contract
with a pipeline -- and the only way to know the packaging, the entry point and
the Django bootstrap all agree is to run it as a process, which is what the
last class does.
"""
import importlib
import json
import pathlib
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from remote_framework import doctor
from remote_framework.cli import main, render
from remote_framework.config import RemoteSettings
from remote_framework.contract import contract_of
from remote_framework.openapi import dumps, to_openapi

CLEAN_SETTINGS = """
SECRET_KEY = 'not-a-secret-in-a-test'
DEBUG = False
INSTALLED_APPS = []
MIDDLEWARE = [
    'remote_framework.middleware.RemoteDeadlineMiddleware',
    'remote_framework.middleware.RemoteContextMiddleware',
]
REMOTE_MODEL_SECURITY_PROFILE = 'public'
REMOTE_MODEL_BASE_URL = 'https://catalog.example.com/api/v1'
REMOTE_MODEL_ALLOWED_HOSTS = ['catalog.example.com']
REMOTE_MODEL_AUTH_METHOD = 'token'
REMOTE_MODEL_DEADLINE = 5.0
"""

BROKEN_SETTINGS = CLEAN_SETTINGS + """
REMOTE_MODEL_TLS_VERIFY = False
"""


@pytest.fixture(autouse=True)
def keep_the_environment(monkeypatch):
    """`_setup_django` writes DJANGO_SETTINGS_MODULE. Undo it after each test."""
    monkeypatch.setenv('DJANGO_SETTINGS_MODULE', 'tests.settings')


def settings_module(tmp_path, body, name='projsettings'):
    path = tmp_path / f'{name}.py'
    path.write_text(textwrap.dedent(body), encoding='utf-8')
    return path


class TestTheCommandItself:
    def test_no_subcommand_prints_help_and_fails(self, capsys):
        assert main([]) == 2
        assert 'doctor' in capsys.readouterr().out

    def test_doctor_reports_and_fails_on_a_critical_finding(self, capsys):
        # tests/settings.py runs the 'dev' profile with DEBUG off, which is
        # exactly what the doctor is supposed to refuse.
        code = main(['doctor', '--no-color'])
        out = capsys.readouterr().out

        assert code == 1
        assert 'remote doctor' in out
        assert 'profile.dev-in-production' in out

    def test_ci_can_skip_reading_secrets(self, capsys, settings, monkeypatch):
        from remote_framework.secret import EnvSecret
        monkeypatch.delenv('NOT_IN_CI', raising=False)
        settings.REMOTE_MODEL_SIGNING_KEY = EnvSecret('NOT_IN_CI')

        main(['doctor', '--json'])
        read = json.loads(capsys.readouterr().out)
        main(['doctor', '--json', '--no-read-secrets'])
        skipped = json.loads(capsys.readouterr().out)

        assert 'secret.unreadable' in [f['code'] for f in read['findings']]
        assert 'secret.unreadable' not in [f['code'] for f in skipped['findings']]

    def test_json_output_is_json(self, capsys):
        main(['doctor', '--json'])

        payload = json.loads(capsys.readouterr().out)
        assert payload['checks'] == len(doctor.CHECKS)
        assert payload['counts']['critical'] >= 1

    def test_it_refuses_to_audit_settings_it_was_not_asked_about(self,
                                                                  capsys):
        # Django reads its settings module once. In a process where that has
        # already happened, --settings cannot take effect -- and a report
        # describing the wrong configuration is worse than no report.
        code = main(['doctor', '--settings', 'some.other.settings'])
        error = capsys.readouterr().err

        assert code == 2
        assert 'some.other.settings' in error
        assert 'tests.settings' in error


class TestWhichSettingsAreLoaded:
    """The guard against auditing the wrong settings must see the right ones.

    `override_settings` -- and pytest-django's `settings` fixture -- wrap the
    loaded settings in a UserSettingsHolder, which declares
    `SETTINGS_MODULE = None` as a class attribute. The first version of the
    guard read that and refused to audit the very settings that were loaded.
    """

    def test_a_settings_module(self):
        from remote_framework.cli import _loaded_settings_module
        loaded = SimpleNamespace(SETTINGS_MODULE='proj.settings')

        assert _loaded_settings_module(
            SimpleNamespace(_wrapped=loaded)) == 'proj.settings'

    def test_the_same_module_under_an_override(self):
        from django.conf import UserSettingsHolder

        from remote_framework.cli import _loaded_settings_module
        loaded = SimpleNamespace(SETTINGS_MODULE='proj.settings')

        assert _loaded_settings_module(SimpleNamespace(
            _wrapped=UserSettingsHolder(loaded))) == 'proj.settings'

    def test_configured_by_hand_there_is_no_module(self):
        from django.conf import UserSettingsHolder, global_settings

        from remote_framework.cli import _loaded_settings_module

        assert _loaded_settings_module(SimpleNamespace(
            _wrapped=UserSettingsHolder(global_settings))) is None

    def test_an_overridden_setting_is_still_audited(self, capsys, settings):
        settings.REMOTE_MODEL_TIMEOUT = 7

        code = main(['doctor', '--json'])

        assert code != 2, capsys.readouterr().err
        assert json.loads(capsys.readouterr().out)['checks']


class TestRendering:
    def test_a_clean_report_says_so(self):
        text = render(doctor.Report([], 12, _summary()))

        assert 'Nothing to report.' in text
        assert 'all clear' in text

    def test_a_finding_shows_its_code_level_and_fix(self):
        report = doctor.Report(
            [doctor.Finding(doctor.CRITICAL, 'tls.verify-off',
                            'Verification is off.', 'Anyone can read this.',
                            'Set a CA bundle.')],
            12, _summary())

        text = render(report)

        assert 'CRITICAL' in text
        assert 'tls.verify-off' in text
        assert 'Anyone can read this.' in text
        assert '-> Set a CA bundle.' in text

    def test_colour_is_opt_in(self):
        report = doctor.Report(
            [doctor.Finding(doctor.WARNING, 'a.b', 'Something.')],
            1, _summary())

        assert '\033[' not in render(report, color=False)
        assert '\033[' in render(report, color=True)

    def test_the_tally_does_not_say_criticals(self):
        report = doctor.Report(
            [doctor.Finding(doctor.CRITICAL, 'a.b', 'One.'),
             doctor.Finding(doctor.CRITICAL, 'c.d', 'Two.'),
             doctor.Finding(doctor.NOTE, 'e.f', 'Three.')],
            3, _summary())

        text = render(report)

        assert '2 critical' in text
        assert 'criticals' not in text
        assert '1 note' in text and '1 notes' not in text

    def test_the_summary_names_which_settings_were_read(self):
        summary = _summary()
        summary['django'] = 'not configured'

        assert 'library defaults' in render(doctor.Report([], 1, summary))

        summary['sources'] = ['remote.toml', 'environment']
        assert 'remote.toml, environment' in render(doctor.Report([], 1, summary))

    def test_output_survives_a_console_that_cannot_encode_it(self,
                                                              monkeypatch):
        # A Windows console is cp1252, and a finding quotes hostnames and
        # paths verbatim. Losing a character beats losing the report.
        from remote_framework.cli import _write

        class Cp1252Stdout:
            encoding = 'cp1252'

            def __init__(self):
                self.written = ''

            def write(self, text):
                text.encode('cp1252')
                self.written += text

            def flush(self):
                pass

        stdout = Cp1252Stdout()
        monkeypatch.setattr(sys, 'stdout', stdout)

        _write('a destination named → here')

        assert 'a destination named' in stdout.written
        assert 'here' in stdout.written


class TestAsAProcess:
    """Packaging, entry point and Django bootstrap, exercised together."""

    @staticmethod
    def run(tmp_path, body, *args):
        settings_module(tmp_path, body)
        return subprocess.run(
            [sys.executable, '-m', 'remote_framework', 'doctor',
             '--settings', 'projsettings', '--no-color', *args],
            capture_output=True, text=True, cwd=str(tmp_path),
            env=_child_env(), timeout=60)

    def test_a_clean_configuration_exits_zero(self, tmp_path):
        result = self.run(tmp_path, CLEAN_SETTINGS)

        assert result.returncode == 0, result.stdout + result.stderr
        assert 'catalog.example.com' in result.stdout

    def test_a_critical_finding_exits_one(self, tmp_path):
        result = self.run(tmp_path, BROKEN_SETTINGS)

        assert result.returncode == 1
        assert 'tls.verify-off' in result.stdout

    def test_a_settings_module_that_does_not_exist_is_a_usage_error(
            self, tmp_path):
        result = subprocess.run(
            [sys.executable, '-m', 'remote_framework', 'doctor',
             '--settings', 'no.such.settings'],
            capture_output=True, text=True, cwd=str(tmp_path),
            env=_child_env(), timeout=60)

        assert result.returncode == 2
        assert 'no.such.settings' in result.stderr
        # Not "Django is not installed": that would send whoever ran this
        # looking in entirely the wrong place.
        assert 'not installed' not in result.stderr

    def test_strict_fails_on_warnings_too(self, tmp_path):
        body = CLEAN_SETTINGS + '\nREMOTE_MODEL_PIN_ADDRESS = False\n'

        assert self.run(tmp_path, body).returncode == 0
        assert self.run(tmp_path, body, '--strict').returncode == 1



REMOTE_TOML = """
REMOTE_MODEL_SECURITY_PROFILE = "public"
REMOTE_MODEL_BASE_URL = "https://catalog.example.com/api/v1"
REMOTE_MODEL_ALLOWED_HOSTS = ["catalog.example.com"]
REMOTE_MODEL_AUTH_METHOD = "token"
REMOTE_MODEL_DEADLINE = 5.0
"""


class TestWithoutDjango:
    """``--config``, ``--env`` and ``--app``: what a FastAPI or Flask service starts with.

    Run as processes, with no DJANGO_SETTINGS_MODULE, because that is the
    only way to have no Django settings at all: this test run has them.
    """

    @staticmethod
    def run(tmp_path, *args, env=None):
        child = _child_env()
        child.update(env or {})
        return subprocess.run(
            [sys.executable, '-m', 'remote_framework', 'doctor', '--no-color', *args],
            capture_output=True, text=True, cwd=str(tmp_path), env=child, timeout=60)

    def test_a_toml_file_is_audited_and_named(self, tmp_path):
        (tmp_path / 'remote.toml').write_text(REMOTE_TOML, encoding='utf-8')
        result = self.run(tmp_path, '--config', 'remote.toml')

        assert result.returncode == 0, result.stdout + result.stderr
        assert 'catalog.example.com' in result.stdout
        assert 'settings  remote.toml' in result.stdout

    def test_a_critical_finding_in_the_file_exits_one(self, tmp_path):
        (tmp_path / 'remote.toml').write_text(
            REMOTE_TOML + 'REMOTE_MODEL_TLS_VERIFY = false\n', encoding='utf-8')

        result = self.run(tmp_path, '--config', 'remote.toml')
        assert result.returncode == 1
        assert 'tls.verify-off' in result.stdout

    def test_a_pyproject_table_is_read(self, tmp_path):
        (tmp_path / 'pyproject.toml').write_text(
            '[project]\nname = "svc"\n\n[tool.remote_framework]\n' + REMOTE_TOML,
            encoding='utf-8')

        result = self.run(tmp_path, '--config', 'pyproject.toml')
        assert result.returncode == 0, result.stdout + result.stderr

    def test_the_environment_wins_over_the_file(self, tmp_path):
        (tmp_path / 'remote.toml').write_text(REMOTE_TOML, encoding='utf-8')
        result = self.run(tmp_path, '--config', 'remote.toml', '--env',
                          env={'REMOTE_MODEL_TLS_VERIFY': 'false'})

        assert result.returncode == 1
        assert 'tls.verify-off' in result.stdout
        assert 'settings  remote.toml, environment' in result.stdout

    def test_a_misspelt_setting_is_a_usage_error_naming_the_file(self, tmp_path):
        (tmp_path / 'remote.toml').write_text('REMOTE_MODEL_TIMEUOT = 3\n', encoding='utf-8')
        result = self.run(tmp_path, '--config', 'remote.toml')

        assert result.returncode == 2
        assert 'remote.toml' in result.stderr
        assert 'REMOTE_MODEL_TIMEOUT' in result.stderr

    def test_a_secret_written_into_the_file_is_named_with_the_file(self, tmp_path):
        (tmp_path / 'remote.toml').write_text(
            REMOTE_TOML + 'REMOTE_MODEL_SIGNING_KEY = "' + 'k' * 40 + '"\n'
            'REMOTE_MODEL_SIGNING_KEY_ID = "orders"\n', encoding='utf-8')
        result = self.run(tmp_path, '--config', 'remote.toml', '--json')
        literal = [f for f in json.loads(result.stdout)['findings']
                   if f['code'] == 'secret.literal']

        assert 'REMOTE_MODEL_SIGNING_KEY (in remote.toml)' in literal[0]['summary']
        assert 'k' * 40 not in result.stdout

    def test_a_reference_in_the_file_is_read_not_reported(self, tmp_path):
        (tmp_path / 'remote.toml').write_text(
            REMOTE_TOML + 'REMOTE_MODEL_SIGNING_KEY = { env = "ORDERS_KEY" }\n'
            'REMOTE_MODEL_SIGNING_KEY_ID = "orders"\n', encoding='utf-8')
        result = self.run(tmp_path, '--config', 'remote.toml', '--json',
                          env={'ORDERS_KEY': 'k' * 40})
        report = json.loads(result.stdout)

        assert 'secret.literal' not in [f['code'] for f in report['findings']]
        assert report['summary']['secrets'] == '1 referenced (env)'

    def test_an_app_module_that_configures_at_import(self, tmp_path):
        (tmp_path / 'svc.py').write_text(textwrap.dedent("""
            from remote_framework import configure
            configure(REMOTE_MODEL_SECURITY_PROFILE='public',
                      REMOTE_MODEL_BASE_URL='http://catalog.example.com/api')
            """), encoding='utf-8')
        result = self.run(tmp_path, '--app', 'svc')

        assert result.returncode == 1
        assert 'base-url.plain-http' in result.stdout
        assert 'settings  configure()' in result.stdout

    def test_an_app_factory_is_called_after_the_files(self, tmp_path):
        (tmp_path / 'remote.toml').write_text(REMOTE_TOML, encoding='utf-8')
        (tmp_path / 'svc.py').write_text(textwrap.dedent("""
            from remote_framework import configure

            def create_app():
                configure(REMOTE_MODEL_TLS_VERIFY=False)
            """), encoding='utf-8')

        # Imported but not called: nothing configured beyond the file.
        assert self.run(tmp_path, '--config', 'remote.toml', '--app', 'svc').returncode == 0
        result = self.run(tmp_path, '--config', 'remote.toml', '--app', 'svc:create_app')
        assert result.returncode == 1
        assert 'tls.verify-off' in result.stdout
        assert 'settings  remote.toml, configure()' in result.stdout

    @pytest.mark.parametrize('call', ['self, environ, start_response',
                                      'self, scope, receive, send'])
    def test_an_app_already_built_is_audited_as_its_module_left_it(self, tmp_path, call):
        # `svc:app` is what gunicorn and uvicorn take, so it is what people try.
        (tmp_path / 'svc.py').write_text(textwrap.dedent(f"""
            from remote_framework import configure
            configure(REMOTE_MODEL_TLS_VERIFY=False)

            class App:
                def __call__({call}):
                    raise AssertionError('called')

            app = App()
            """), encoding='utf-8')
        result = self.run(tmp_path, '--app', 'svc:app')

        assert result.returncode == 1, result.stderr
        assert 'tls.verify-off' in result.stdout

    def test_a_factory_missing_an_argument_is_a_usage_error(self, tmp_path):
        (tmp_path / 'svc.py').write_text('def create_app(config): ...\n', encoding='utf-8')
        result = self.run(tmp_path, '--app', 'svc:create_app')

        assert result.returncode == 2
        assert "'config'" in result.stderr

    def test_an_app_that_cannot_import_is_a_usage_error(self, tmp_path):
        (tmp_path / 'svc.py').write_text('raise RuntimeError("no database")\n',
                                         encoding='utf-8')
        result = self.run(tmp_path, '--app', 'svc')

        assert result.returncode == 2
        assert 'no database' in result.stderr

    def test_a_name_that_is_not_a_function_is_a_usage_error(self, tmp_path):
        (tmp_path / 'svc.py').write_text('app = 3\n', encoding='utf-8')
        result = self.run(tmp_path, '--app', 'svc:create_app')

        assert result.returncode == 2
        assert 'create_app' in result.stderr

    def test_django_settings_and_a_configuration_without_django_are_exclusive(
            self, tmp_path):
        (tmp_path / 'remote.toml').write_text(REMOTE_TOML, encoding='utf-8')
        settings_module(tmp_path, CLEAN_SETTINGS)
        result = self.run(tmp_path, '--settings', 'projsettings', '--config', 'remote.toml')

        assert result.returncode == 2
        assert 'one or the other' in result.stderr

    @pytest.mark.flask
    def test_a_flask_factory_is_audited_from_its_app_config(self, tmp_path):
        pytest.importorskip('flask')
        (tmp_path / 'svc.py').write_text(textwrap.dedent("""
            import flask
            from remote_framework.flask import RemoteFramework

            def create_app():
                app = flask.Flask('svc')
                app.config.update(REMOTE_MODEL_TLS_VERIFY=False)
                RemoteFramework(app)
                return app
            """), encoding='utf-8')
        result = self.run(tmp_path, '--app', 'svc:create_app')

        assert result.returncode == 1
        assert 'tls.verify-off' in result.stdout
        assert 'settings  Flask app.config' in result.stdout


CONTRACT = """
from decimal import Decimal

from remote_framework import Field, Resource, service


@service(name='catalogo', version='v1')
class Catalogo:
    class Producto(Resource):
        id: int = Field(pk=True)
        precio: Decimal = Field(filterable=['lt'])


class NotAContract:
    pass
"""

IDEMPOTENT = """
from remote_framework import Field, Resource, action, service


@service(name='catalogo', version='v1')
class Catalogo:
    class Producto(Resource):
        id: int = Field(pk=True)
        precio: int

        @action(idempotent=True)
        def recalcular(self) -> None: ...
"""


@pytest.fixture
def contract(tmp_path, monkeypatch):
    """Write a module into a project directory and make it the cwd.

    The command puts the working directory on the path, as it has to for
    the console script; the path and the module cache are put back after.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    written = []

    def write(body):
        name = f'contracts_{len(written)}_{tmp_path.name}'
        (tmp_path / f'{name}.py').write_text(textwrap.dedent(body),
                                             encoding='utf-8')
        importlib.invalidate_caches()
        written.append(name)
        return name

    yield write
    for name in written:
        sys.modules.pop(name, None)


class TestExport:
    def test_it_writes_the_openapi_document_of_a_service(self, contract,
                                                          capsys):
        name = contract(CONTRACT)

        code = main(['export', '--openapi', f'{name}:Catalogo'])

        assert code == 0
        spec = contract_of(sys.modules[name].Catalogo)
        assert json.loads(capsys.readouterr().out) == to_openapi(spec)

    def test_a_file_gets_exactly_the_text_and_line_endings_of_dumps(
            self, contract, tmp_path):
        # The committed file is compared byte for byte in CI; a Windows
        # machine writing \r\n would make it differ on every run.
        name = contract(CONTRACT)
        target = tmp_path / 'openapi.json'

        code = main(['export', '--openapi', f'{name}:Catalogo', '-o',
                     str(target)])

        assert code == 0
        spec = contract_of(sys.modules[name].Catalogo)
        assert target.read_bytes() == dumps(spec).encode('utf-8')

    def test_an_invalid_contract_exits_1_with_every_problem(self, contract,
                                                           capsys):
        name = contract(CONTRACT.replace("        precio: Decimal",
                                         "        limit: int\n"
                                         "        offset: int\n"
                                         "        precio: Decimal"))

        code = main(['export', '--openapi', f'{name}:Catalogo'])

        err = capsys.readouterr().err
        assert code == 1
        assert 'limit is reserved' in err and 'offset is reserved' in err

    @pytest.mark.parametrize('target, message', [
        ('no_such_contracts:Catalogo', "Cannot import 'no_such_contracts'"),
        ('catalogo', 'module:Class'),
        (':Catalogo', 'module:Class'),
    ])
    def test_a_target_that_is_not_there_is_a_usage_error(self, contract,
                                                         capsys, target,
                                                         message):
        assert main(['export', '--openapi', target]) == 2
        assert message in capsys.readouterr().err

    @pytest.mark.parametrize('attribute, message', [
        ('Nope', 'has no Nope'),
        ('Catalogo.Producto', 'is a resource'),
        ('NotAContract', 'is not a contract'),
    ])
    def test_something_that_is_not_a_service_is_a_usage_error(
            self, contract, capsys, attribute, message):
        name = contract(CONTRACT)

        assert main(['export', '--openapi', f'{name}:{attribute}']) == 2
        assert message in capsys.readouterr().err

    def test_a_missing_import_inside_the_target_is_not_blamed_on_it(
            self, contract):
        # "Cannot import contracts_0" would send the reader to the path, when
        # the traceback would send them to the line that is wrong.
        name = contract('import no_such_dependency_anywhere\n' + CONTRACT)

        with pytest.raises(ModuleNotFoundError,
                           match='no_such_dependency_anywhere'):
            main(['export', '--openapi', f'{name}:Catalogo'])

    def test_a_format_has_to_be_chosen(self):
        with pytest.raises(SystemExit) as caught:
            main(['export', 'contracts:Catalogo'])

        assert caught.value.code == 2

    def test_the_console_script_imports_from_the_working_directory(
            self, tmp_path):
        # `python -m` puts the working directory on the path; the installed
        # `remote` script does not, and that is how people will run this.
        script = pathlib.Path(sys.executable).with_name('remote')
        if not script.exists():
            pytest.skip('no `remote` console script next to this interpreter')
        (tmp_path / 'shop_contracts.py').write_text(textwrap.dedent(CONTRACT),
                                                    encoding='utf-8')

        result = subprocess.run(
            [str(script), 'export', '--openapi', 'shop_contracts:Catalogo'],
            capture_output=True, text=True, cwd=str(tmp_path),
            env=_child_env(), timeout=60)

        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)['info'] == {'title': 'catalogo',
                                                     'version': 'v1'}


class TestContractDiff:
    """`remote contract diff`: the exit code is what CI acts on."""

    def exported(self, contract, tmp_path, body=CONTRACT):
        name = contract(body)
        target = tmp_path / f'{name}.json'
        assert main(['export', '--openapi', f'{name}:Catalogo', '-o',
                     str(target)]) == 0
        return str(target)

    def test_a_breaking_change_within_a_version_exits_1(self, contract,
                                                        tmp_path, capsys):
        old = self.exported(contract, tmp_path)
        new = contract(CONTRACT.replace(
            "        precio: Decimal = Field(filterable=['lt'])\n", ''))
        capsys.readouterr()

        code = main(['contract', 'diff', old, f'{new}:Catalogo'])

        out = capsys.readouterr().out
        assert code == 1
        assert 'BREAKING    Producto.precio' in out
        assert 'publish the contract as v2' in out

    def test_a_compatible_change_exits_0(self, contract, tmp_path, capsys):
        old = self.exported(contract, tmp_path)
        new = contract(CONTRACT.replace("filterable=['lt']",
                                        "filterable=['lt', 'gt']"))

        assert main(['contract', 'diff', old, f'{new}:Catalogo']) == 0
        assert 'Nothing breaks.' in capsys.readouterr().out

    def test_a_breaking_change_in_a_new_version_exits_0(self, contract,
                                                        tmp_path, capsys):
        # The field was deprecated in v1, so v2 may drop it.
        deprecated = CONTRACT.replace(
            "precio: Decimal = Field(filterable=['lt'])",
            "precio: Decimal = Field(filterable=['lt'], deprecated='use neto')")
        old = self.exported(contract, tmp_path, body=deprecated)
        new = contract(deprecated.replace("version='v1'", "version='v2'").replace(
            "        precio: Decimal = Field(filterable=['lt'], deprecated='use neto')\n",
            ''))

        assert main(['contract', 'diff', old, f'{new}:Catalogo']) == 0
        assert 'its breaking changes are expected' in capsys.readouterr().out

    def test_an_export_against_its_own_declaration_has_no_changes(
            self, contract, tmp_path, capsys):
        # The CI loop: export, commit, and later compare the commit with
        # the declaration. With nothing changed it has to be silent.
        old = self.exported(contract, tmp_path)
        name = pathlib.Path(old).stem

        assert main(['contract', 'diff', old, f'{name}:Catalogo']) == 0
        assert 'No changes.' in capsys.readouterr().out

    def test_json_output_is_json(self, contract, tmp_path, capsys):
        old = self.exported(contract, tmp_path)
        new = contract(CONTRACT.replace(
            "        precio: Decimal = Field(filterable=['lt'])\n", ''))
        capsys.readouterr()

        assert main(['contract', 'diff', old, f'{new}:Catalogo',
                     '--json']) == 1
        report = json.loads(capsys.readouterr().out)
        assert report['fails'] is True
        assert report['changes'][0]['where'] == 'Producto.precio'

    @pytest.mark.parametrize('breakage, message', [
        (lambda text: text.replace("name='catalogo'", "name='tienda'"),
         'different services'),
        (lambda text: text.replace("version='v1'", "version='v0'"),
         'old first'),
        (lambda text: text.replace("        precio: Decimal",
                                   "        limit: int\n        precio: Decimal"),
         'limit is reserved'),
    ], ids=['another service', 'an older version', 'an invalid contract'])
    def test_what_cannot_be_compared_exits_2_not_1(self, contract, tmp_path,
                                                   capsys, breakage, message):
        # 1 means "a breaking change" to CI. Nothing was compared here, and
        # failing as if something had been would send the reader after a
        # change that does not exist.
        old = self.exported(contract, tmp_path)
        new = contract(breakage(CONTRACT))
        capsys.readouterr()

        assert main(['contract', 'diff', old, f'{new}:Catalogo']) == 2
        assert message in capsys.readouterr().err

    @pytest.mark.parametrize('content, message', [
        ('not json', 'is not JSON'),
        ('{"openapi": "3.1.0", "info": {"title": "catalogo", '
         '"version": "v1"}}', 'no x-remote-binding'),
    ])
    def test_an_unreadable_document_exits_2(self, contract, tmp_path, capsys,
                                            content, message):
        document = tmp_path / 'old.json'
        document.write_text(content, encoding='utf-8')
        name = contract(CONTRACT)

        assert main(['contract', 'diff', str(document), f'{name}:Catalogo']) == 2
        assert message in capsys.readouterr().err

    def test_a_missing_file_exits_2(self, contract, tmp_path, capsys):
        name = contract(CONTRACT)

        assert main(['contract', 'diff', str(tmp_path / 'gone.json'),
                     f'{name}:Catalogo']) == 2
        assert 'Cannot read' in capsys.readouterr().err

    def test_contract_alone_prints_help_and_exits_2(self, capsys):
        assert main(['contract']) == 2
        assert 'diff' in capsys.readouterr().out

    def test_as_a_process_the_exit_code_reaches_the_shell(self, tmp_path):
        (tmp_path / 'before.py').write_text(textwrap.dedent(CONTRACT),
                                            encoding='utf-8')
        (tmp_path / 'after.py').write_text(textwrap.dedent(CONTRACT.replace(
            "        precio: Decimal = Field(filterable=['lt'])\n", '')),
            encoding='utf-8')

        result = subprocess.run(
            [sys.executable, '-m', 'remote_framework', 'contract', 'diff',
             'before:Catalogo', 'after:Catalogo'],
            capture_output=True, text=True, cwd=str(tmp_path),
            env=_child_env(), timeout=60)

        assert result.returncode == 1, result.stdout + result.stderr
        assert 'Producto.precio' in result.stdout


def _summary():
    from remote_framework.doctor import Audit, describe
    return describe(Audit(settings=RemoteSettings(), django=None))


def _child_env():
    """The parent environment, minus anything that would pick the settings.

    The subprocess is given `--settings` and must use it; inheriting
    DJANGO_SETTINGS_MODULE from the test run would silently audit the wrong
    configuration and every assertion here would still pass.
    """
    import os

    env = dict(os.environ)
    env.pop('DJANGO_SETTINGS_MODULE', None)
    for name in ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy'):
        env.pop(name, None)
    env['PYTHONPATH'] = str(_repo_root())
    return env


def _repo_root():
    import pathlib

    return pathlib.Path(__file__).resolve().parents[2]


class TestContractLock:
    """`remote contract lock` and `remote export --proto`."""

    @pytest.fixture(autouse=True)
    def _protobuf(self):
        pytest.importorskip('google.protobuf')

    def test_it_writes_the_lock_next_to_the_module_and_check_passes(
            self, contract, tmp_path, capsys):
        name = contract(CONTRACT)
        assert main(['contract', 'lock', f'{name}:Catalogo']) == 0
        written = json.loads((tmp_path / 'catalogo.v1.lock.json').read_text())
        assert written['messages']['Producto'] == {'id': 1, 'precio': 2}
        assert main(['contract', 'lock', '--check', f'{name}:Catalogo']) == 0

    def test_check_fails_without_a_lock_and_when_the_contract_moved_on(
            self, contract, tmp_path, capsys):
        name = contract(CONTRACT)
        assert main(['contract', 'lock', '--check', f'{name}:Catalogo']) == 1
        assert 'no lock' in capsys.readouterr().err
        main(['contract', 'lock', f'{name}:Catalogo'])
        grown = contract(CONTRACT.replace(
            "        precio: Decimal = Field(filterable=['lt'])",
            "        precio: Decimal = Field(filterable=['lt'])\n        stock: int"))
        assert main(['contract', 'lock', '--check', f'{grown}:Catalogo']) == 1
        assert 'Producto.stock' in capsys.readouterr().err
        # Writing again keeps 1 and 2, and gives stock 3.
        assert main(['contract', 'lock', f'{grown}:Catalogo']) == 0
        written = json.loads((tmp_path / 'catalogo.v1.lock.json').read_text())
        assert written['messages']['Producto'] == {'id': 1, 'precio': 2, 'stock': 3}

    def test_an_action_that_stops_being_idempotent_is_caught(self, contract, tmp_path,
                                                             capsys):
        """Field numbers were all the lock watched, and an action that
        stopped being idempotent passed `--check` while every client of v1
        still retried it after a network failure."""
        promised = contract(IDEMPOTENT)
        assert main(['contract', 'lock', f'{promised}:Catalogo']) == 0
        lock = tmp_path / 'catalogo.v1.lock.json'
        assert json.loads(lock.read_text())['idempotent'] == ['Producto.recalcular']
        before = lock.read_text()
        capsys.readouterr()

        broken = contract(IDEMPOTENT.replace('@action(idempotent=True)', '@action()'))
        assert main(['contract', 'lock', '--check', f'{broken}:Catalogo']) == 1
        assert 'Producto.recalcular is no longer idempotent' in capsys.readouterr().err
        # Writing the lock again does not paper over it either.
        assert main(['contract', 'lock', f'{broken}:Catalogo']) == 1
        assert 'publish the contract as v2' in capsys.readouterr().err
        assert lock.read_text() == before

    def test_a_lock_that_does_not_record_an_idempotent_action_is_behind(
            self, contract, tmp_path, capsys):
        plain = contract(IDEMPOTENT.replace('@action(idempotent=True)', '@action()'))
        assert main(['contract', 'lock', f'{plain}:Catalogo']) == 0
        assert json.loads((tmp_path / 'catalogo.v1.lock.json').read_text())['idempotent'] == []
        # Becoming idempotent is compatible, and the lock has to learn it.
        promised = contract(IDEMPOTENT)
        assert main(['contract', 'lock', '--check', f'{promised}:Catalogo']) == 1
        assert 'the lock does not say so' in capsys.readouterr().err
        assert main(['contract', 'lock', f'{promised}:Catalogo']) == 0
        assert main(['contract', 'lock', '--check', f'{promised}:Catalogo']) == 0
    @pytest.mark.parametrize('check', [False, True])
    def test_a_class_with_no_source_file_asks_for_output(
            self, contract, tmp_path, capsys, check):
        # A module with no __file__ gives no "next to it": open(None) used to
        # raise TypeError, and --check spoke of a lock "at None".
        name = contract(f"""
            import sys, types
            virtual = types.ModuleType('virtual_{tmp_path.name}')
            sys.modules[virtual.__name__] = virtual
            exec({CONTRACT!r}, virtual.__dict__)
            Catalogo = virtual.Catalogo
            """)
        argv = ['contract', 'lock'] + (['--check'] if check else []) + [f'{name}:Catalogo']
        assert main(argv) == 2
        assert 'Pass --output' in capsys.readouterr().err
        assert list(tmp_path.glob('*.lock.json')) == []

        target = tmp_path / 'elsewhere.lock.json'
        assert main(['contract', 'lock', '--output', str(target), f'{name}:Catalogo']) == 0
        assert json.loads(target.read_text())['messages']['Producto'] == {'id': 1,
                                                                          'precio': 2}

    def test_export_proto_needs_the_lock_and_then_writes_the_file(self, contract, capsys):
        name = contract(CONTRACT)
        assert main(['export', '--proto', f'{name}:Catalogo']) == 1
        assert 'remote contract lock' in capsys.readouterr().err
        main(['contract', 'lock', f'{name}:Catalogo'])
        capsys.readouterr()
        assert main(['export', '--proto', f'{name}:Catalogo']) == 0
        text = capsys.readouterr().out
        assert 'package catalogo.v1;' in text
        assert 'rpc ListProducto(ListProductoRequest) returns (ProductoPage);' in text


class TestReconcile:
    """``remote reconcile``: the undos failed writes left recorded."""

    STEPS = textwrap.dedent('''
        from remote_framework.saga import undo_step

        RELEASED = []
        DOWN = []

        @undo_step('release', still_needed=lambda order, **_: order != 'committed')
        def release(order):
            if DOWN:
                raise ConnectionError('down')
            RELEASED.append(order)
    ''')

    @pytest.fixture
    def steps(self, tmp_path, monkeypatch):
        from remote_framework import saga
        name = f'undo_steps_{id(self)}'
        (tmp_path / f'{name}.py').write_text(self.STEPS, encoding='utf-8')
        monkeypatch.chdir(tmp_path)
        monkeypatch.syspath_prepend(str(tmp_path))
        saga._JOURNALS.clear()
        journal = saga.journal()
        for entry, order in (('a', 'lost'), ('b', 'committed')):
            journal.add(entry, {'step': 'release', 'arguments': {'order': order},
                                'recorded': 0, 'tries': 0})
        yield name, journal
        saga._JOURNALS.clear()
        saga._STEPS.clear()
        sys.modules.pop(name, None)

    def test_it_runs_what_is_still_needed_and_forgets_the_rest(self, steps, capsys):
        name, journal = steps
        code = main(['reconcile', '--import', name, '--older-than', '0', '--json'])

        assert code == 0
        assert json.loads(capsys.readouterr().out) == {
            'undone': 1, 'not_needed': 1, 'failed': 0, 'waiting': 0}
        assert sys.modules[name].RELEASED == ['lost'] and journal.pending() == {}

    def test_an_undo_that_fails_exits_one_and_stays_recorded(self, steps, capsys):
        name, journal = steps
        importlib.import_module(name).DOWN.append(True)

        assert main(['reconcile', '--import', name, '--older-than', '0']) == 1
        assert 'failed: 1' in capsys.readouterr().out
        assert list(journal.pending()) == ['a']

    def test_a_dry_run_runs_nothing(self, steps, capsys):
        name, journal = steps
        assert main(['reconcile', '--import', name, '--older-than', '0', '--dry-run']) == 0
        assert 'waiting: 2' in capsys.readouterr().out
        assert len(journal.pending()) == 2

    def test_a_module_that_does_not_import_is_a_usage_error(self, steps, capsys):
        assert main(['reconcile', '--import', 'no_such_module_here']) == 2
        assert 'no_such_module_here' in capsys.readouterr().err
