"""The middleware that makes a deadline survive the process boundary.

Client side, the backend sends what is left of its budget. This is the other
half: the receiving service adopts it, so its own outbound calls inherit the
remainder instead of starting a fresh thirty seconds.
"""
import pytest
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from remote_framework.context import CORRELATION_HEADER, current_context
from remote_framework.deadlines import current_deadline
from remote_framework.middleware import (
    RemoteContextMiddleware,
    RemoteDeadlineMiddleware,
)
from remote_framework.observability import TraceContext, current_trace

HEADER_META = 'HTTP_X_REQUEST_DEADLINE_MS'


@pytest.fixture
def rf():
    return RequestFactory()


def rf_get(**meta):
    return RequestFactory().get('/products/', **meta)


def run(request, seen=None):
    """Run the middleware, capturing the deadline in force inside the view."""
    seen = [] if seen is None else seen

    def view(_request):
        seen.append(current_deadline())
        return 'response'

    result = RemoteDeadlineMiddleware(view)(request)
    return result, seen


class TestWithoutConfiguration:
    def test_nothing_happens(self, rf):
        result, seen = run(rf.get('/products/'))

        assert result == 'response'
        assert seen == [None]

    def test_the_response_still_comes_back(self, rf):
        result, _ = run(rf.get('/products/', **{HEADER_META: '2000'}))

        assert result == 'response'


class TestAdoptingAnInboundBudget:
    def test_the_header_becomes_the_view_deadline(self, rf):
        _, seen = run(rf.get('/products/', **{HEADER_META: '2000'}))

        assert seen[0].remaining() == pytest.approx(2.0, abs=0.1)

    def test_junk_is_ignored_rather_than_rejected(self, rf):
        # A malformed header from an upstream service should not turn an
        # otherwise fine request into an error.
        result, seen = run(rf.get('/products/', **{HEADER_META: 'soon'}))

        assert result == 'response'
        assert seen == [None]

    @override_settings(REMOTE_MODEL_DEADLINE_HEADER='X-Budget-Ms')
    def test_the_header_name_is_configurable(self, rf):
        _, seen = run(rf.get('/products/', **{'HTTP_X_BUDGET_MS': '1500'}))

        assert seen[0].remaining() == pytest.approx(1.5, abs=0.1)

    def test_it_is_gone_once_the_response_is_returned(self, rf):
        run(rf.get('/products/', **{HEADER_META: '2000'}))

        assert current_deadline() is None


class TestTheLocalCeiling:
    @override_settings(REMOTE_MODEL_DEADLINE=10.0)
    def test_a_request_without_a_header_gets_the_local_budget(self, rf):
        _, seen = run(rf.get('/products/'))

        assert seen[0].remaining() == pytest.approx(10.0, abs=0.1)

    @override_settings(REMOTE_MODEL_DEADLINE=10.0)
    def test_a_tighter_caller_wins(self, rf):
        # An upstream service with 2 seconds left must not be waited on for 10.
        _, seen = run(rf.get('/products/', **{HEADER_META: '2000'}))

        assert seen[0].remaining() == pytest.approx(2.0, abs=0.1)

    @override_settings(REMOTE_MODEL_DEADLINE=10.0)
    def test_a_caller_cannot_inflate_the_local_budget(self, rf):
        # On an untrusted edge the header is a client-supplied number. Without
        # the ceiling, one request could pin a worker here for 15 minutes.
        _, seen = run(rf.get('/products/', **{HEADER_META: '900000'}))

        assert seen[0].remaining() == pytest.approx(10.0, abs=0.1)

    @override_settings(REMOTE_MODEL_DEADLINE=10.0)
    def test_an_already_spent_header_arrives_expired(self, rf):
        _, seen = run(rf.get('/products/', **{HEADER_META: '0'}))

        assert seen[0].expired


# --- RemoteContextMiddleware ------------------------------------------------

class FakeUser:
    is_authenticated = True

    def __init__(self, pk):
        self.pk = pk


class AnonymousUser:
    is_authenticated = False
    pk = None


def run_context(request, middleware_class=RemoteContextMiddleware):
    """Run the middleware, capturing the context in force inside the view."""
    seen = []

    def view(_request):
        seen.append(current_context())
        return HttpResponse('ok')

    response = middleware_class(view)(request)
    return response, seen[0]


class TestCorrelationId:
    def test_one_is_generated_when_the_caller_sent_none(self):
        _, context = run_context(rf_get())

        assert context.correlation_id

    def test_the_caller_s_id_is_adopted(self):
        # It is a log tag: forging one only confuses the forger's own traces.
        _, context = run_context(rf_get(HTTP_X_CORRELATION_ID='abc123'))

        assert context.correlation_id == 'abc123'

    def test_it_is_echoed_back_to_the_caller(self):
        response, context = run_context(rf_get())

        assert response[CORRELATION_HEADER] == context.correlation_id


class TestIdentityComesFromAuthentication:
    def test_the_authenticated_user_is_carried(self):
        request = rf_get()
        request.user = FakeUser(pk=7)

        _, context = run_context(request)

        assert context.user_id == '7'

    def test_an_anonymous_user_carries_nothing(self):
        request = rf_get()
        request.user = AnonymousUser()

        _, context = run_context(request)

        assert context.user_id is None

    def test_the_tenant_is_read_off_the_request(self):
        request = rf_get()
        request.tenant = 'acme'

        _, context = run_context(request)

        assert context.tenant == 'acme'


