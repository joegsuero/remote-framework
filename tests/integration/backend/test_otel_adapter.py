"""The OpenTelemetry adapter, against the real SDK.

Not a mock. A telemetry adapter that only passes against a fake is a telemetry
adapter that produces nothing in production, and the failure is silent -- the
requests still work, there is simply no data. So the spans and metrics here go
through the actual SDK and come back out of its in-memory exporters.

Skipped when OpenTelemetry is not installed: it is an optional extra.
"""
import pytest
import responses
from requests.exceptions import ConnectionError as RequestsConnectionError

pytest.importorskip('opentelemetry.sdk')

from opentelemetry import metrics, trace  # noqa: E402
from opentelemetry.sdk.metrics import MeterProvider  # noqa: E402
from opentelemetry.sdk.metrics.export import (  # noqa: E402
    InMemoryMetricReader,
)
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)

from remote_framework.backends.http import HttpBackend  # noqa: E402
from remote_framework.exceptions import RemoteConnectionError  # noqa: E402
from remote_framework.observability import (  # noqa: E402
    TRACEPARENT_HEADER,
    TraceContext,
    set_instrumentation,
)
from remote_framework.otel import (  # noqa: E402
    CIRCUIT_STATE_GAUGE,
    OpenTelemetryInstrumentation,
)
from remote_framework.resilience import (  # noqa: E402
    NullCircuitBreaker,
    get_shared_breaker,
)
from tests.models import FakeProduct  # noqa: E402

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'
EMPTY_PAGE = {'count': 0, 'results': []}
SERVICE = 'http://testserver'


class Collector:
    """The SDK, wired to in-memory exporters."""

    def __init__(self):
        self.spans = InMemorySpanExporter()
        tracer_provider = TracerProvider()
        tracer_provider.add_span_processor(SimpleSpanProcessor(self.spans))
        self.reader = InMemoryMetricReader()
        meter_provider = MeterProvider(metric_readers=[self.reader])

        # Never through the globals: `set_tracer_provider` is once-per-process
        # and would leak one test's provider into the whole session.
        self.instrumentation = OpenTelemetryInstrumentation(
            tracer=tracer_provider.get_tracer('test'),
            meter=meter_provider.get_meter('test'))

    def finished_spans(self):
        return self.spans.get_finished_spans()

    def metric(self, name):
        """Every data point recorded under ``name``."""
        points = []
        data = self.reader.get_metrics_data()
        if data is None:            # nothing was recorded at all
            return points
        for resource in data.resource_metrics:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    if metric.name == name:
                        points.extend(metric.data.data_points)
        return points


@pytest.fixture
def collector():
    collector = Collector()
    previous = set_instrumentation(collector.instrumentation)
    yield collector
    set_instrumentation(previous)


@pytest.fixture
def backend():
    backend = HttpBackend(base_url=BASE_URL, max_retries=2,
                          circuit_breaker=NullCircuitBreaker())
    backend.retry_backoff = 0
    return backend


class TestSpansReachTheSdk:
    @responses.activate
    def test_a_request_produces_one_finished_span(self, backend, collector):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert len(collector.finished_spans()) == 1

    @responses.activate
    def test_the_span_ends(self, backend, collector):
        # `end_on_exit=False` puts the ending in this library's hands; a span
        # that never ends is never exported.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        span = collector.finished_spans()[0]
        assert span.end_time is not None
        assert span.end_time >= span.start_time

    @responses.activate
    def test_it_is_a_client_span(self, backend, collector):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert collector.finished_spans()[0].kind == trace.SpanKind.CLIENT

    @responses.activate
    def test_attributes_set_after_the_start_still_arrive(self, backend,
                                                         collector):
        # The status code is known only once the response is in hand, so it is
        # set on a span that is already open.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        attributes = dict(collector.finished_spans()[0].attributes)
        assert attributes['http.request.method'] == 'GET'
        assert attributes['server.address'] == SERVICE
        assert attributes['url.path'] == '/api/v1/products/'
        assert attributes['http.response.status_code'] == 200

    @responses.activate
    def test_a_failure_sets_the_span_status(self, backend, collector):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())

        with pytest.raises(RemoteConnectionError):
            backend.list(FakeProduct)

        span = collector.finished_spans()[0]
        assert span.status.status_code == trace.StatusCode.ERROR
        assert span.events, 'the exception should be recorded on the span'

    @responses.activate
    def test_nested_calls_share_a_trace(self, backend, collector):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with collector.instrumentation.start_span('outer'):
            backend.list(FakeProduct)
            backend.list(FakeProduct)

        traces = {span.context.trace_id for span in collector.finished_spans()}
        assert len(traces) == 1

    @responses.activate
    def test_the_context_is_detached_afterwards(self, backend, collector):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        assert not trace.get_current_span().get_span_context().is_valid


