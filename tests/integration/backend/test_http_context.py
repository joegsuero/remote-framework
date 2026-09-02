"""The request context as it reaches the wire, and the backends it selects.

`tests/core/test_context.py` covers the context object. What matters here is
that it binds: identity travels as headers, and a context that overrides
backend configuration gets its own backend instead of borrowing the tenant
next door's.
"""
import pytest
import responses
from django.test import override_settings
from requests.exceptions import ConnectionError as RequestsConnectionError

from remote_framework.backends.http import HttpBackend
from remote_framework.context import (
    CORRELATION_HEADER,
    TENANT_HEADER,
    USER_HEADER,
    request_context,
)
from remote_framework.resilience import NullCircuitBreaker
from tests.models import FakeProduct

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'
EMPTY_PAGE = {'count': 0, 'results': []}


def build_backend(**kwargs):
    kwargs.setdefault('base_url', BASE_URL)
    kwargs.setdefault('max_retries', 1)
    kwargs.setdefault('circuit_breaker', NullCircuitBreaker())
    backend = HttpBackend(**kwargs)
    backend.retry_backoff = 0
    return backend


@pytest.fixture
def backend():
    return build_backend()


def sent_headers(index=0):
    return responses.calls[index].request.headers


class TestIdentityTravels:
    @responses.activate
    def test_tenant_user_and_correlation_go_on_the_wire(self, backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with request_context(tenant='acme', user_id='7',
                             correlation_id='abc123'):
            backend.list(FakeProduct)

        headers = sent_headers()
        assert headers[TENANT_HEADER] == 'acme'
        assert headers[USER_HEADER] == '7'
        assert headers[CORRELATION_HEADER] == 'abc123'

    @responses.activate
    def test_nothing_is_sent_without_a_context(self, backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        for header in (TENANT_HEADER, USER_HEADER, CORRELATION_HEADER):
            assert header not in sent_headers()

    @responses.activate
    def test_extra_headers_travel_too(self, backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with request_context(headers={'X-Region': 'eu-west-1'}):
            backend.list(FakeProduct)

        assert sent_headers()['X-Region'] == 'eu-west-1'

    @responses.activate
    def test_a_header_the_caller_passed_wins(self, backend):
        # The call site is more specific than the ambient context.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with request_context(tenant='acme'):
            backend.request('GET', 'products/',
                            headers={TENANT_HEADER: 'explicit'})

        assert sent_headers()[TENANT_HEADER] == 'explicit'

    @responses.activate
    @override_settings(REMOTE_MODEL_PROPAGATE_CONTEXT=False)
    def test_propagation_can_be_switched_off(self):
        backend = build_backend()
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with request_context(tenant='acme'):
            backend.list(FakeProduct)

        assert TENANT_HEADER not in sent_headers()

    @responses.activate
    def test_it_does_not_leak_into_later_requests(self, backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with request_context(tenant='acme'):
            backend.list(FakeProduct)
        backend.list(FakeProduct)

        assert TENANT_HEADER in sent_headers(0)
        assert TENANT_HEADER not in sent_headers(1)

    @responses.activate
    def test_every_retry_carries_it(self, backend):
        # A retry is the same logical request; losing the correlation id on the
        # attempt that succeeds is how a trace goes missing.
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with request_context(correlation_id='abc123'):
            backend.list(FakeProduct)

        assert [call.request.headers[CORRELATION_HEADER]
                for call in responses.calls] == ['abc123', 'abc123']

    @responses.activate
    def test_writes_carry_it_too(self, backend):
        responses.add(responses.POST, LIST_URL, json={'id': 1, 'name': 'x'},
                      status=201)

        with request_context(tenant='acme'):
            backend.create(FakeProduct, {'name': 'x'})

        assert sent_headers()[TENANT_HEADER] == 'acme'


class TestBackendsAreKeyedByContext:
    """One tenant's credentials must not go out on another tenant's request."""

    def setup_method(self):
        FakeProduct.objects.reset_backend()

    def teardown_method(self):
        FakeProduct.objects.reset_backend()

    def test_no_overrides_means_the_same_backend_as_before(self):
        first = FakeProduct.objects.get_backend()
        second = FakeProduct.objects.get_backend()

        assert first is second

    def test_identity_alone_does_not_build_a_new_backend(self):
        # A tenant that only rides along as a header needs no connection pool
        # of its own.
        plain = FakeProduct.objects.get_backend()

        with request_context(tenant='acme'):
            assert FakeProduct.objects.get_backend() is plain

    def test_a_base_url_override_gets_its_own_backend(self):
        plain = FakeProduct.objects.get_backend()

        with request_context(backend={'base_url': 'http://acme.testserver/api/'}):
            scoped = FakeProduct.objects.get_backend()

        assert scoped is not plain
        assert scoped.base_url == 'http://acme.testserver/api/'

    def test_two_tenants_do_not_share_a_backend(self):
        with request_context(backend={'base_url': 'http://a.testserver/api/'}):
            first = FakeProduct.objects.get_backend()
        with request_context(backend={'base_url': 'http://b.testserver/api/'}):
            second = FakeProduct.objects.get_backend()

        assert first is not second
        assert first.base_url != second.base_url

    def test_the_same_tenant_reuses_its_backend(self):
        overrides = {'base_url': 'http://a.testserver/api/'}

        with request_context(backend=overrides):
            first = FakeProduct.objects.get_backend()
        with request_context(backend=overrides):
            second = FakeProduct.objects.get_backend()

        assert first is second

    def test_the_plain_backend_survives_a_scoped_one(self):
        plain = FakeProduct.objects.get_backend()

        with request_context(backend={'base_url': 'http://a.testserver/api/'}):
            FakeProduct.objects.get_backend()

        assert FakeProduct.objects.get_backend() is plain

    def test_an_override_beats_the_model_attribute(self):
        with request_context(backend={'timeout': 99}):
            assert FakeProduct.objects.get_backend().timeout == 99

    @override_settings(REMOTE_MODEL_BACKEND_CACHE_SIZE=2)
    def test_the_cache_is_bounded(self):
        # Each backend owns a connection pool, so an unbounded cache is a
        # resource leak dressed as a speed-up.
        backends = []
        for index in range(4):
            with request_context(
                    backend={'base_url': f'http://t{index}.testserver/api/'}):
                backends.append(FakeProduct.objects.get_backend())

        assert len(FakeProduct.objects._backends) == 2

    @override_settings(REMOTE_MODEL_BACKEND_CACHE_SIZE=2)
    def test_eviction_is_least_recently_used(self):
        first_overrides = {'base_url': 'http://t0.testserver/api/'}
        with request_context(backend=first_overrides):
            first = FakeProduct.objects.get_backend()
        with request_context(backend={'base_url': 'http://t1.testserver/api/'}):
            FakeProduct.objects.get_backend()
        with request_context(backend=first_overrides):
            FakeProduct.objects.get_backend()      # refreshes t0
        with request_context(backend={'base_url': 'http://t2.testserver/api/'}):
            FakeProduct.objects.get_backend()      # evicts t1, not t0

        with request_context(backend=first_overrides):
            assert FakeProduct.objects.get_backend() is first

    def test_reset_drops_everything(self):
        with request_context(backend={'base_url': 'http://a.testserver/api/'}):
            FakeProduct.objects.get_backend()

        FakeProduct.objects.reset_backend()

        assert FakeProduct.objects._backends == {}


class TestEndToEnd:
    """From ``Model.objects`` down, with nothing injected."""

    def setup_method(self):
        FakeProduct.objects.reset_backend()

    def teardown_method(self):
        FakeProduct.objects.reset_backend()

    @responses.activate
    def test_a_query_carries_the_context(self):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with request_context(tenant='acme', correlation_id='abc123'):
            list(FakeProduct.objects.all())

        assert sent_headers()[TENANT_HEADER] == 'acme'
        assert sent_headers()[CORRELATION_HEADER] == 'abc123'

    @responses.activate
    def test_a_tenant_override_changes_where_the_query_goes(self):
        responses.add(responses.GET, 'http://acme.testserver/api/products/',
                      json=EMPTY_PAGE)

        with request_context(
                tenant='acme',
                backend={'base_url': 'http://acme.testserver/api/'}):
            list(FakeProduct.objects.all())

        assert responses.calls[0].request.url.startswith(
            'http://acme.testserver/api/products/')