class TestIdentityHeadersAreNotBelieved:
    """The deliberate asymmetry with the deadline header.

    A caller can only shorten its own budget, so adopting a deadline is safe.
    ``X-User-Id: 1`` is an impersonation primitive for any service that takes
    it at face value.
    """

    def test_an_inbound_user_header_is_ignored_by_default(self):
        _, context = run_context(rf_get(HTTP_X_USER_ID='1'))

        assert context.user_id is None

    def test_an_inbound_tenant_header_is_ignored_by_default(self):
        _, context = run_context(rf_get(HTTP_X_TENANT_ID='victim-corp'))

        assert context.tenant is None

    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=True)
    def test_they_are_believed_once_explicitly_trusted(self):
        # Correct exactly when a gateway strips and re-sets them.
        _, context = run_context(
            rf_get(HTTP_X_USER_ID='7', HTTP_X_TENANT_ID='acme'))

        assert context.user_id == '7'
        assert context.tenant == 'acme'

    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=True)
    def test_a_real_authenticated_user_still_wins(self):
        request = rf_get(HTTP_X_USER_ID='1')
        request.user = FakeUser(pk=7)

        _, context = run_context(request)

        assert context.user_id == '7'


class TestScoping:
    def test_the_context_is_gone_once_the_response_is_returned(self):
        run_context(rf_get())

        assert current_context().user_id is None
        assert current_context().correlation_id is None

    def test_backend_overrides_come_from_the_hook(self):
        class PerTenant(RemoteContextMiddleware):
            def get_tenant(self, request):
                return 'acme'

            def get_backend_overrides(self, request):
                return {'base_url': 'https://acme.internal/api/'}

        _, context = run_context(rf_get(), PerTenant)

        assert dict(context.backend) == {'base_url': 'https://acme.internal/api/'}
        assert context.backend_key()


def run_trace(request):
    """Run the context middleware, capturing the trace in force in the view."""
    seen = []

    def view(_request):
        seen.append(current_trace())
        return HttpResponse('ok')

    RemoteContextMiddleware(view)(request)
    return seen[0]


class TestTheInboundTrace:
    """A service that starts its own trace is a service you cannot follow."""

    def test_it_is_adopted(self):
        inbound = TraceContext.start()

        seen = run_trace(rf_get(HTTP_TRACEPARENT=inbound.to_header()))

        assert seen == inbound

    def test_tracestate_comes_along(self):
        inbound = TraceContext.start()

        seen = run_trace(rf_get(HTTP_TRACEPARENT=inbound.to_header(),
                                HTTP_TRACESTATE='vendor=opaque'))

        assert seen.state == 'vendor=opaque'

    def test_no_header_means_no_trace_yet(self):
        # The span opened by the first outbound request starts one. Minting a
        # trace id here would produce one per request even for requests that
        # never call anything.
        assert run_trace(rf_get()) is None

    def test_a_broken_header_costs_a_trace_not_a_request(self):
        response = RemoteContextMiddleware(
            lambda request: HttpResponse('ok'))(
                rf_get(HTTP_TRACEPARENT='garbage'))

        assert response.status_code == 200

    def test_it_does_not_outlive_the_request(self):
        inbound = TraceContext.start()

        run_trace(rf_get(HTTP_TRACEPARENT=inbound.to_header()))

        assert current_trace() is None


# --- another service's errors on a view ---------------------------------------------

class TestRemoteErrorMiddleware:
    @pytest.mark.parametrize('raised, status', [
        (lambda e: e.RemoteValidationError('no', 400, {'cantidad': ['solo 2']}), 400),
        (lambda e: e.RemoteNotFound('gone', 404), 404),
        (lambda e: e.RemoteConflict('taken', 409), 409),
        (lambda e: e.RemoteConnectionError('refused'), 503),
        (lambda e: e.RemoteTimeout('slow'), 504),
        (lambda e: e.RemoteRateLimited('too many', 429, retry_after=2), 503),
        (lambda e: e.RemoteAuthenticationError('bad key', 401), 502),
    ])
    def test_it_is_answered_by_whose_fault_it_is(self, rf, raised, status):
        import json

        from remote_framework import exceptions
        from remote_framework.middleware import RemoteErrorMiddleware
        middleware = RemoteErrorMiddleware(lambda request: HttpResponse())

        response = middleware.process_exception(rf.get('/escaparate'), raised(exceptions))

        assert response.status_code == status
        assert (response.get('X-Remote-Dependency') == 'failed') == (status >= 500)
        if status == 400:
            assert json.loads(response.content) == {'detail': {'cantidad': ['solo 2']}}

    def test_any_other_error_is_left_to_django(self, rf):
        from remote_framework.middleware import RemoteErrorMiddleware
        middleware = RemoteErrorMiddleware(lambda request: HttpResponse())

        assert middleware.process_exception(rf.get('/'), RuntimeError('a bug')) is None

    def test_an_error_escaping_a_view_is_answered_in_a_real_request(self, client, settings):
        import types

        from django.urls import path

        from remote_framework.exceptions import RemoteTimeout

        def escaparate(request):
            raise RemoteTimeout('slow')
        urls = types.ModuleType('error_urls')
        urls.urlpatterns = [path('escaparate', escaparate)]
        settings.ROOT_URLCONF = urls
        settings.MIDDLEWARE = ['remote_framework.middleware.RemoteErrorMiddleware']

        response = client.get('/escaparate')

        assert (response.status_code, response['X-Remote-Dependency']) == (504, 'failed')
