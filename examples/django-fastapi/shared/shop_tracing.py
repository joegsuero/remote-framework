"""Send each service's spans to an OpenTelemetry collector, when one is named.

The library only needs the OpenTelemetry API (``REMOTE_MODEL_INSTRUMENTATION``
pointing at ``remote_framework.otel.OpenTelemetryInstrumentation``); where the
spans go is the application's choice, made here once at startup with the SDK:

- ``OTEL_EXPORTER_OTLP_ENDPOINT`` set (compose sets it to Jaeger): OTLP over HTTP.
- ``OTEL_TRACES_EXPORTER=console``: each span printed as JSON on stdout, which
  is how the tests check that one request is one trace across both services.
- Neither: nothing is installed, and the library keeps the caller's
  ``traceparent`` as it came, so the trace id still crosses every hop.
"""

from __future__ import annotations

import os


def start_tracing(service_name: str) -> None:
    exporter_name = os.environ.get('OTEL_TRACES_EXPORTER', '')
    endpoint = os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT', '')
    if not endpoint and exporter_name != 'console':
        return
    from opentelemetry import trace
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import (
        BatchSpanProcessor,
        ConsoleSpanExporter,
        SimpleSpanProcessor,
    )

    provider = TracerProvider(resource=Resource.create({'service.name': service_name}))
    if exporter_name == 'console':
        # One line per span, written as it ends, so a test reading the log
        # does not wait for a batch.
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter(
            formatter=lambda span: span.to_json(indent=None) + os.linesep)))
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
