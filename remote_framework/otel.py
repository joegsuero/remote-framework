"""OpenTelemetry adapter.

An optional bridge, not a dependency. The library's own
:class:`~remote_framework.observability.Instrumentation` defines the shape of
what it emits; this module forwards that to a real collector for the projects
that have one::

    REMOTE_MODEL_INSTRUMENTATION = 'remote_framework.otel.OpenTelemetryInstrumentation'

Install with the extra::

    pip install django-remote-framework[otel]

Nothing here is imported unless that setting points at it, so a project without
OpenTelemetry never pays for its presence -- the same arrangement PyJWT and DRF
already have in this codebase.

## Why the adapter owns propagation

The base class injects the in-house ``traceparent``. This one must not: the
callee has to join the trace the *collector* knows about, and that is the one
OpenTelemetry's own span ids describe. So :meth:`inject` delegates to
``opentelemetry.propagate``, and the ids on the wire are the ids in the
exporter. Two components minting span ids for the same request is how a trace
tree ends up with two roots.
"""

from contextlib import contextmanager

from .observability import Span

#: Circuit states as a number, because a gauge cannot carry a string.
_STATE_VALUES = {'closed': 0, 'half_open': 1, 'open': 2}

CIRCUIT_STATE_GAUGE = 'remote_framework.circuit.state'


def _require_opentelemetry():
    try:
        from opentelemetry import context, metrics, propagate, trace
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise ImportError(
            'OpenTelemetryInstrumentation needs the OpenTelemetry API. '
            "Install it with: pip install 'django-remote-framework[otel]'"
        ) from exc
    return trace, metrics, propagate, context


class OpenTelemetryInstrumentation:
    """Send spans and metrics to OpenTelemetry.

    Deliberately not a subclass of :class:`Instrumentation`: it shares the
    interface but none of the implementation, and inheriting would make it easy
    to fall back to a base method that emits the *wrong* trace context.
    """

    #: Matches OpenTelemetry's HTTP client semantic conventions.
    _UNITS = {
        'http.client.request.duration': 's',
    }

    def __init__(self, tracer=None, meter=None, name='remote_framework',
                 version=None):
        trace, metrics, propagate, context = _require_opentelemetry()
        self._trace = trace
        self._propagate = propagate
        self._context = context
        self._tracer = tracer if tracer is not None else trace.get_tracer(
            name, version)
        self._meter = meter if meter is not None else metrics.get_meter(
            name, version)
        self._counters = {}
        self._histograms = {}
        self._register_circuit_gauge()

    # --- SPANS ---

    def start_span(self, name, attributes=None):
        return _OtelSpan(self._tracer, self._trace, name, attributes)

    # --- METRICS ---

    def counter(self, name, value=1, attributes=None):
        instrument = self._counters.get(name)
        if instrument is None:
            instrument = self._counters[name] = self._meter.create_counter(name)
        instrument.add(value, attributes or {})

    def histogram(self, name, value, attributes=None):
        instrument = self._histograms.get(name)
        if instrument is None:
            instrument = self._histograms[name] = self._meter.create_histogram(
                name, unit=self._UNITS.get(name, '1'))
        instrument.record(value, attributes or {})

    def _register_circuit_gauge(self):
        """Publish breaker state as an observable gauge.

        A counter of transitions tells you a circuit opened; it does not tell
        you it is *still* open, which is the question at 3am. An observable
        gauge is read at collection time, so a circuit that opened and stayed
        open keeps reporting.
        """
        try:
            self._meter.create_observable_gauge(
                CIRCUIT_STATE_GAUGE, callbacks=[_observe_circuits],
                description='0 closed, 1 half-open, 2 open')
        except Exception:  # pragma: no cover - older/partial metrics SDKs
            # Losing a gauge must not stop the process from starting.
            pass

    # --- PROPAGATION ---

    def inject(self, headers):
        self._propagate.inject(headers)

    @contextmanager
    def extract(self, headers):
        """Adopt the caller's context using OpenTelemetry's own propagators.

        Not just ``traceparent``: whatever the application configured, B3 or
        Jaeger included. Reimplementing the W3C parse here would silently
        ignore the rest.
        """
        token = self._context.attach(self._propagate.extract(headers))
        try:
            yield self._trace.get_current_span().get_span_context()
        finally:
            self._context.detach(token)


def _observe_circuits(options=None):
    """Callback for the state gauge. Reports nothing when no breaker exists."""
    from opentelemetry.metrics import Observation

    from .resilience import current_shared_breaker
    breaker = current_shared_breaker()
    if breaker is None:
        return []
    return [
        Observation(_STATE_VALUES.get(circuit['state'], -1),
                    {'server.address': service})
        for service, circuit in breaker.snapshot().items()
    ]


class _OtelSpan(Span):
    """A real OpenTelemetry span behind the in-house interface.

    ``attributes`` is still kept locally: the transport reads it back to label
    the duration histogram, and an OTel span is write-only.
    """

    def __init__(self, tracer, trace, name, attributes=None):
        super().__init__(name, attributes)
        self._tracer = tracer
        self._trace = trace
        self._span = None
        self._scope = None

    def __enter__(self):
        self._scope = self._tracer.start_as_current_span(
            self.name, kind=self._trace.SpanKind.CLIENT,
            attributes=dict(self.attributes), end_on_exit=False)
        self._span = self._scope.__enter__()
        return self

    def set_attribute(self, key, value):
        super().set_attribute(key, value)
        if self._span is not None:
            self._span.set_attribute(key, value)

    def set_attributes(self, attributes):
        super().set_attributes(attributes)
        if self._span is not None and attributes:
            self._span.set_attributes(dict(attributes))

    def record_exception(self, exception):
        if self._span is not None:
            self._span.record_exception(exception)

    def set_error(self, error_type):
        super().set_error(error_type)
        if self._span is not None:
            self._span.set_status(
                self._trace.Status(self._trace.StatusCode.ERROR, error_type))

    def end(self):
        if self._span is not None:
            self._span.end()
            self._span = None

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            if self._scope is not None:
                self._scope.__exit__(exc_type, exc, tb)
                self._scope = None
