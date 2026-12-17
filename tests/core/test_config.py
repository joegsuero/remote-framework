"""Per-service configuration: one section per destination, globals beneath."""
import pytest

from remote_framework.config import (
    SERVICE_KEYS,
    RemoteSettings,
    ServiceSettings,
    service_settings,
    setting_name,
)
from remote_framework.exceptions import ConfigurationError
from remote_framework.secret import EnvSecret


class TestKeys:
    def test_a_key_is_the_setting_without_its_prefix(self):
        assert setting_name('signing_key') == 'REMOTE_MODEL_SIGNING_KEY'
        assert setting_name('tls_ca_bundle') == 'REMOTE_MODEL_TLS_CA_BUNDLE'

    def test_url_and_profile_are_aliases(self):
        assert setting_name('url') == 'REMOTE_MODEL_BASE_URL'
        assert setting_name('profile') == 'REMOTE_MODEL_SECURITY_PROFILE'

    def test_every_key_but_the_aliases_names_a_known_setting(self):
        # A key that maps to no setting would be accepted and read by nothing.
        known = {name for name in dir(RemoteSettings) if name.isupper()}
        credentials_read_by_auth = {
            'REMOTE_MODEL_API_TOKEN', 'REMOTE_MODEL_BASIC_USERNAME',
            'REMOTE_MODEL_BASIC_PASSWORD', 'REMOTE_MODEL_JWT_SECRET_KEY',
            'REMOTE_MODEL_JWT_REFRESH_URL', 'REMOTE_MODEL_OAUTH_CLIENT_ID',
            'REMOTE_MODEL_OAUTH_CLIENT_SECRET', 'REMOTE_MODEL_OAUTH_TOKEN_URL',
            'REMOTE_MODEL_AUTH_CONFIG'}
        unread = sorted(setting_name(key) for key in SERVICE_KEYS
                        if setting_name(key) not in known | credentials_read_by_auth)

        assert unread == []

    def test_process_wide_settings_cannot_be_set_per_service(self):
        # The keys this process verifies inbound signatures with are not a
        # property of a destination.
        for key in ('signing_keys', 'signature_nonce_store', 'instrumentation',
                    'backend_cache_size', 'trust_identity_headers'):
            assert key not in SERVICE_KEYS


class TestPrecedence:
    def test_the_section_wins_over_the_globals(self):
        config = ServiceSettings('catalogo', {'url': 'https://catalogo/api'},
                                 base=RemoteSettings(REMOTE_MODEL_BASE_URL='https://g/api'))

        assert config.get_value('REMOTE_MODEL_BASE_URL') == 'https://catalogo/api'

    def test_what_the_section_does_not_say_comes_from_the_globals(self):
        config = ServiceSettings('catalogo', {'url': 'https://catalogo/api'},
                                 base=RemoteSettings(REMOTE_MODEL_TIMEOUT=7))

        assert config.get_value('REMOTE_MODEL_TIMEOUT') == 7
        assert config.overrides('REMOTE_MODEL_BASE_URL')
        assert not config.overrides('REMOTE_MODEL_TIMEOUT')

    def test_a_secret_reference_is_resolved_on_read_and_kept_raw(self, monkeypatch):
        monkeypatch.setenv('CATALOGO_KEY', 'k-1')
        ref = EnvSecret('CATALOGO_KEY')
        config = ServiceSettings('catalogo', {'signing_key': ref},
                                 base=RemoteSettings())

        assert config.get_value('REMOTE_MODEL_SIGNING_KEY') == 'k-1'
        # Raw, so the signer re-reads a rotated value.
        assert config.get_raw('REMOTE_MODEL_SIGNING_KEY') is ref


