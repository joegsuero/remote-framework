"""The auth method registry: what it builds, and what it refuses."""
import pytest

from remote_framework.backends import build_backend
from remote_framework.backends.auth import (
    AuthError,
    RetiredAuthMethod,
    get_auth_class,
    get_available_auth_methods,
)
from remote_framework.exceptions import ConfigurationError


class TestRetiredMethods:
    def test_session_is_no_longer_offered(self):
        assert 'session' not in get_available_auth_methods()

    def test_asking_for_session_says_it_was_removed_and_what_to_use(self):
        with pytest.raises(RetiredAuthMethod) as excinfo:
            get_auth_class('session')

        message = str(excinfo.value)
        assert 'removed' in message
        assert 'service_token' in message

    def test_the_refusal_is_still_an_auth_error(self):
        # Code that already catches AuthError around backend construction
        # keeps catching this.
        with pytest.raises(AuthError):
            get_auth_class('session')

    def test_building_a_backend_surfaces_it_unwrapped(self):
        # Wrapped as "Error initializing backend 'http': ..." it would read as
        # a mistake in the settings, which is not what happened.
        with pytest.raises(RetiredAuthMethod):
            build_backend('http', base_url='https://catalog.test/api',
                          auth_method='session')

    def test_it_is_a_configuration_error(self):
        assert issubclass(RetiredAuthMethod, ConfigurationError)

    def test_an_unknown_method_is_still_reported_as_unknown(self):
        with pytest.raises(AuthError) as excinfo:
            get_auth_class('magic')

        assert not isinstance(excinfo.value, RetiredAuthMethod)
        assert 'not available' in str(excinfo.value)
