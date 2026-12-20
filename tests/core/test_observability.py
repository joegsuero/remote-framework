"""The trace context object, spans and the instrumentation sink.

`tests/integration/backend/test_http_observability.py` covers what actually
reaches the wire. Here the pieces are exercised on their own, and the W3C
parser gets the hostile input it will eventually receive from a real upstream.
"""
import dataclasses

import pytest
from django.test import override_settings

from remote_framework.observability import (
    CONFLICT_METRIC,
    IDEMPOTENCY_METRIC,
    REFUSED_METRIC,
    SERVER_DURATION_METRIC,
    TRACEPARENT_HEADER,
    TRACESTATE_HEADER,
    Instrumentation,
    Span,
    TraceContext,
    current_trace,
    generate_span_id,
    generate_trace_id,
    get_instrumentation,
    reset_instrumentation,
    reset_trace,
    set_instrumentation,
    set_trace,
)
from tests.instrumentation import SpyInstrumentation

TRACE_ID = 'a' * 32
SPAN_ID = 'b' * 16


class TestIdentifiers:
    def test_a_trace_id_is_32_hex_characters(self):
        assert len(generate_trace_id()) == 32
        int(generate_trace_id(), 16)

    def test_a_span_id_is_16_hex_characters(self):
        assert len(generate_span_id()) == 16
        int(generate_span_id(), 16)

    def test_they_are_not_repeated(self):
        assert len({generate_trace_id() for _ in range(100)}) == 100


class TestTraceContext:
    def test_start_makes_a_sampled_root(self):
        trace = TraceContext.start()

        assert trace.sampled is True
        assert trace.state == ''

    def test_a_child_keeps_the_trace_and_changes_the_span(self):
        parent = TraceContext.start()

        child = parent.child()

        assert child.trace_id == parent.trace_id
        assert child.span_id != parent.span_id

    def test_a_child_inherits_the_sampling_decision(self):
        # Sampling is decided once, at the root. A child that re-decided would
        # produce a trace with holes in it.
        parent = TraceContext.start(sampled=False)

        assert parent.child().sampled is False

    def test_the_header_is_the_w3c_format(self):
        trace = TraceContext(TRACE_ID, SPAN_ID, sampled=True)

        assert trace.to_header() == '00-' + TRACE_ID + '-' + SPAN_ID + '-01'

    def test_an_unsampled_trace_says_so_in_the_flags(self):
        trace = TraceContext(TRACE_ID, SPAN_ID, sampled=False)

        assert trace.to_header().endswith('-00')

    def test_a_header_round_trips(self):
        original = TraceContext.start()

        parsed = TraceContext.from_header(original.to_header())

        assert parsed == original

    def test_it_is_immutable(self):
        with pytest.raises(dataclasses.FrozenInstanceError):
            TraceContext.start().trace_id = 'x'


class TestParsingHostileHeaders:
    """A broken header from upstream should cost a trace, never a request."""

    @pytest.mark.parametrize('value', [
        None,
        '',
        'garbage',
        '00-short-' + SPAN_ID + '-01',
        '00-' + '0' * 32 + '-' + SPAN_ID + '-01',   # all-zero trace id
        '00-' + TRACE_ID + '-' + '0' * 16 + '-01',  # all-zero span id
        'ff-' + TRACE_ID + '-' + SPAN_ID + '-01',   # version ff is reserved
        '00-' + 'g' * 32 + '-' + SPAN_ID + '-01',   # not hex
        '00-' + TRACE_ID + '-' + SPAN_ID + '-zz',   # flags not hex
        '00-' + TRACE_ID + '-' + SPAN_ID,           # missing field
    ])
    def test_junk_becomes_none(self, value):
        assert TraceContext.from_header(value) is None

    def test_a_future_version_is_still_read(self):
        # The spec says to accept unknown versions and read the first four
        # fields; refusing them would break the day version 01 ships.
        parsed = TraceContext.from_header(
            '01-' + TRACE_ID + '-' + SPAN_ID + '-01-extra')

        assert parsed is not None
        assert parsed.trace_id == TRACE_ID

    def test_surrounding_whitespace_is_tolerated(self):
        parsed = TraceContext.from_header(
            '  00-' + TRACE_ID + '-' + SPAN_ID + '-01  ')

        assert parsed is not None

    def test_the_sampling_flag_is_read(self):
        parsed = TraceContext.from_header(
            '00-' + TRACE_ID + '-' + SPAN_ID + '-00')

        assert parsed.sampled is False

    def test_state_is_carried_untouched(self):
        parsed = TraceContext.from_header(
            '00-' + TRACE_ID + '-' + SPAN_ID + '-01', state='vendor=opaque')

        assert parsed.state == 'vendor=opaque'