class TestRefusals:
    def test_a_misspelt_key_is_an_error_not_a_fallback_to_the_global(self):
        # Ignored, 'signing_kye' would leave the global key -- another pair of
        # services' key -- signing this service's requests.
        with pytest.raises(ConfigurationError, match="unknown key 'signing_kye'"):
            ServiceSettings('catalogo', {'signing_kye': 'x'}, base=RemoteSettings())

    def test_a_section_must_be_a_dict(self):
        with pytest.raises(ConfigurationError, match='must be a dict'):
            ServiceSettings('catalogo', 'https://catalogo/api', base=RemoteSettings())

    def test_a_service_with_no_section_is_an_error_not_the_globals(self):
        settings = RemoteSettings()
        settings.REMOTE_SERVICES = {'facturacion': {'url': 'https://f/api'}}

        with pytest.raises(ConfigurationError, match="No REMOTE_SERVICES entry for service 'catalogo'"):
            service_settings('catalogo', base=settings)

    def test_no_services_at_all_is_the_same_error(self):
        with pytest.raises(ConfigurationError, match='configured: none'):
            service_settings('catalogo', base=RemoteSettings())


class TestNothingLeaks:
    def test_the_repr_names_keys_never_values(self):
        config = ServiceSettings('catalogo', {'signing_key': 'top-secret'},
                                 base=RemoteSettings())

        assert 'top-secret' not in repr(config)
        assert 'remote_model_signing_key' in repr(config)

    def test_the_error_for_a_bad_key_does_not_echo_the_value(self):
        with pytest.raises(ConfigurationError) as excinfo:
            ServiceSettings('catalogo', {'signing_kye': 'top-secret'},
                            base=RemoteSettings())

        assert 'top-secret' not in str(excinfo.value)


class TestAMisspeltSettingIsRefused:
    """`RemoteSettings(**kwargs)` used to drop an unknown name in silence (H-01)."""

    def test_the_closest_real_name_is_suggested(self):
        from remote_framework.config import RemoteSettings
        with pytest.raises(ConfigurationError,
                           match='did you mean REMOTE_MODEL_SIGNING_KEY.*unsigned'):
            RemoteSettings(REMOTE_MODEL_SIGNNG_KEY='k')

    def test_a_setting_read_with_a_default_is_still_a_real_name(self):
        from remote_framework.config import RemoteSettings
        settings = RemoteSettings(REMOTE_MODEL_API_TOKEN='t')
        assert settings.get_value('REMOTE_MODEL_API_TOKEN') == 't'


@pytest.fixture
def without_django(monkeypatch):
    """A process with no Django settings, as a FastAPI or Flask service is."""
    from remote_framework import config
    monkeypatch.setattr(config, '_get_django_settings', lambda: None)
    monkeypatch.setattr(config, 'AGNOSTIC_SETTINGS', config.RemoteSettings())
    return config


