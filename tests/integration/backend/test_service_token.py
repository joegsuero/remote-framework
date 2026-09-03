"""Service token authentication, from the backend down to the wire.

What is pinned here is the part that only shows up in a running system: the
token is attached per request rather than frozen on the session, a rotated
file is what the next request carries, and a token for the wrong audience
never leaves the process.
"""
import pytest
import responses
from django.test import override_settings

from remote_framework.backends.auth import get_auth_class, get_auth_method
from remote_framework.backends.auth.exceptions import AuthError
from remote_framework.backends.http import HttpBackend
from remote_framework.exceptions import SecurityError
from tests.core.test_tokens import jwt_like
from tests.models import FakeProduct

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'
EMPTY_PAGE = {'count': 0, 'results': []}
AUDIENCE = 'catalog'


def rotating(audience=AUDIENCE, lifetime=3600):
    """A source whose token changes every time it is asked."""
    import time
    counter = {'n': 0}

    def fetch():
        counter['n'] += 1
        return jwt_like(aud=audience, exp=time.time() + lifetime,
                        sub=f'token-{counter["n"]}')

    return fetch


def build_backend(source=None, audience=AUDIENCE, **kwargs):
    config = {'source': source or rotating(), 'audience': audience}
    config.update(kwargs.pop('auth_config', {}))
    return HttpBackend(base_url=BASE_URL, auth_method='service_token',
                       auth_config=config, **kwargs)


def sent_token(call):
    return call.request.headers['Authorization'].removeprefix('Bearer ')


class TestTheRegistry:
    def test_the_method_resolves(self):
        assert get_auth_class('service_token').__name__ == 'ServiceTokenAuth'

    def test_it_needs_somewhere_to_get_a_token(self):
        with pytest.raises(AuthError, match='REMOTE_MODEL_TOKEN_FILE'):
            get_auth_method('service_token')

    def test_a_dotted_path_source_is_imported(self):
        auth = get_auth_method(
            'service_token', source='tests.core.test_tokens.jwt_like')

        assert auth.manager.source is not None

    def test_a_bad_dotted_path_says_so(self):
        with pytest.raises(AuthError, match='Could not import'):
            get_auth_method('service_token', source='nope.nothing.here')


class TestTheTokenTravels:
    @responses.activate
    def test_the_header_carries_it(self):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        backend = build_backend()

        backend.list(FakeProduct)

        assert sent_token(responses.calls[0]).count('.') == 2

    @responses.activate
    def test_it_is_not_frozen_on_the_session(self):
        # `_setup_session_headers` runs once. A rotating token put there is
        # the one this process presents for the rest of its life, and the
        # failure looks like the service rejecting a valid credential.
        backend = build_backend()

        assert 'Authorization' not in backend.session.headers

    @responses.activate
    def test_a_rotated_file_is_what_the_next_request_carries(self, tmp_path):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        path = tmp_path / 'token'
        path.write_text(jwt_like(aud=AUDIENCE, sub='first'))
        backend = HttpBackend(
            base_url=BASE_URL, auth_method='service_token',
            auth_config={'token_file': str(path), 'audience': AUDIENCE})

        backend.list(FakeProduct)
        path.write_text(jwt_like(aud=AUDIENCE, sub='second'))
        # A token with no `exp` never goes stale on its own, so the rotation
        # has to be what puts the new one on the wire.
        backend.auth.manager.invalidate()
        backend.list(FakeProduct)

        first, second = (sent_token(call) for call in responses.calls)
        assert first != second


class TestTheAudienceIsCheckedBeforeSending:
    @responses.activate
    def test_a_token_for_another_service_never_leaves(self):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        backend = build_backend(source=rotating(audience='billing'))

        with pytest.raises(SecurityError, match='minted for billing'):
            backend.list(FakeProduct)

        assert len(responses.calls) == 0

    @responses.activate
    def test_it_is_not_retried(self):
        # A security refusal is a decision, not a transient failure. Retrying
        # it would make the same wrong token leave three times.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        backend = build_backend(source=rotating(audience='billing'),
                                max_retries=3)

        with pytest.raises(SecurityError):
            backend.list(FakeProduct)

        assert len(responses.calls) == 0


class TestA401:
    @responses.activate
    def test_the_token_is_dropped_and_a_new_one_sent(self):
        # The callee saying "no" is more authoritative than any expiry claim
        # the token carried.
        responses.add(responses.GET, LIST_URL, json={'detail': 'nope'},
                      status=401)
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        backend = build_backend(max_retries=1)

        backend.list(FakeProduct)

        first, second = (sent_token(call) for call in responses.calls)
        assert first != second


class TestTheInternalProfile:
    def test_a_service_token_is_an_identity(self):
        with override_settings(REMOTE_MODEL_SECURITY_PROFILE='internal'):
            backend = build_backend()

        assert backend.security_profile.name == 'internal'


class TestSettings:
    @responses.activate
    def test_the_source_and_audience_come_from_settings(self, tmp_path):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        path = tmp_path / 'token'
        path.write_text(jwt_like(aud=AUDIENCE, sub='from-settings'))

        with override_settings(REMOTE_MODEL_AUTH_METHOD='service_token',
                               REMOTE_MODEL_TOKEN_FILE=str(path),
                               REMOTE_MODEL_TOKEN_AUDIENCE=AUDIENCE):
            backend = HttpBackend(base_url=BASE_URL)
            backend.list(FakeProduct)

        assert sent_token(responses.calls[0])

    def test_a_wrong_audience_in_settings_is_refused_at_request_time(
            self, tmp_path):
        path = tmp_path / 'token'
        path.write_text(jwt_like(aud='billing'))

        with override_settings(REMOTE_MODEL_AUTH_METHOD='service_token',
                               REMOTE_MODEL_TOKEN_FILE=str(path),
                               REMOTE_MODEL_TOKEN_AUDIENCE=AUDIENCE):
            backend = HttpBackend(base_url=BASE_URL)

            with pytest.raises(SecurityError):
                backend.list(FakeProduct)
