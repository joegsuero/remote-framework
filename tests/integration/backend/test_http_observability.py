"""What the transport emits, and what it puts on the wire.

`tests/core/test_observability.py` covers the pieces. This is the part that
matters in production: one span per logical request, a duration that includes
the retries, a `traceparent` on every attempt, and a metric when a circuit
changes state.
"""
import pytest
import responses
from django.test import override_settings
from requests.exceptions import ConnectionError as RequestsConnectionError

from remote_framework.backends.http import HttpBackend
from remote_framework.deadlines import DeadlineExceeded, deadline
from remote_framework.exceptions import RemoteConnectionError, RemoteNotFound
from remote_framework.observability import (
    CIRCUIT_METRIC,
    DURATION_METRIC,
    RETRY_METRIC,
    TRACEPARENT_HEADER,
    TraceContext,
    reset_trace,
    set_instrumentation,
    set_trace,
)
from remote_framework.resilience import (
    CircuitBreaker,
    NullCircuitBreaker,
    get_shared_breaker,
)
from tests.instrumentation import SpyInstrumentation
from tests.models import FakeProduct

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'
EMPTY_PAGE = {'count': 0, 'results': []}
SERVICE = 'http://testserver'


def build_backend(**kwargs):
    kwargs.setdefault('base_url', BASE_URL)
    kwargs.setdefault('max_retries', 2)
    kwargs.setdefault('circuit_breaker', NullCircuitBreaker())
    backend = HttpBackend(**kwargs)
    backend.retry_backoff = 0
    return backend


@pytest.fixture
def spy():
    instrumentation = SpyInstrumentation()
    previous = set_instrumentation(instrumentation)
    yield instrumentation
    set_instrumentation(previous)


@pytest.fixture
def backend():
    return build_backend()


def sent_headers(index=0):
    return responses.calls[index].request.headers