class TestConfigure:
    def test_it_configures_a_process_without_django(self, without_django):
        from remote_framework import configure
        configure(REMOTE_MODEL_SECURITY_PROFILE='internal',
                  REMOTE_SERVICES={'catalogo': {'url': 'http://catalogo/api',
                                                'signing_key': 'k'}})
        config = without_django
        assert config.SETTINGS.get_value('REMOTE_MODEL_SECURITY_PROFILE') == 'internal'
        section = config.service_settings('catalogo')
        assert section.get_value('REMOTE_MODEL_SIGNING_KEY') == 'k'

    def test_a_bad_name_or_section_is_refused_at_startup_and_nothing_is_set(
            self, without_django):
        from remote_framework import configure
        with pytest.raises(ConfigurationError, match='REMOTE_MODEL_TIMEOUT'):
            configure(REMOTE_MODEL_TIMEUOT=5, REMOTE_MODEL_DEADLINE=3)
        with pytest.raises(ConfigurationError, match="unknown key 'signing_kye'"):
            configure(REMOTE_SERVICES={'catalogo': {'signing_kye': 'k'}})
        assert without_django.SETTINGS.get_value('REMOTE_MODEL_DEADLINE') is None

    def test_it_refuses_where_django_settings_would_shadow_it(self):
        from remote_framework import configure
        with pytest.raises(ConfigurationError, match='settings.py'):
            configure(REMOTE_MODEL_TIMEOUT=5)

    def test_it_reads_the_environment_and_the_arguments_win(self, without_django):
        from remote_framework import configure
        configure(from_env=True, REMOTE_MODEL_TIMEOUT=9, environ={
            'REMOTE_MODEL_TIMEOUT': '4',
            'REMOTE_MODEL_CIRCUIT_BREAKER': 'false',
            'REMOTE_MODEL_DEADLINE': '2.5',
            'REMOTE_SERVICES': '{"catalogo": {"url": "http://catalogo/api"}}',
            'UNRELATED': 'x'})
        get = without_django.SETTINGS.get_value
        assert (get('REMOTE_MODEL_TIMEOUT'), get('REMOTE_MODEL_CIRCUIT_BREAKER'),
                get('REMOTE_MODEL_DEADLINE')) == (9, False, 2.5)
        assert get('REMOTE_SERVICES') == {'catalogo': {'url': 'http://catalogo/api'}}

    def test_a_value_the_environment_cannot_mean_is_refused(self):
        from remote_framework.config import settings_from_env
        with pytest.raises(ConfigurationError, match='REMOTE_MODEL_PIN_ADDRESS'):
            settings_from_env({'REMOTE_MODEL_PIN_ADDRESS': 'perhaps'})

    def test_a_setting_that_defaults_to_none_reads_as_its_declared_type(self):
        # Declared t.Optional[bool]. Compared with bool as written, "false"
        # would be kept as the text "false", which is true: HTTPS required
        # where the environment turned it off.
        from remote_framework.config import settings_from_env
        found = settings_from_env({'REMOTE_MODEL_REQUIRE_HTTPS': 'false',
                                   'REMOTE_MODEL_DEADLINE': '2.5'})
        assert found == {'REMOTE_MODEL_REQUIRE_HTTPS': False, 'REMOTE_MODEL_DEADLINE': 2.5}


# --- SOURCES (ADR-033) -------------------------------------------------------

REMOTE_TOML = '''
REMOTE_MODEL_SECURITY_PROFILE = "internal"
REMOTE_MODEL_TIMEOUT = 4

[REMOTE_SERVICES.catalogo]
url = "https://catalogo.internal/api"
signing_key = { env = "CATALOGO_SIGNING_KEY" }

[REMOTE_SERVICES.pedidos]
url = "https://pedidos.internal/api"
signing_key = { file = "/run/secrets/pedidos" }
'''


def write(tmp_path, text, name='remote.toml'):
    path = tmp_path / name
    path.write_text(text, encoding='utf-8')
    return path