class TestSpans:
    def test_the_default_span_records_attributes_locally(self):
        span = Span('GET things')

        span.set_attribute('http.request.method', 'GET')
        span.set_attributes({'server.address': 'http://x'})

        assert span.attributes == {'http.request.method': 'GET',
                                   'server.address': 'http://x'}

    def test_leaving_the_block_labels_the_exception(self):
        span = Span('GET things')

        with pytest.raises(ValueError):
            with span:
                raise ValueError('boom')

        assert span.attributes['error.type'] == 'ValueError'

    def test_a_clean_exit_records_no_error(self):
        with Span('GET things') as span:
            span.set_attribute('http.response.status_code', 200)

        assert 'error.type' not in span.attributes

    def test_the_exception_still_propagates(self):
        with pytest.raises(ValueError):
            with Span('x'):
                raise ValueError('boom')


class TestTheTraceContextVar:
    def test_there_is_no_trace_by_default(self):
        assert current_trace() is None

    def test_a_span_starts_one(self):
        with Instrumentation().start_span('GET things'):
            assert current_trace() is not None

    def test_it_is_gone_afterwards(self):
        with Instrumentation().start_span('GET things'):
            pass

        assert current_trace() is None

    def test_a_nested_span_stays_in_the_same_trace(self):
        instrumentation = Instrumentation()
        with instrumentation.start_span('outer'):
            outer = current_trace()
            with instrumentation.start_span('inner'):
                inner = current_trace()

        assert inner.trace_id == outer.trace_id
        assert inner.span_id != outer.span_id

    def test_the_parent_is_current_again_after_the_child(self):
        instrumentation = Instrumentation()
        with instrumentation.start_span('outer'):
            outer = current_trace()
            with instrumentation.start_span('inner'):
                pass
            assert current_trace() == outer

    def test_it_unwinds_even_when_the_body_raises(self):
        with pytest.raises(ValueError):
            with Instrumentation().start_span('x'):
                raise ValueError('boom')

        assert current_trace() is None

    def test_an_inbound_trace_is_continued_rather_than_replaced(self):
        # This is the whole point: the span this process opens must hang off
        # the caller's trace, not start a second tree.
        inbound = TraceContext.from_header(
            '00-' + TRACE_ID + '-' + SPAN_ID + '-01')
        token = set_trace(inbound)
        try:
            with Instrumentation().start_span('GET things'):
                assert current_trace().trace_id == TRACE_ID
                assert current_trace().span_id != SPAN_ID
        finally:
            reset_trace(token)


class TestInjection:
    def test_nothing_is_injected_without_a_trace(self):
        headers = {}

        Instrumentation().inject(headers)

        assert headers == {}

    def test_the_current_span_becomes_the_parent(self):
        instrumentation = Instrumentation()
        headers = {}

        with instrumentation.start_span('GET things'):
            trace = current_trace()
            instrumentation.inject(headers)

        assert headers[TRACEPARENT_HEADER] == trace.to_header()

    def test_state_travels_when_there_is_some(self):
        headers = {}
        token = set_trace(
            TraceContext(TRACE_ID, SPAN_ID, state='vendor=opaque'))
        try:
            Instrumentation().inject(headers)
        finally:
            reset_trace(token)

        assert headers[TRACESTATE_HEADER] == 'vendor=opaque'

    def test_empty_state_is_not_sent(self):
        instrumentation = Instrumentation()
        headers = {}

        with instrumentation.start_span('GET things'):
            instrumentation.inject(headers)

        assert TRACESTATE_HEADER not in headers