class TestTracePropagation:
    @responses.activate
    def test_a_traceparent_goes_out(self, backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        header = sent_headers()[TRACEPARENT_HEADER]
        assert TraceContext.from_header(header) is not None

    @responses.activate
    def test_it_continues_an_inbound_trace(self, backend):
        # The whole point of propagation: this service's call must land in the
        # caller's trace, not open a second tree next to it.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        inbound = TraceContext.start()

        token = set_trace(inbound)
        try:
            backend.list(FakeProduct)
        finally:
            reset_trace(token)

        sent = TraceContext.from_header(sent_headers()[TRACEPARENT_HEADER])
        assert sent.trace_id == inbound.trace_id
        assert sent.span_id != inbound.span_id

    @responses.activate
    def test_every_retry_carries_one(self, backend):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert all(TRACEPARENT_HEADER in call.request.headers
                   for call in responses.calls)

    @responses.activate
    def test_retries_share_one_span_id(self, backend):
        # Three attempts are one logical request. Minting a span per attempt
        # would make a flaky service look like three separate calls.
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        sent = {call.request.headers[TRACEPARENT_HEADER]
                for call in responses.calls}
        assert len(sent) == 1

    @responses.activate
    def test_two_requests_get_different_spans(self, backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)
        backend.list(FakeProduct)

        assert (sent_headers(0)[TRACEPARENT_HEADER]
                != sent_headers(1)[TRACEPARENT_HEADER])

    @responses.activate
    @override_settings(REMOTE_MODEL_PROPAGATE_TRACE=False)
    def test_propagation_can_be_switched_off(self):
        # For a callee that rejects unknown headers.
        backend = build_backend()
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert TRACEPARENT_HEADER not in sent_headers()

    @responses.activate
    def test_a_header_the_caller_passed_wins(self, backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        explicit = TraceContext.start().to_header()

        backend.request('GET', 'products/',
                        headers={TRACEPARENT_HEADER: explicit})

        assert sent_headers()[TRACEPARENT_HEADER] == explicit


class TestSpans:
    @responses.activate
    def test_one_span_per_logical_request(self, backend, spy):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert len(spy.spans) == 1

    @responses.activate
    def test_it_is_named_by_method_and_service(self, backend, spy):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert spy.spans[0].name == f'GET {SERVICE}'

    @responses.activate
    def test_the_path_is_recorded_but_not_the_query(self, backend, spy):
        # An API that takes a token as a query parameter must not have it end
        # up in the trace.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.request('GET', 'products/', params={'token': 'secret'})

        attributes = spy.spans[0].attributes
        assert attributes['url.path'] == '/api/v1/products/'
        assert 'secret' not in str(attributes)

    @responses.activate
    def test_the_status_code_is_recorded(self, backend, spy):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert spy.spans[0].attributes['http.response.status_code'] == 200

    @responses.activate
    def test_a_4xx_is_still_recorded_on_the_span(self, backend, spy):
        responses.add(responses.GET, f'{BASE_URL}/products/1/', status=404)

        with pytest.raises(RemoteNotFound):
            backend.get(FakeProduct, 1)

        assert spy.spans[0].attributes['http.response.status_code'] == 404

    @responses.activate
    def test_a_failure_labels_the_span(self, backend, spy):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())

        with pytest.raises(RemoteConnectionError):
            backend.list(FakeProduct)

        assert spy.spans[0].attributes['error.type'] == 'RemoteConnectionError'

    @responses.activate
    def test_the_attempt_count_is_recorded(self, backend, spy):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert spy.spans[0].attributes['http.request.resend_count'] == 1

    @responses.activate
    def test_a_clean_request_has_no_resend_count(self, backend, spy):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert 'http.request.resend_count' not in spy.spans[0].attributes


class TestMetrics:
    @responses.activate
    def test_a_duration_is_recorded(self, backend, spy):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert len(spy.histogram_values(DURATION_METRIC)) == 1
        assert spy.histogram_values(DURATION_METRIC)[0] >= 0

    @responses.activate
    def test_the_duration_is_labelled_by_service_and_status(self, backend, spy):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        attributes = spy.attributes_of(DURATION_METRIC)
        assert attributes['server.address'] == SERVICE
        assert attributes['http.request.method'] == 'GET'
        assert attributes['http.response.status_code'] == 200

    @responses.activate
    def test_the_duration_carries_no_path(self, backend, spy):
        # Metric labels are a cartesian product. One time series per URL path
        # is how a metrics backend falls over.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert 'url.path' not in spy.attributes_of(DURATION_METRIC)

    @responses.activate
    def test_a_failed_request_is_still_timed(self, backend, spy):
        # Latency you only measure on success is latency that looks fine right
        # up to the outage.
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())

        with pytest.raises(RemoteConnectionError):
            backend.list(FakeProduct)

        assert len(spy.histogram_values(DURATION_METRIC)) == 1
        assert spy.attributes_of(DURATION_METRIC)['error.type'] == \
            'RemoteConnectionError'

    @responses.activate
    def test_the_duration_covers_the_retries(self, backend, spy):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        # A pinned delay, not the jittered one: full jitter draws from
        # [0, base], so the real backoff can be arbitrarily close to zero.
        backend._retry_delay = lambda attempt: 0.1

        backend.list(FakeProduct)

        # Loose on purpose -- the clock's resolution on Windows is ~16ms.
        assert spy.histogram_values(DURATION_METRIC)[0] >= 0.05

    @responses.activate
    def test_each_retry_is_counted(self, backend, spy):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert sum(spy.counter_values(RETRY_METRIC)) == 2

    @responses.activate
    def test_a_retry_says_what_went_wrong(self, backend, spy):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        attributes = spy.attributes_of(RETRY_METRIC)
        assert attributes['server.address'] == SERVICE
        assert attributes['error.type'] == 'ConnectionError'

    @responses.activate
    def test_a_clean_request_counts_no_retries(self, backend, spy):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert spy.counter_values(RETRY_METRIC) == []

    @responses.activate
    def test_a_deadline_that_ran_out_is_still_timed(self, spy):
        backend = build_backend()
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with pytest.raises(DeadlineExceeded):
            with deadline(0):
                backend.list(FakeProduct)

        assert len(spy.histogram_values(DURATION_METRIC)) == 1


class TestCircuitMetrics:
    """`snapshot()` always knew; nothing ever published it."""

    def test_opening_is_reported(self, spy):
        breaker = get_shared_breaker(failure_threshold=2)

        breaker.record_failure(SERVICE, 'boom')
        breaker.record_failure(SERVICE, 'boom')

        assert spy.counter_values(CIRCUIT_METRIC) == [1]
        attributes = spy.attributes_of(CIRCUIT_METRIC)
        assert attributes == {'server.address': SERVICE,
                              'from': 'closed', 'to': 'open'}

    def test_closing_again_is_reported(self, spy):
        breaker = get_shared_breaker(failure_threshold=1, reset_timeout=0)

        breaker.record_failure(SERVICE, 'boom')
        breaker.before_request(SERVICE)     # the half-open trial
        breaker.record_success(SERVICE)

        transitions = [attributes['to'] for name, _, attributes in spy.counters
                       if name == CIRCUIT_METRIC]
        assert transitions == ['open', 'half_open', 'closed']

    def test_staying_closed_reports_nothing(self, spy):
        breaker = get_shared_breaker(failure_threshold=5)

        breaker.record_success(SERVICE)
        breaker.record_failure(SERVICE, 'boom')

        assert spy.counter_values(CIRCUIT_METRIC) == []

    def test_an_injected_breaker_stays_silent(self, spy):
        # Only the shared breaker is wired to telemetry; one built by hand for
        # a test or a single backend should not emit on the process's behalf.
        breaker = CircuitBreaker(failure_threshold=1)

        breaker.record_failure(SERVICE, 'boom')

        assert spy.counter_values(CIRCUIT_METRIC) == []