class TestFileSource:
    def test_a_remote_toml_holds_the_settings_at_its_top(self, tmp_path):
        from remote_framework.config import FileSource
        values = FileSource(write(tmp_path, REMOTE_TOML)).read()

        assert values['REMOTE_MODEL_SECURITY_PROFILE'] == 'internal'
        assert values['REMOTE_MODEL_TIMEOUT'] == 4
        assert values['REMOTE_SERVICES']['catalogo']['url'] == 'https://catalogo.internal/api'

    def test_a_pyproject_holds_them_under_its_own_table(self, tmp_path):
        from remote_framework.config import FileSource
        path = write(tmp_path, '[project]\nname = "x"\n\n[tool.remote_framework]\n'
                               'REMOTE_MODEL_TIMEOUT = 7\n', name='pyproject.toml')

        assert FileSource(path).read() == {'REMOTE_MODEL_TIMEOUT': 7}

    def test_a_pyproject_without_the_table_is_an_error_not_the_defaults(self, tmp_path):
        from remote_framework.config import FileSource
        path = write(tmp_path, '[project]\nname = "x"\n', name='pyproject.toml')

        with pytest.raises(ConfigurationError, match=r'\[tool.remote_framework\]'):
            FileSource(path).read()

    def test_a_missing_file_is_an_error_naming_where_it_looked(self, tmp_path):
        from remote_framework.config import FileSource
        with pytest.raises(ConfigurationError, match='no such file'):
            FileSource(tmp_path / 'remote.toml').read()

    def test_a_file_that_is_not_toml_is_an_error_naming_it(self, tmp_path):
        from remote_framework.config import FileSource
        path = write(tmp_path, 'REMOTE_MODEL_TIMEOUT = = 3\n')

        with pytest.raises(ConfigurationError, match='not valid TOML'):
            FileSource(path).read()

    def test_where_a_secret_goes_env_and_file_tables_are_references(self, tmp_path):
        from remote_framework.config import FileSource
        from remote_framework.secret import FileSecret
        services = FileSource(write(tmp_path, REMOTE_TOML)).read()['REMOTE_SERVICES']

        assert repr(services['catalogo']['signing_key']) == repr(
            EnvSecret('CATALOGO_SIGNING_KEY'))
        assert isinstance(services['pedidos']['signing_key'], FileSecret)

    def test_every_place_a_secret_goes_takes_a_reference(self, tmp_path):
        from remote_framework.config import FileSource
        from remote_framework.secret import is_ref
        values = FileSource(write(tmp_path, '''
            REMOTE_MODEL_SIGNING_KEY = { env = "A" }
            REMOTE_MODEL_REDIS_URL = { env = "REDIS_URL" }
            REMOTE_MODEL_SIGNING_KEYS = { billing = { env = "B" }, orders = "literal" }
            REMOTE_MODEL_AUTH_CONFIG = { token = { file = "/t" }, token_name = "Bearer" }
            ''')).read()

        assert is_ref(values['REMOTE_MODEL_SIGNING_KEY'])
        assert is_ref(values['REMOTE_MODEL_REDIS_URL'])
        assert is_ref(values['REMOTE_MODEL_SIGNING_KEYS']['billing'])
        assert values['REMOTE_MODEL_SIGNING_KEYS']['orders'] == 'literal'
        assert is_ref(values['REMOTE_MODEL_AUTH_CONFIG']['token'])
        assert values['REMOTE_MODEL_AUTH_CONFIG']['token_name'] == 'Bearer'

    def test_each_secret_of_a_rotating_key_takes_a_reference(self, tmp_path):
        from remote_framework.config import FileSource
        from remote_framework.secret import is_ref
        values = FileSource(write(tmp_path, '''
            REMOTE_MODEL_SIGNING_KEYS = { orders = [{ env = "NEW" }, "old-literal"] }
            ''')).read()
        orders = values['REMOTE_MODEL_SIGNING_KEYS']['orders']

        assert is_ref(orders[0])
        assert orders[1] == 'old-literal'

    def test_a_bad_reference_in_a_rotating_key_names_its_place(self, tmp_path):
        from remote_framework.config import FileSource
        path = write(tmp_path,
                     'REMOTE_MODEL_SIGNING_KEYS = { orders = ["new", { evn = "OLD" }] }\n')

        with pytest.raises(ConfigurationError, match=r"\['orders'\]\[1\]"):
            FileSource(path).read()

    def test_an_env_table_anywhere_else_stays_a_table(self, tmp_path):
        # A key id called 'env' is a key id, not a pointer to a variable: read
        # as one, the service would verify with the value of $literal-secret.
        from remote_framework.config import FileSource
        values = FileSource(write(tmp_path, '''
            REMOTE_MODEL_SIGNING_KEY_ID = { env = "KEY_ID" }
            REMOTE_MODEL_SIGNING_KEYS = { env = "literal-secret" }
            [REMOTE_SERVICES.env]
            url = "https://env.internal/api"
            ''')).read()

        # Nor is a setting that is no secret: its value is what was written.
        assert values['REMOTE_MODEL_SIGNING_KEY_ID'] == {'env': 'KEY_ID'}
        assert values['REMOTE_MODEL_SIGNING_KEYS'] == {'env': 'literal-secret'}
        assert values['REMOTE_SERVICES'] == {'env': {'url': 'https://env.internal/api'}}

    def test_a_table_that_is_not_a_reference_is_refused_without_its_value(self, tmp_path):
        from remote_framework.config import FileSource
        path = write(tmp_path, 'REMOTE_MODEL_SIGNING_KEY = { evn = "the-key-itself" }\n')

        with pytest.raises(ConfigurationError) as error:
            FileSource(path).read()
        assert "['evn']" in str(error.value)
        assert 'the-key-itself' not in str(error.value)

    def test_without_tomllib_or_tomli_the_error_says_what_to_install(
            self, tmp_path, monkeypatch):
        import sys

        from remote_framework.config import FileSource
        monkeypatch.setitem(sys.modules, 'tomllib', None)
        monkeypatch.setitem(sys.modules, 'tomli', None)

        with pytest.raises(ConfigurationError, match=r'remote-framework\[toml\]'):
            FileSource(write(tmp_path, REMOTE_TOML)).read()