class TestExtraction:
    """The mirror of injection: joining a trace someone else started."""

    def test_a_traceparent_is_adopted(self):
        inbound = TraceContext.start()

        with Instrumentation().extract({TRACEPARENT_HEADER: inbound.to_header()}):
            assert current_trace() == inbound

    def test_tracestate_is_carried(self):
        inbound = TraceContext.start()

        with Instrumentation().extract({
                TRACEPARENT_HEADER: inbound.to_header(),
                TRACESTATE_HEADER: 'vendor=opaque'}):
            assert current_trace().state == 'vendor=opaque'

    def test_an_absent_header_leaves_no_trace(self):
        with Instrumentation().extract({}) as extracted:
            assert extracted is None
            assert current_trace() is None

    def test_a_broken_header_is_ignored_rather_than_raising(self):
        with Instrumentation().extract({TRACEPARENT_HEADER: 'garbage'}):
            assert current_trace() is None

    def test_it_unwinds(self):
        inbound = TraceContext.start()

        with Instrumentation().extract({TRACEPARENT_HEADER: inbound.to_header()}):
            pass

        assert current_trace() is None

    def test_a_span_inside_it_continues_the_trace(self):
        # The whole reason extraction exists.
        instrumentation = Instrumentation()
        inbound = TraceContext.start()

        with instrumentation.extract({TRACEPARENT_HEADER: inbound.to_header()}):
            with instrumentation.start_span('GET things'):
                assert current_trace().trace_id == inbound.trace_id

    def test_a_round_trip_between_two_services(self):
        # Inject on the calling side, extract on the receiving side: the ids
        # have to survive the wire format in both directions.
        instrumentation = Instrumentation()
        headers = {}

        with instrumentation.start_span('caller'):
            sent = current_trace()
            instrumentation.inject(headers)

        with instrumentation.extract(headers):
            assert current_trace() == sent


class TestTheSink:
    def test_the_default_drops_metrics_without_complaining(self):
        instrumentation = Instrumentation()

        instrumentation.counter('x', 1, {'a': 'b'})
        instrumentation.histogram('y', 1.0, {'a': 'b'})

    def test_it_is_resolved_once(self):
        assert get_instrumentation() is get_instrumentation()

    def test_a_setting_selects_it(self):
        path = 'tests.instrumentation.SpyInstrumentation'
        with override_settings(REMOTE_MODEL_INSTRUMENTATION=path):
            assert isinstance(get_instrumentation(), SpyInstrumentation)

    def test_a_bad_path_fails_loudly(self):
        # Silently falling back to the default would leave a project believing
        # it has telemetry it does not have.
        with override_settings(
                REMOTE_MODEL_INSTRUMENTATION='remote_framework.nope.Thing'):
            with pytest.raises(ImportError):
                get_instrumentation()

    def test_a_path_without_a_module_is_rejected(self):
        with override_settings(REMOTE_MODEL_INSTRUMENTATION='Thing'):
            with pytest.raises(ValueError):
                get_instrumentation()

    def test_set_instrumentation_returns_the_previous_one(self):
        spy = SpyInstrumentation()

        previous = set_instrumentation(spy)
        restored = set_instrumentation(previous)

        assert restored is spy

    def test_reset_makes_the_next_call_re_read_settings(self):
        set_instrumentation(SpyInstrumentation())
        reset_instrumentation()

        assert not isinstance(get_instrumentation(), SpyInstrumentation)


class TestTheOtelAdapterIsOptional:
    """The failure path that CI exercises but a dev machine never reaches."""

    def test_building_it_without_the_package_says_how_to_install_it(
            self, monkeypatch):
        import builtins

        from remote_framework.otel import OpenTelemetryInstrumentation

        real_import = builtins.__import__

        def blocked(name, *args, **kwargs):
            if name == 'opentelemetry' or name.startswith('opentelemetry.'):
                raise ImportError(f'no module named {name!r}')
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, '__import__', blocked)

        with pytest.raises(ImportError,
                           match=r'remote-framework\[otel\]'):
            OpenTelemetryInstrumentation()

    def test_the_library_still_works_without_it(self):
        # The point of the whole arrangement: no telemetry package, and the
        # call sites are still unconditional.
        instrumentation = Instrumentation()
        headers = {}

        with instrumentation.start_span('GET things'):
            instrumentation.counter('x', 1)
            instrumentation.histogram('y', 1.0)
            instrumentation.inject(headers)

        assert TRACEPARENT_HEADER in headers


# --- the serving side's metrics -----------------------------------------------------

