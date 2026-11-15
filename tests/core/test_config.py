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
