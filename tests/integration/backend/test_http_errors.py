"""The typed exceptions, raised from real HTTP responses.

`tests/core/test_exceptions.py` covers the hierarchy in isolation. This checks
that the right one actually comes out of the backend, and that the body a
caller receives has been redacted on the way.
"""
import pytest
import responses
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ReadTimeout

from remote_framework.backends.http import HttpBackend
from remote_framework.exceptions import (
    RemoteAPIError,
    RemoteAuthenticationError,
    RemoteConflict,
    RemoteConnectionError,
    RemoteNotFound,
    RemotePermissionDenied,
    RemoteRateLimited,
    RemoteServerError,
    RemoteTimeout,
    RemoteUnavailable,
    RemoteValidationError,
)
from tests.models import FakeProduct

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'


def build_backend(**kwargs):
    kwargs.setdefault('base_url', BASE_URL)
    kwargs.setdefault('max_retries', 0)
    backend = HttpBackend(**kwargs)
    backend.retry_backoff = 0
    return backend


class TestStatusToException:
    @pytest.mark.parametrize('status,expected', [
        (400, RemoteValidationError),
        (422, RemoteValidationError),
        (401, RemoteAuthenticationError),
        (403, RemotePermissionDenied),
        (404, RemoteNotFound),
        (409, RemoteConflict),
        (429, RemoteRateLimited),
        (500, RemoteServerError),
        (503, RemoteUnavailable),
    ])
    @responses.activate
    def test_the_backend_raises_the_specific_type(self, status, expected):
        responses.add(responses.GET, LIST_URL,
                      json={'detail': 'nope'}, status=status)

        with pytest.raises(expected):
            build_backend().list(FakeProduct)

    @responses.activate
    def test_an_unmapped_status_is_still_a_remote_api_error(self):
        responses.add(responses.GET, LIST_URL, json={}, status=418)

        with pytest.raises(RemoteAPIError):
            build_backend().list(FakeProduct)

    @responses.activate
    def test_the_status_code_survives_on_the_exception(self):
        responses.add(responses.GET, LIST_URL, json={}, status=404)

        with pytest.raises(RemoteNotFound) as exc_info:
            build_backend().list(FakeProduct)

        assert exc_info.value.status_code == 404


class TestValidationErrorReachesTheDeveloper:
    @responses.activate
    def test_a_drf_400_arrives_with_per_field_detail(self):
        responses.add(responses.POST, LIST_URL, status=400, json={
            'price': ['Ensure this value is greater than or equal to 0.'],
            'name': ['This field may not be blank.'],
        })

        with pytest.raises(RemoteValidationError) as exc_info:
            build_backend().create(FakeProduct, data={'price': -1, 'name': ''})

        error = exc_info.value
        assert set(error.error_dict) == {'price', 'name'}
        assert 'This field may not be blank.' in error.messages

    @responses.activate
    def test_it_is_not_reported_as_a_connection_failure(self):
        # This is the regression: a 400 with field errors used to reach the
        # caller as "failed to connect".
        responses.add(responses.POST, LIST_URL,
                      json={'price': ['Too low.']}, status=400)

        with pytest.raises(RemoteValidationError):
            build_backend().create(FakeProduct, data={'price': -1})


class TestRateLimiting:
    @responses.activate
    def test_retry_after_is_read_from_the_header(self):
        responses.add(responses.GET, LIST_URL, json={}, status=429,
                      headers={'Retry-After': '42'})

        with pytest.raises(RemoteRateLimited) as exc_info:
            build_backend().list(FakeProduct)

        assert exc_info.value.retry_after == 42.0

    @responses.activate
    def test_and_from_a_503(self):
        responses.add(responses.GET, LIST_URL, json={}, status=503,
                      headers={'Retry-After': '42'})

        with pytest.raises(RemoteUnavailable) as exc_info:
            build_backend().list(FakeProduct)

        assert exc_info.value.retry_after == 42.0

    @pytest.mark.parametrize('sent', ['inf', 'nan', '1e999'])
    @responses.activate
    def test_one_that_never_ends_is_ignored(self, sent):
        responses.add(responses.GET, LIST_URL, json={}, status=429,
                      headers={'Retry-After': sent})

        with pytest.raises(RemoteRateLimited) as exc_info:
            build_backend().list(FakeProduct)

        assert exc_info.value.retry_after is None

    @responses.activate
    def test_a_missing_header_leaves_retry_after_unset(self):
        responses.add(responses.GET, LIST_URL, json={}, status=429)

        with pytest.raises(RemoteRateLimited) as exc_info:
            build_backend().list(FakeProduct)

        assert exc_info.value.retry_after is None

    @responses.activate
    def test_an_http_date_header_is_ignored_rather_than_guessed(self):
        # Reading it would require the two clocks to agree, which cannot be
        # checked from here.
        responses.add(responses.GET, LIST_URL, json={}, status=429,
                      headers={'Retry-After': 'Wed, 21 Oct 2026 07:28:00 GMT'})

        with pytest.raises(RemoteRateLimited) as exc_info:
            build_backend().list(FakeProduct)

        assert exc_info.value.retry_after is None


class TestTransportFailures:
    @responses.activate
    def test_a_timeout_raises_remote_timeout(self):
        responses.add(responses.GET, LIST_URL, body=ReadTimeout())

        with pytest.raises(RemoteTimeout):
            build_backend().list(FakeProduct)

    @responses.activate
    def test_a_refused_connection_is_not_a_timeout(self):
        # A refused connection proves nothing happened server-side; a timeout
        # does not. Keeping them apart is the whole point.
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())

        with pytest.raises(RemoteConnectionError) as exc_info:
            build_backend().list(FakeProduct)

        assert not isinstance(exc_info.value, RemoteTimeout)


class TestBodyRedaction:
    @responses.activate
    def test_sensitive_values_are_masked_in_the_kept_body(self):
        responses.add(responses.POST, LIST_URL, status=400, json={
            'name': ['This field may not be blank.'],
            'api_token': 'sk-live-abcdef123456',
        })

        with pytest.raises(RemoteValidationError) as exc_info:
            build_backend().create(FakeProduct, data={})

        body = exc_info.value.response_data
        assert body['api_token'] == '***'
        # The useful part survives: redaction keys on the field name, not on
        # the value, so validation messages stay readable.
        assert body['name'] == ['This field may not be blank.']

    @responses.activate
    def test_nested_sensitive_values_are_masked_too(self):
        responses.add(responses.POST, LIST_URL, status=400, json={
            'context': {'password': 'hunter2', 'attempt': 3},
        })

        with pytest.raises(RemoteValidationError) as exc_info:
            build_backend().create(FakeProduct, data={})

        assert exc_info.value.response_data['context'] == {
            'password': '***', 'attempt': 3}