class TestServerMetrics:
    @pytest.fixture
    def spy(self):
        from remote_framework.observability import reset_instrumentation, set_instrumentation
        recorded = SpyInstrumentation()
        set_instrumentation(recorded)
        yield recorded
        reset_instrumentation()

    def served(self, **options):
        from decimal import Decimal

        from remote_framework import Field, Resource, service
        from remote_framework.handler import MemoryStore
        from remote_framework.serving import ContractApp

        @service(name='taller', version='v1')
        class Taller:
            class Pieza(Resource, operations=['list', 'get', 'create'],
                        callers=options.pop('callers', None)):
                id: int = Field(pk=True)
                nombre: str = Field(max_length=50)
                precio: Decimal = Field(default=Decimal('0'))
        options.setdefault('anonymous', True)
        store = MemoryStore(Taller.Pieza, [{'id': 1, 'nombre': 'eje', 'precio': Decimal('1')}])
        return ContractApp(Taller, {'Pieza': store}, **options)

    def call(self, app, method, path, body=b'', headers=()):
        from remote_framework.serving import Headers, Request
        return app.handle(Request(method, path, '', Headers(list(headers)), body,
                                  host='testserver'))

    def test_each_request_is_timed_by_method_route_and_status_never_by_path(self, spy):
        app = self.served()

        self.call(app, 'GET', '/v1/piezas/1/')
        self.call(app, 'GET', '/v1/piezas/999/')

        (first, _, labels), (second, _, missing) = [
            entry for entry in spy.histograms if entry[0] == SERVER_DURATION_METRIC]
        assert labels['http.response.status_code'] == 200
        assert missing['http.response.status_code'] == 404
        assert labels['http.request.method'] == 'GET'
        assert '1' not in str(labels.get('http.route', '')).replace('v1', '')
        assert 'error.type' not in missing          # a 404 is the server saying no

    def test_a_refused_signature_and_a_refused_caller_are_counted_by_reason(self, spy):
        from remote_framework.serving import signed
        app = self.served(anonymous=False, authenticate=signed(keys={'k': 's' * 32}))
        assert self.call(app, 'GET', '/v1/piezas/').status == 401

        app = self.served(callers=['tienda'])
        assert self.call(app, 'GET', '/v1/piezas/').status in (401, 403)

        reasons = [labels['reason'] for name, _, labels in spy.counters
                   if name == REFUSED_METRIC]
        assert reasons == ['authentication', 'caller']

    def test_a_replayed_key_is_counted_and_a_first_one_is_not(self, spy):
        import json
        app = self.served()
        body = json.dumps({'nombre': 'rueda'}).encode()
        keyed = [('Idempotency-Key', 'k-1'), ('Content-Type', 'application/json')]

        assert self.call(app, 'POST', '/v1/piezas/', body, keyed).status == 201
        assert spy.counter_values(IDEMPOTENCY_METRIC) == []
        assert self.call(app, 'POST', '/v1/piezas/', body, keyed).status == 201

        assert spy.attributes_of(IDEMPOTENCY_METRIC) == {'outcome': 'replayed'}

    def test_a_5xx_is_labelled_an_error(self, spy):
        from remote_framework.observability import answered, server_span
        with server_span('GET', '/v1/piezas/{id}/'):
            answered(503)

        assert spy.attributes_of(SERVER_DURATION_METRIC) == {
            'http.request.method': 'GET', 'http.route': '/v1/piezas/{id}/',
            'http.response.status_code': 503, 'error.type': '503'}

    def test_a_lost_race_is_counted_each_retry_and_once_when_it_runs_out(self, spy):
        from remote_framework.conformance import ACTIONS, PRODUCTO, rows
        from remote_framework.handler import Conflict, MemoryStore, ResourceHandler
        store = MemoryStore(PRODUCTO, rows())
        calls = []

        def always_interrupted(record, motivo=''):
            calls.append(1)
            store.update(4, {'nombre': f'cambio {len(calls)}'})
            return {'stock': 0}
        handler = ResourceHandler(PRODUCTO, store, actions={
            **ACTIONS['Producto'], 'cerrar': always_interrupted})
        handler.conflict_retries = 2

        with pytest.raises(Conflict):
            handler.act('4', 'cerrar', {'motivo': ''})

        outcomes = [labels['outcome'] for name, _, labels in spy.counters
                    if name == CONFLICT_METRIC]
        assert outcomes == ['retried', 'retried', 'exhausted']
        assert spy.attributes_of(CONFLICT_METRIC)['resource'] == 'Producto'