class TestConfigureFromSources:
    def test_the_file_then_the_environment_then_the_arguments(self, without_django, tmp_path):
        from remote_framework import configure
        from remote_framework.config import FileSource
        configure(FileSource(write(tmp_path, REMOTE_TOML)), from_env=True,
                  environ={'REMOTE_MODEL_TIMEOUT': '9', 'REMOTE_MODEL_DEADLINE': '2'},
                  REMOTE_MODEL_DEADLINE=1.5)
        get = without_django.SETTINGS.get_value

        assert get('REMOTE_MODEL_SECURITY_PROFILE') == 'internal'
        assert get('REMOTE_MODEL_TIMEOUT') == 9
        assert get('REMOTE_MODEL_DEADLINE') == 1.5

    def test_each_value_remembers_where_it_came_from(self, without_django, tmp_path):
        from remote_framework import configure
        from remote_framework.config import FileSource
        path = write(tmp_path, REMOTE_TOML)
        configure(FileSource(path), from_env=True,
                  environ={'REMOTE_MODEL_TIMEOUT': '9'}, REMOTE_MODEL_DEADLINE=1.5)
        settings = without_django.SETTINGS

        assert settings.origin('REMOTE_MODEL_SECURITY_PROFILE') == str(path)
        assert settings.origin('REMOTE_MODEL_TIMEOUT') == 'environment'
        assert settings.origin('REMOTE_MODEL_DEADLINE') == 'configure()'
        assert settings.origin('REMOTE_MODEL_MAX_RETRIES') is None
        assert settings.sources() == [str(path), 'environment', 'configure()']

    def test_a_section_reports_the_origin_of_remote_services(self, without_django, tmp_path):
        from remote_framework import configure
        from remote_framework.config import FileSource
        path = write(tmp_path, REMOTE_TOML)
        configure(FileSource(path), REMOTE_MODEL_TIMEOUT=2)
        section = without_django.service_settings('catalogo')

        assert section.origin('REMOTE_MODEL_SIGNING_KEY') == str(path)
        assert section.origin('REMOTE_MODEL_TIMEOUT') == 'configure()'

    def test_two_services_from_one_file_never_sign_with_each_others_key(
            self, without_django, tmp_path, monkeypatch):
        from remote_framework import configure
        from remote_framework.config import FileSource
        monkeypatch.setenv('CATALOGO_SIGNING_KEY', 'catalogo-key')
        key = tmp_path / 'pedidos'
        key.write_text('pedidos-key', encoding='utf-8')
        configure(FileSource(write(tmp_path, REMOTE_TOML.replace(
            '/run/secrets/pedidos', key.as_posix()))))

        assert without_django.service_settings('catalogo').get_value(
            'REMOTE_MODEL_SIGNING_KEY') == 'catalogo-key'
        assert without_django.service_settings('pedidos').get_value(
            'REMOTE_MODEL_SIGNING_KEY') == 'pedidos-key'

    def test_a_bad_value_in_a_later_source_sets_nothing_from_any(self, without_django, tmp_path):
        from remote_framework import configure
        from remote_framework.config import FileSource
        with pytest.raises(ConfigurationError, match='REMOTE_MODEL_TIMEOUT in the environment'):
            configure(FileSource(write(tmp_path, REMOTE_TOML)), from_env=True,
                      environ={'REMOTE_MODEL_TIMEOUT': 'soon'})
        assert without_django.SETTINGS.get_value('REMOTE_MODEL_SECURITY_PROFILE') == 'public'

    def test_a_misspelt_name_in_a_file_names_the_file(self, without_django, tmp_path):
        from remote_framework import configure
        from remote_framework.config import FileSource
        path = write(tmp_path, 'REMOTE_MODEL_SIGNNG_KEY = "k"\n')

        with pytest.raises(ConfigurationError) as error:
            configure(FileSource(path))
        assert str(path) in str(error.value)
        assert 'did you mean REMOTE_MODEL_SIGNING_KEY' in str(error.value)

    def test_a_bad_section_names_the_source_it_came_from(self, without_django):
        from remote_framework import configure
        with pytest.raises(ConfigurationError, match="environment: .*'signing_kye'"):
            configure(from_env=True, environ={
                'REMOTE_SERVICES': '{"catalogo": {"signing_kye": "k"}}'})

    def test_a_setting_is_replaced_whole_not_merged(self, without_django, tmp_path):
        from remote_framework import configure
        from remote_framework.config import FileSource
        configure(FileSource(write(tmp_path, REMOTE_TOML)), from_env=True, environ={
            'REMOTE_SERVICES': '{"inventario": {"url": "https://inventario/api"}}'})

        assert set(without_django.SETTINGS.get_value('REMOTE_SERVICES')) == {'inventario'}

    def test_a_source_of_ones_own_is_any_object_with_read(self, without_django):
        from remote_framework import configure
        from remote_framework.config import Source

        class Consul(Source):
            label = 'consul'

            def read(self):
                return {'REMOTE_MODEL_TIMEOUT': 3}

        configure(Consul())

        assert without_django.SETTINGS.get_value('REMOTE_MODEL_TIMEOUT') == 3
        assert without_django.SETTINGS.origin('REMOTE_MODEL_TIMEOUT') == 'consul'

    def test_a_source_that_does_not_return_a_dict_is_refused(self, without_django):
        from remote_framework import configure
        from remote_framework.config import Source

        class Broken(Source):
            label = 'broken'

            def read(self):
                return [('REMOTE_MODEL_TIMEOUT', 3)]

        with pytest.raises(ConfigurationError, match='broken: read'):
            configure(Broken())

    def test_a_dict_passed_by_position_is_a_type_error_not_a_source(self, without_django):
        from remote_framework import configure
        with pytest.raises(TypeError, match='keyword arguments'):
            configure({'REMOTE_MODEL_TIMEOUT': 3})

    def test_a_mapping_source_takes_only_the_librarys_settings(self):
        from remote_framework.config import MappingSource
        source = MappingSource({'REMOTE_MODEL_TIMEOUT': 3, 'SECRET_KEY': 'flask',
                                'REMOTE_SERVICES': {}}, label='Flask app.config')

        assert source.read() == {'REMOTE_MODEL_TIMEOUT': 3, 'REMOTE_SERVICES': {}}
        assert repr(source) == '<MappingSource Flask app.config>'

    def test_under_django_a_value_comes_from_its_settings(self, settings):
        from remote_framework.config import SETTINGS
        settings.REMOTE_MODEL_TIMEOUT = 8

        assert SETTINGS.origin('REMOTE_MODEL_TIMEOUT') == 'Django settings'
        assert SETTINGS.sources()[0] == 'Django settings'


