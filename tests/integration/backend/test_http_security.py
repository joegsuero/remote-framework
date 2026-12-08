"""Security behaviour of the HTTP backend, over a mocked transport.

Two things are pinned here that unit tests on ``URLValidator`` cannot reach:
the redirect chain, and what the backend refuses to build in the first place.
"""
import pytest
import responses
from django.test import override_settings

from remote_framework.backends.http import MAX_ERROR_BODY_CHARS, HttpBackend
from remote_framework.exceptions import RemoteAPIError, SecurityError
from tests.models import FakeProduct

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'
METADATA_URL = 'http://169.254.169.254/latest/meta-data/'


def build_backend(**kwargs):
    kwargs.setdefault('base_url', BASE_URL)
    return HttpBackend(**kwargs)


class TestIdentityRequirement:
    """The `internal` profile trades transport security for caller identity."""

    @override_settings(REMOTE_MODEL_SECURITY_PROFILE='internal',
                       REMOTE_MODEL_AUTH_METHOD='none')
    def test_internal_profile_refuses_anonymous_traffic(self):
        with pytest.raises(SecurityError, match='requires an authenticated identity'):
            build_backend()

    @override_settings(REMOTE_MODEL_SECURITY_PROFILE='internal',
                       REMOTE_MODEL_AUTH_METHOD='none')
    def test_the_error_points_at_dev_for_local_work(self):
        with pytest.raises(SecurityError, match="'dev' profile"):
            build_backend()

    @override_settings(REMOTE_MODEL_SECURITY_PROFILE='internal')
    def test_internal_profile_accepts_an_authenticated_backend(self):
        backend = build_backend(
            auth_method='token', auth_config={'token': 'abc123'})

        assert backend.security_profile.name == 'internal'

    @override_settings(REMOTE_MODEL_SECURITY_PROFILE='internal',
                       REMOTE_MODEL_AUTH_METHOD='none',
                       REMOTE_MODEL_SIGNING_KEY='k' * 32,
                       REMOTE_MODEL_SIGNING_KEY_ID='orders')
    def test_internal_profile_accepts_a_signing_backend(self):
        # A signature names its key and proves possession of it on this one
        # request; `serving.signed()` takes it as the caller's identity. Before,
        # a signed service could not start under `internal` without adding a
        # bearer token, the weaker credential, next to it.
        assert build_backend().signer is not None

    @override_settings(REMOTE_MODEL_SECURITY_PROFILE='internal',
                       REMOTE_MODEL_AUTH_METHOD='none')
    def test_the_error_names_signing_as_a_way_out(self):
        with pytest.raises(SecurityError, match='REMOTE_MODEL_SIGNING_KEY'):
            build_backend()

    @override_settings(REMOTE_MODEL_SECURITY_PROFILE='dev',
                       REMOTE_MODEL_AUTH_METHOD='none')
    def test_dev_profile_allows_anonymous_traffic(self):
        assert build_backend().security_profile.name == 'dev'


class TestRedirectRevalidation:
    """`requests` follows redirects on its own; nothing used to recheck them."""

    @responses.activate
    def test_a_redirect_to_the_metadata_service_is_blocked(self):
        responses.add(responses.GET, LIST_URL, status=302,
                      headers={'Location': METADATA_URL})
        responses.add(responses.GET, METADATA_URL,
                      json={'stolen': 'credentials'}, status=200)

        with pytest.raises(SecurityError, match='Blocked redirect'):
            build_backend().list(FakeProduct)

        # The point of the test: the second URL was never requested.
        assert len(responses.calls) == 1

    @responses.activate
    def test_a_redirect_to_a_safe_destination_is_followed(self):
        responses.add(responses.GET, LIST_URL, status=302,
                      headers={'Location': f'{BASE_URL}/v2/products/'})
        responses.add(responses.GET, f'{BASE_URL}/v2/products/',
                      json={'count': 1, 'results': [{'id': 1, 'name': 'Widget'}]},
                      status=200)

        result = build_backend().list(FakeProduct)

        assert result['count'] == 1
        assert len(responses.calls) == 2

    @responses.activate
    def test_a_303_turns_a_post_into_a_get_without_a_body(self):
        responses.add(responses.POST, LIST_URL, status=303,
                      headers={'Location': f'{BASE_URL}/products/9/'})
        responses.add(responses.GET, f'{BASE_URL}/products/9/',
                      json={'id': 9, 'name': 'Widget'}, status=200)

        build_backend().create(FakeProduct, data={'name': 'Widget'})

        assert responses.calls[1].request.method == 'GET'
        assert responses.calls[1].request.body is None

    @responses.activate
    def test_a_redirect_loop_stops_at_the_limit(self):
        responses.add(responses.GET, LIST_URL, status=302,
                      headers={'Location': LIST_URL})

        with pytest.raises(Exception, match='redirects'):
            build_backend(max_redirects=3).list(FakeProduct)

    @responses.activate
    def test_redirects_are_not_followed_by_requests_itself(self):
        # If `allow_redirects` leaked back to True, `responses` would resolve
        # the chain internally and record a single call.
        responses.add(responses.GET, LIST_URL, status=302,
                      headers={'Location': f'{BASE_URL}/v2/products/'})
        responses.add(responses.GET, f'{BASE_URL}/v2/products/',
                      json={'count': 0, 'results': []}, status=200)

        build_backend().list(FakeProduct)

        assert [call.response.status_code for call in responses.calls] == [302, 200]


class TestErrorBodyRedaction:
    """Error bodies land in logs and in Sentry. They get truncated first."""

    @responses.activate
    def test_a_long_error_body_is_truncated_in_the_message(self):
        secret_ridden_body = 'x' * 5000
        responses.add(responses.GET, LIST_URL,
                      body=secret_ridden_body, status=500)

        with pytest.raises(RemoteAPIError) as exc_info:
            build_backend().list(FakeProduct)

        message = str(exc_info.value)
        assert 'truncated' in message
        assert len(message) < MAX_ERROR_BODY_CHARS + 300
        assert secret_ridden_body not in message

    @responses.activate
    def test_a_short_error_body_is_kept_whole(self):
        responses.add(responses.GET, LIST_URL,
                      json={'detail': 'Not found'}, status=404)

        with pytest.raises(RemoteAPIError) as exc_info:
            build_backend().list(FakeProduct)

        assert 'Not found' in str(exc_info.value)

    @responses.activate
    def test_structured_validation_errors_stay_structured(self):
        # A DRF 400 is a dict of field -> messages. Flattening it to a string
        # is what made "a connection failure" out of "price must be positive".
        responses.add(responses.POST, LIST_URL,
                      json={'price': ['Must be a positive number.']}, status=400)

        with pytest.raises(RemoteAPIError) as exc_info:
            build_backend().create(FakeProduct, data={'price': -1})

        error = exc_info.value
        assert error.status_code == 400
        assert error.response_data == {'price': ['Must be a positive number.']}
