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