SERVICES_TOML = """
[REMOTE_SERVICES.catalogo]
url = "http://catalogo.staging/api"
signing_key = { env = "CATALOGO_KEY" }
timeout = 3

[REMOTE_SERVICES.order-api]
url = "http://orders.staging/api"
"""


class TestOneDestinationFromTheEnvironment:
    """HALLAZGOS_PRODUCCION P-05: REMOTE_SERVICES from the environment
    replaced the whole dict, so moving one host meant repeating every key of
    every destination in each deployment."""

    def configure(self, tmp_path, environ):
        from remote_framework import configure
        from remote_framework.config import FileSource
        configure(FileSource(write(tmp_path, SERVICES_TOML)), from_env=True, environ=environ)

    def test_one_url_changes_and_everything_else_stays(self, tmp_path, without_django):
        self.configure(tmp_path, {'REMOTE_SERVICES__CATALOGO__URL': 'https://catalogo.prod/api'})

        services = without_django.SETTINGS.get_raw('REMOTE_SERVICES')
        assert services['catalogo']['url'] == 'https://catalogo.prod/api'
        assert services['catalogo']['timeout'] == 3
        assert services['catalogo']['signing_key'].name == 'CATALOGO_KEY'
        assert services['order-api']['url'] == 'http://orders.staging/api'

    def test_a_value_is_read_with_the_type_of_its_setting(self, tmp_path, without_django):
        self.configure(tmp_path, {'REMOTE_SERVICES__CATALOGO__TIMEOUT': '1.5',
                                  'REMOTE_SERVICES__CATALOGO__TLS_VERIFY': 'false'})

        section = without_django.SETTINGS.get_raw('REMOTE_SERVICES')['catalogo']
        assert section['timeout'] == 1.5 and section['tls_verify'] is False

    def test_a_dash_in_the_name_is_an_underscore_in_the_variable(self, tmp_path, without_django):
        self.configure(tmp_path, {'REMOTE_SERVICES__ORDER_API__URL': 'https://orders.prod/api'})

        assert without_django.SETTINGS.get_raw('REMOTE_SERVICES')['order-api']['url'] == \
            'https://orders.prod/api'

    def test_a_destination_that_is_not_there_is_refused(self, tmp_path, without_django):
        from remote_framework.exceptions import ConfigurationError
        with pytest.raises(ConfigurationError, match="'CATALGO' matches none.*catalogo"):
            self.configure(tmp_path, {'REMOTE_SERVICES__CATALGO__URL': 'https://x/api'})

    def test_a_misspelt_key_is_refused(self, tmp_path, without_django):
        from remote_framework.exceptions import ConfigurationError
        with pytest.raises(ConfigurationError, match='REMOTE_SERVICES__CATALOGO__SIGNING_KYE'):
            self.configure(tmp_path, {'REMOTE_SERVICES__CATALOGO__SIGNING_KYE': 'k'})

    def test_it_changes_a_whole_json_from_the_same_environment(self, without_django):
        from remote_framework import configure
        configure(from_env=True, environ={
            'REMOTE_SERVICES': '{"catalogo": {"url": "http://a/api", "timeout": 2}}',
            'REMOTE_SERVICES__CATALOGO__URL': 'http://b/api'})

        assert without_django.SETTINGS.get_raw('REMOTE_SERVICES') == {
            'catalogo': {'url': 'http://b/api', 'timeout': 2}}

    def test_it_changes_what_an_earlier_configure_set(self, without_django):
        from remote_framework import configure
        configure(REMOTE_SERVICES={'catalogo': {'url': 'http://a/api', 'timeout': 2}})
        configure(from_env=True, environ={'REMOTE_SERVICES__CATALOGO__URL': 'http://b/api'})

        assert without_django.SETTINGS.get_raw('REMOTE_SERVICES')['catalogo'] == {
            'url': 'http://b/api', 'timeout': 2}

    def test_the_doctor_names_both_sources(self, tmp_path, without_django):
        self.configure(tmp_path, {'REMOTE_SERVICES__CATALOGO__URL': 'https://catalogo.prod/api'})

        settings = without_django.AGNOSTIC_SETTINGS
        assert settings.origin('REMOTE_SERVICES').endswith('remote.toml + environment')
        assert settings.sources()[-1] == 'environment'
        assert len(settings.sources()) == 2

    def test_nothing_is_set_when_one_variable_is_wrong(self, tmp_path, without_django):
        from remote_framework.exceptions import ConfigurationError
        with pytest.raises(ConfigurationError):
            self.configure(tmp_path, {'REMOTE_SERVICES__CATALOGO__URL': 'https://x/api',
                                      'REMOTE_SERVICES__NOPE__URL': 'https://y/api'})
        assert without_django.SETTINGS.get_raw('REMOTE_SERVICES') is None


