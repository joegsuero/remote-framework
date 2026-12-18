"""Every door opens a server span (HALLAZGOS_PRODUCCION P-01).

Only client spans existed, so a service that only answers -- accounts,
inventory, payments in the demo -- never showed up in a trace. The contract
door, the gRPC door and the context middlewares now each open one ``SERVER``
span per request, a child of the caller's, named by route and not by path.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

pytest.importorskip('opentelemetry.sdk')

from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)

from remote_framework import Field, Resource, contract_of, service  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.observability import (  # noqa: E402
    Instrumentation,
    TraceContext,
    current_server_span,
    server_span,
    set_instrumentation,
)
from remote_framework.otel import OpenTelemetryInstrumentation  # noqa: E402
from remote_framework.serving import ContractApp, Headers, Request  # noqa: E402


@service(name='taller', version='v1')
class Taller:
    class Pieza(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True)
        nombre: str = Field(max_length=50)
        precio: Decimal = Field(default=Decimal('0'))


PIEZA = contract_of(Taller).resource('Pieza')


@pytest.fixture
def spans():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    previous = set_instrumentation(OpenTelemetryInstrumentation(
        tracer=provider.get_tracer('test'), meter=None))
    yield exporter
    set_instrumentation(previous)


def app():
    store = MemoryStore(PIEZA, [{'id': 1, 'nombre': 'eje', 'precio': Decimal('2.5')}])
    return ContractApp(Taller, {'Pieza': store}, anonymous=True)


def call(method, path, headers=(), body=None):
    raw = b'' if body is None else json.dumps(body).encode()
    pairs = list(headers) + ([('Content-Type', 'application/json')] if body else [])
    return app().handle(Request(method, path, '', Headers(pairs), raw))


class TestTheContractDoor:
    def test_a_request_is_one_server_span_named_by_its_route(self, spans):
        call('GET', '/v1/piezas/1/')
        [span] = spans.get_finished_spans()
        assert span.kind == trace.SpanKind.SERVER
        assert span.name == 'GET /v1/piezas/{id}/'
        assert span.attributes['http.route'] == '/v1/piezas/{id}/'
        assert span.attributes['http.response.status_code'] == 200

    def test_it_continues_the_callers_trace(self, spans):
        caller = TraceContext.start()
        call('GET', '/v1/piezas/', headers=[('traceparent', caller.to_header())])
        [span] = spans.get_finished_spans()
        assert format(span.context.trace_id, '032x') == caller.trace_id
        assert format(span.parent.span_id, '016x') == caller.span_id

    def test_a_refusal_the_caller_caused_is_not_a_failed_span(self, spans):
        assert call('GET', '/v1/piezas/99/').status == 404
        [span] = spans.get_finished_spans()
        assert span.attributes['http.response.status_code'] == 404
        assert span.status.status_code != trace.StatusCode.ERROR

    def test_a_server_error_is(self, spans):
        class Broken(MemoryStore):
            def get(self, pk):
                raise RuntimeError('disk')
        broken = ContractApp(Taller, {'Pieza': Broken(PIEZA)}, anonymous=True)
        response = broken.handle(Request('GET', '/v1/piezas/1/', '', Headers(), b''))
        assert response.status == 500
        [span] = spans.get_finished_spans()
        assert span.status.status_code == trace.StatusCode.ERROR

    def test_a_path_it_does_not_serve_is_named_by_its_method_alone(self, spans):
        call('GET', '/v1/scan/../../etc/passwd')
        [span] = spans.get_finished_spans()
        assert span.name == 'GET'


class TestNesting:
    def test_a_door_inside_another_reuses_the_open_span(self, spans):
        with server_span('GET') as outer:
            with server_span('GET', '/v1/piezas/') as inner:
                assert inner is outer
            assert current_server_span() is outer
        assert len(spans.get_finished_spans()) == 1


class TestTheDefaultSink:
    def test_it_leaves_the_callers_trace_as_it_came(self):
        from remote_framework.observability import current_trace
        set_instrumentation(Instrumentation())
        caller = TraceContext.start()
        seen = []

        class Watching(MemoryStore):
            def get(self, pk):
                seen.append(current_trace())
                return super().get(pk)
        store = Watching(PIEZA, [{'id': 1, 'nombre': 'eje', 'precio': Decimal('1')}])
        ContractApp(Taller, {'Pieza': store}, anonymous=True).handle(
            Request('GET', '/v1/piezas/1/', '', Headers([('traceparent', caller.to_header())]),
                    b''))
        assert seen == [caller]


class TestTheMiddlewares:
    """A door that is a framework's own (a DRF view, a Starlette or Flask app)
    gets its server span from the context middleware in front of it."""

    def test_django_names_it_by_the_route_django_resolved(self, spans):
        import types

        from django.http import HttpResponse
        from django.test import RequestFactory

        from remote_framework.middleware import RemoteContextMiddleware

        def view(request):
            request.resolver_match = types.SimpleNamespace(route='v1/pedidos/<int:pk>/')
            return HttpResponse(status=201)

        RemoteContextMiddleware(view)(RequestFactory().post('/v1/pedidos/7/'))
        [span] = spans.get_finished_spans()
        assert span.kind == trace.SpanKind.SERVER
        assert span.name == 'POST /v1/pedidos/<int:pk>/'
        assert span.attributes['http.response.status_code'] == 201

    def test_wsgi(self, spans):
        from remote_framework.wsgi import RemoteContextMiddleware

        def application(environ, start_response):
            start_response('503 Service Unavailable', [])
            return [b'']

        environ = {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/x', 'wsgi.input': None}
        list(RemoteContextMiddleware(application)(environ, lambda *a: None))
        [span] = spans.get_finished_spans()
        assert span.kind == trace.SpanKind.SERVER and span.name == 'GET'
        assert span.attributes['http.response.status_code'] == 503
        assert span.status.status_code == trace.StatusCode.ERROR

    def test_asgi(self, spans):
        import asyncio

        from remote_framework.asgi import RemoteContextMiddleware

        async def application(scope, receive, send):
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b''})

        async def send(message):
            pass

        scope = {'type': 'http', 'method': 'PUT', 'path': '/x', 'headers': []}
        asyncio.run(RemoteContextMiddleware(application)(scope, None, send))
        [span] = spans.get_finished_spans()
        assert span.kind == trace.SpanKind.SERVER and span.name == 'PUT'
        assert span.attributes['http.response.status_code'] == 200

    def test_asgi_names_it_by_the_route_starlette_matched(self, spans):
        import asyncio
        import types

        from remote_framework.asgi import RemoteContextMiddleware

        async def application(scope, receive, send):
            scope['route'] = types.SimpleNamespace(path_format='/v1/pedidos/{id}')
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b''})

        async def send(message):
            pass

        scope = {'type': 'http', 'method': 'GET', 'path': '/v1/pedidos/7', 'headers': []}
        asyncio.run(RemoteContextMiddleware(application)(scope, None, send))
        [span] = spans.get_finished_spans()
        assert span.name == 'GET /v1/pedidos/{id}'
        assert span.attributes['http.route'] == '/v1/pedidos/{id}'

    def test_a_door_behind_one_makes_its_calls_under_this_services_span(self, spans):
        """The middleware adopts the caller's trace and opens the server span;
        the door behind it must not adopt the caller's again, or what it calls
        hangs off the caller and this service drops out of the tree."""
        from remote_framework.wsgi import RemoteContextMiddleware

        seen = []

        class Watching(MemoryStore):
            def get(self, pk):
                seen.append(trace.get_current_span().get_span_context().span_id)
                return super().get(pk)
        store = Watching(PIEZA, [{'id': 1, 'nombre': 'eje', 'precio': Decimal('1')}])
        door = ContractApp(Taller, {'Pieza': store}, anonymous=True)

        def application(environ, start_response):
            response = door.handle(Request(
                'GET', environ['PATH_INFO'], '', Headers([('traceparent', caller.to_header())]),
                b''))
            start_response(f'{response.status} OK', [])
            return [b'']

        caller = TraceContext.start()
        environ = {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/v1/piezas/1/', 'wsgi.input': None,
                   'HTTP_TRACEPARENT': caller.to_header()}
        list(RemoteContextMiddleware(application)(environ, lambda *a: None))
        [span] = spans.get_finished_spans()
        assert seen == [span.context.span_id]
        assert format(span.parent.span_id, '016x') == caller.span_id
        assert span.name == 'GET /v1/piezas/{id}/'


class TestTheGrpcDoor:
    def test_a_call_is_a_server_span_named_by_its_method(self, spans):
        pytest.importorskip('grpc')
        from remote_framework.exceptions import RemoteNotFound
        from tests.conformance.test_grpc import over_grpc
        from tests.conformance.test_servers import PRODUCTO, rows

        remote, server = over_grpc(MemoryStore(PRODUCTO, rows()))
        try:
            remote.Producto.get(1)
            with pytest.raises(RemoteNotFound):
                remote.Producto.get(999)
        finally:
            server.stop(0)
        served = [s for s in spans.get_finished_spans() if s.kind == trace.SpanKind.SERVER]
        assert [s.attributes['rpc.grpc.status_code'] for s in served] == [0, 5]
        assert served[0].name == 'catalogo.v1.Catalogo/GetProducto'
        # NOT_FOUND is the caller's doing: the span is not a failure.
        assert all(s.status.status_code != trace.StatusCode.ERROR for s in served)