class TestPropagationUsesOtelIds:
    @responses.activate
    def test_the_header_carries_the_exported_span(self, backend, collector):
        # The single most important assertion in this file. If the header does
        # not match the span the collector received, the callee joins a trace
        # tree that does not exist and the whole feature is decorative.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        span = collector.finished_spans()[0]
        sent = TraceContext.from_header(
            responses.calls[0].request.headers[TRACEPARENT_HEADER])
        assert sent.trace_id == format(span.context.trace_id, '032x')
        assert sent.span_id == format(span.context.span_id, '016x')

    @responses.activate
    def test_the_in_house_ids_are_not_used(self, backend, collector):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        stale = TraceContext.start()

        from remote_framework.observability import reset_trace, set_trace
        token = set_trace(stale)
        try:
            backend.list(FakeProduct)
        finally:
            reset_trace(token)

        sent = TraceContext.from_header(
            responses.calls[0].request.headers[TRACEPARENT_HEADER])
        assert sent.trace_id != stale.trace_id


class TestExtractionUsesOtelPropagators:
    @responses.activate
    def test_an_inbound_traceparent_becomes_the_parent(self, backend,
                                                       collector):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        inbound = TraceContext.start()

        with collector.instrumentation.extract(
                {TRACEPARENT_HEADER: inbound.to_header()}):
            backend.list(FakeProduct)

        span = collector.finished_spans()[0]
        assert format(span.context.trace_id, '032x') == inbound.trace_id
        assert format(span.parent.span_id, '016x') == inbound.span_id

    @responses.activate
    def test_the_outbound_header_stays_in_that_trace(self, backend, collector):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        inbound = TraceContext.start()

        with collector.instrumentation.extract(
                {TRACEPARENT_HEADER: inbound.to_header()}):
            backend.list(FakeProduct)

        sent = TraceContext.from_header(
            responses.calls[0].request.headers[TRACEPARENT_HEADER])
        assert sent.trace_id == inbound.trace_id

    def test_nothing_is_attached_without_a_header(self, collector):
        with collector.instrumentation.extract({}):
            assert not trace.get_current_span().get_span_context().is_valid

    def test_the_context_is_detached_afterwards(self, collector):
        inbound = TraceContext.start()

        with collector.instrumentation.extract(
                {TRACEPARENT_HEADER: inbound.to_header()}):
            pass

        assert not trace.get_current_span().get_span_context().is_valid


class TestMetricsReachTheSdk:
    @responses.activate
    def test_the_duration_is_a_histogram_in_seconds(self, backend, collector):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        points = collector.metric('http.client.request.duration')
        assert len(points) == 1
        assert points[0].count == 1
        assert points[0].sum >= 0

    @responses.activate
    def test_retries_are_counted(self, backend, collector):
        responses.add(responses.GET, LIST_URL, body=RequestsConnectionError())
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        points = collector.metric('remote_framework.client.retries')
        assert sum(point.value for point in points) == 1

    @responses.activate
    def test_the_labels_survive(self, backend, collector):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        backend.list(FakeProduct)

        attributes = collector.metric('http.client.request.duration')[0].attributes
        assert attributes['server.address'] == SERVICE
        assert 'url.path' not in attributes

    def test_a_circuit_transition_is_counted(self, collector):
        breaker = get_shared_breaker(failure_threshold=1)

        breaker.record_failure(SERVICE, 'boom')

        points = collector.metric('remote_framework.circuit.state_changes')
        assert sum(point.value for point in points) == 1

    def test_the_state_gauge_reports_an_open_circuit(self, collector):
        # A counter says a circuit opened at some point; only the gauge says it
        # is *still* open, which is the question worth waking up for.
        breaker = get_shared_breaker(failure_threshold=1)
        breaker.record_failure(SERVICE, 'boom')

        points = collector.metric(CIRCUIT_STATE_GAUGE)

        assert [(point.attributes['server.address'], point.value)
                for point in points] == [(SERVICE, 2)]

    def test_the_gauge_reports_nothing_without_a_breaker(self, collector):
        # Scraping metrics must not be what brings the shared breaker into
        # existence.
        assert collector.metric(CIRCUIT_STATE_GAUGE) == []


class TestTheAdapterIsOptional:
    def test_the_dotted_path_in_the_docs_resolves(self):
        from remote_framework.observability import _load
        instrumentation = _load(
            'remote_framework.otel.OpenTelemetryInstrumentation')

        assert isinstance(instrumentation, OpenTelemetryInstrumentation)

    def test_it_defaults_to_the_global_providers(self):
        instrumentation = OpenTelemetryInstrumentation()

        assert instrumentation._tracer is not None
        assert instrumentation._meter is not None

    def test_metrics_from_the_global_meter_do_not_explode(self):
        # With no SDK configured the API hands back no-op instruments. Emitting
        # into those must be silent, not an exception on every request.
        instrumentation = OpenTelemetryInstrumentation(
            meter=metrics.get_meter('noop'))

        instrumentation.counter('x', 1, {'a': 'b'})
        instrumentation.histogram('y', 1.0, {'a': 'b'})