class TestLoadSettingsIntoDjango:
    """HALLAZGOS_PRODUCCION P-04: configure() refuses under Django, so the TOML
    had to be read by hand and copied into settings.py."""

    def test_the_file_lands_in_the_namespace(self, tmp_path):
        from remote_framework.django import load_settings
        namespace = {'DEBUG': False}
        path = write(tmp_path, 'REMOTE_MODEL_SECURITY_PROFILE = "internal"\n' + SERVICES_TOML)

        set_ = load_settings(path, namespace)

        assert namespace['REMOTE_MODEL_SECURITY_PROFILE'] == 'internal'
        assert namespace['REMOTE_SERVICES']['catalogo']['timeout'] == 3
        assert namespace['DEBUG'] is False and set(set_) == {
            'REMOTE_MODEL_SECURITY_PROFILE', 'REMOTE_SERVICES'}

    def test_files_layer_and_the_environment_comes_last(self, tmp_path):
        from remote_framework.django import load_settings
        base = write(tmp_path, SERVICES_TOML)
        prod = write(tmp_path, 'REMOTE_MODEL_TIMEOUT = 4\n', name='prod.toml')
        namespace: dict = {}

        load_settings([base, prod], namespace, from_env=True, environ={
            'REMOTE_MODEL_TIMEOUT': '2', 'REMOTE_SERVICES__CATALOGO__URL': 'https://c.prod/api'})

        assert namespace['REMOTE_MODEL_TIMEOUT'] == 2.0
        assert namespace['REMOTE_SERVICES']['catalogo']['url'] == 'https://c.prod/api'
        assert namespace['REMOTE_SERVICES']['order-api']['url'] == 'http://orders.staging/api'

    def test_the_environment_alone_changes_services_written_above_the_call(self):
        from remote_framework.django import load_settings
        namespace = {'REMOTE_SERVICES': {'catalogo': {'url': 'http://a/api', 'timeout': 2}}}

        load_settings([], namespace, from_env=True,
                      environ={'REMOTE_SERVICES__CATALOGO__URL': 'http://b/api'})

        assert namespace['REMOTE_SERVICES'] == {'catalogo': {'url': 'http://b/api',
                                                             'timeout': 2}}

    def test_a_misspelt_name_stops_settings_from_loading_and_sets_nothing(self, tmp_path):
        from remote_framework.django import load_settings
        from remote_framework.exceptions import ConfigurationError
        namespace: dict = {}
        path = write(tmp_path, 'REMOTE_MODEL_SECURITY_PROFILE = "internal"\n'
                               'REMOTE_MODEL_TIMEUOT = 3\n')

        with pytest.raises(ConfigurationError, match='REMOTE_MODEL_TIMEUOT'):
            load_settings(path, namespace)
        assert namespace == {}

    def test_it_works_with_django_settings_configured(self, tmp_path):
        # This test process has them, as settings.py imported by Django would not
        # yet: the call must not care either way.
        from remote_framework.django import load_settings
        namespace: dict = {}
        load_settings(write(tmp_path, 'REMOTE_MODEL_TIMEOUT = 4\n'), namespace)
        assert namespace == {'REMOTE_MODEL_TIMEOUT': 4}
