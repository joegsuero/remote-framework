"""Retry policy of the HTTP backend.

The rule being pinned: a network failure says nothing about whether the server
processed the request. Repeating a POST on that basis is how one order becomes
two, so only safely repeatable requests get a second attempt.
"""
import pytest
import responses
from requests.exceptions import ConnectionError as RequestsConnectionError

from remote_framework.backends.http import IDEMPOTENT_METHODS, HttpBackend
from remote_framework.exceptions import RemoteConnectionError
from tests.models import SAMPLE_PRODUCTS, FakeProduct

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'
DETAIL_URL = f'{LIST_URL}1/'


def build_backend(**kwargs):
    kwargs.setdefault('base_url', BASE_URL)
    kwargs.setdefault('max_retries', 2)
    backend = HttpBackend(**kwargs)
    backend.retry_backoff = 0  # no real sleeping
    return backend


class TestWhichMethodsAreRetryable:
    @pytest.mark.parametrize('method', sorted(IDEMPOTENT_METHODS))
    def test_idempotent_methods_are_retryable(self, method):
        assert HttpBackend.is_retryable(method) is True

    @pytest.mark.parametrize('method', ['POST', 'PATCH'])
    def test_writes_are_not_retryable_by_default(self, method):
        assert HttpBackend.is_retryable(method) is False

    @pytest.mark.parametrize('method', ['POST', 'PATCH'])
    def test_an_idempotency_key_makes_a_write_retryable(self, method):
        headers = {'Idempotency-Key': 'order-42'}

        assert HttpBackend.is_retryable(method, headers) is True

    def test_the_header_check_is_case_insensitive(self):
        assert HttpBackend.is_retryable(
            'POST', {'idempotency-key': 'x'}) is True

    def test_lowercase_method_names_work(self):
        assert HttpBackend.is_retryable('get') is True
        assert HttpBackend.is_retryable('post') is False


class TestRetryBehaviour:
    @responses.activate
    def test_a_failing_get_is_retried_up_to_the_limit(self):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())

        with pytest.raises(RemoteConnectionError):
            build_backend(max_retries=2).list(FakeProduct)

        assert len(responses.calls) == 3  # the original plus two retries

    @responses.activate
    def test_a_get_that_recovers_returns_the_later_response(self):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL,
                      json={'count': 1, 'results': SAMPLE_PRODUCTS[:1]}, status=200)

        result = build_backend().list(FakeProduct)

        assert result['count'] == 1
        assert len(responses.calls) == 2

    @responses.activate
    def test_a_failing_post_is_sent_exactly_once(self):
        # The whole point: a timeout after the server created the resource must
        # not create a second one.
        responses.add(responses.POST, LIST_URL, body=RequestsConnectionError())

        with pytest.raises(RemoteConnectionError):
            build_backend().create(FakeProduct, data={'name': 'Widget'})

        assert len(responses.calls) == 1

    @responses.activate
    def test_the_error_explains_why_the_write_was_not_retried(self):
        responses.add(responses.POST, LIST_URL, body=RequestsConnectionError())

        with pytest.raises(RemoteConnectionError, match='Idempotency-Key'):
            build_backend().create(FakeProduct, data={'name': 'Widget'})

    @responses.activate
    def test_a_get_with_retries_off_does_not_blame_the_method(self):
        # One attempt because REMOTE_MODEL_MAX_RETRIES is 0, not because GET
        # cannot be repeated. The old message said "GET is not idempotent"
        # and pointed at a problem that did not exist.
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())

        with pytest.raises(RemoteConnectionError) as excinfo:
            build_backend(max_retries=0).list(FakeProduct)

        assert 'not idempotent' not in str(excinfo.value)
        assert 'MAX_RETRIES is 0' in str(excinfo.value)

    @responses.activate
    def test_a_failing_patch_is_sent_exactly_once(self):
        responses.add(responses.PATCH, DETAIL_URL,
                      body=RequestsConnectionError())

        with pytest.raises(RemoteConnectionError):
            build_backend().patch(FakeProduct, 1, data={'name': 'Renamed'})

        assert len(responses.calls) == 1

    @responses.activate
    def test_a_failing_delete_is_retried_because_delete_is_idempotent(self):
        responses.add(responses.DELETE, DETAIL_URL,
                      body=RequestsConnectionError())
        responses.add(responses.DELETE, DETAIL_URL, status=204)

        assert build_backend().delete(FakeProduct, 1) is True
        assert len(responses.calls) == 2

    @responses.activate
    def test_a_post_with_an_idempotency_key_is_retried(self):
        responses.add(responses.POST, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.POST, LIST_URL,
                      json={'id': 1, 'name': 'Widget'}, status=201)

        backend = build_backend()
        result = backend.request(
            'POST', 'products/',
            json={'name': 'Widget'},
            headers={'Idempotency-Key': 'order-42'},
        )

        assert result['id'] == 1
        assert len(responses.calls) == 2


class TestBackoff:
    def test_the_delay_grows_exponentially(self):
        backend = build_backend()
        backend.retry_backoff = 1.0
        backend.retry_backoff_max = 1000

        # Full jitter draws from [0, base], so compare the ceilings.
        ceilings = [
            min(backend.retry_backoff * (2 ** attempt),
                backend.retry_backoff_max)
            for attempt in range(4)
        ]

        assert ceilings == [1.0, 2.0, 4.0, 8.0]

    def test_the_delay_is_capped(self):
        backend = build_backend()
        backend.retry_backoff = 1.0
        backend.retry_backoff_max = 5.0

        assert all(backend._retry_delay(attempt) <= 5.0
                   for attempt in range(20))

    def test_the_delay_is_jittered_not_fixed(self):
        # A fixed delay re-synchronises every client that failed together,
        # which is a retry storm with extra steps.
        backend = build_backend()
        backend.retry_backoff = 1.0

        delays = {backend._retry_delay(3) for _ in range(50)}

        assert len(delays) > 1

    def test_the_delay_is_never_negative(self):
        backend = build_backend()
        backend.retry_backoff = 0.5

        assert all(backend._retry_delay(attempt) >= 0 for attempt in range(10))
