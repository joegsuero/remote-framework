"""Spans, metrics and trace propagation.

When a page is slow in production, this library currently answers none of the
questions you actually have: which of the three services ate the four seconds,
what happened on one specific user's request, whether the catalog's circuit was
open last night. Eight ``logger.debug`` calls do not answer any of them.

Three things fix that, and they are not the same thing:

**Trace propagation** puts a ``traceparent`` header on every outbound request,
so the twelve calls one user action produced group themselves into one tree
across services. This is on by default and costs a ``urandom(16)`` per request,
because it is useful even if nobody here collects anything: the *callee's* logs
end up carrying the same trace id.

**Spans** measure each logical request, turning "the page takes 4s" into "3.6s
of it is billing, which retried twice".

**Metrics** aggregate: latency distribution per service, retries, and circuit
breaker transitions. ``CircuitBreaker.snapshot()`` has always exposed the last
one and nobody published it, so a circuit could sit open for half an hour
unnoticed.

## What goes where

:class:`Instrumentation` is the sink. The default propagates trace context and
drops everything else, so the library has no telemetry dependency. Point
``REMOTE_MODEL_INSTRUMENTATION`` at
``remote_framework.otel.OpenTelemetryInstrumentation`` (extra: ``otel``) to
send spans and metrics to a real collector, or subclass it for anything else.

Propagation is delegated to the sink through :meth:`Instrumentation.inject`,
rather than being generated here and handed over. Two components independently
minting span ids for the same request is how a trace tree ends up with two
roots, so exactly one of them gets to be the authority: the sink.
"""

from __future__ import annotations

import os
import time
import typing as t
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
from types import TracebackType

if t.TYPE_CHECKING:
    from .otel import OpenTelemetryInstrumentation

#: W3C Trace Context. `traceparent` is the parent span; `tracestate` is
#: vendor data that must be forwarded untouched.
TRACEPARENT_HEADER = 'traceparent'
TRACESTATE_HEADER = 'tracestate'

_VERSION = '00'
_INVALID_TRACE_ID = '0' * 32
_INVALID_SPAN_ID = '0' * 16

#: Metric names. Aligned with OpenTelemetry's HTTP client conventions where
#: they exist, prefixed where they do not.
DURATION_METRIC = 'http.client.request.duration'
RETRY_METRIC = 'remote_framework.client.retries'
#: Reads the contract lets a client keep, by ``outcome``: ``hit`` or ``miss``.
CACHE_METRIC = 'remote_framework.client.cache'
CIRCUIT_METRIC = 'remote_framework.circuit.state_changes'
#: The serving side. The duration is OpenTelemetry's semantic name,
#: in seconds, by method, route template and status: never the path, the
#: caller or the user, each a time series per value.
SERVER_DURATION_METRIC = 'http.server.request.duration'
#: Requests refused before the contract ran, by ``reason``: ``signature`` (the
#: signature middleware), ``authentication`` (a door's ``authenticate``),
#: ``caller`` (a caller the contract does not name) and ``rate`` (one over its limit).
REFUSED_METRIC = 'remote_framework.server.refused'
#: Keyed writes that did not run again, by ``outcome``: ``replayed`` (the
#: stored answer), ``waited`` (for the first to finish), ``in_use`` (still
#: running, a 409) and ``reused`` (another request with the same key, a 422).
IDEMPOTENCY_METRIC = 'remote_framework.server.idempotency'
#: Actions that lost a race to a concurrent write, by ``resource`` and
#: ``outcome``: ``retried``, or ``exhausted`` when the retries ran out (a 409).
CONFLICT_METRIC = 'remote_framework.server.conflicts'


def count(name: str, attributes: Mapping[str, t.Any]) -> None:
    """Add one to ``name`` in the configured sink. Never raises: a metric that
    fails must not fail the request it counts."""
    try:
        get_instrumentation().counter(name, 1, attributes)
    except Exception:  # pragma: no cover - a broken sink must not break serving
        pass


def generate_trace_id() -> str:
    return os.urandom(16).hex()


def generate_span_id() -> str:
    return os.urandom(8).hex()


@dataclass(frozen=True)
class TraceContext:
    """One position in a distributed trace.

    ``trace_id`` is constant for the whole user action; ``span_id`` identifies
    the operation currently running, and becomes the *parent* of whatever this
    process calls next.
    """

    trace_id: str
    span_id: str
    sampled: bool = True
    #: `tracestate`, forwarded verbatim. It is vendor-specific and this library
    #: has no business interpreting it.
    state: str = ''

    @classmethod
    def start(cls, sampled: bool = True) -> TraceContext:
        """Begin a new trace."""
        return cls(trace_id=generate_trace_id(), span_id=generate_span_id(),
                   sampled=sampled)

    def child(self) -> TraceContext:
        """A new span in the same trace, parented to this one."""
        return replace(self, span_id=generate_span_id())

    def to_header(self) -> str:
        return (f'{_VERSION}-{self.trace_id}-{self.span_id}-'
                f'{"01" if self.sampled else "00"}')

    @classmethod
    def from_header(cls, value: t.Any, state: str = '') -> TraceContext | None:
        """Parse a ``traceparent``, or return ``None`` if it is unusable.

        Malformed input is ignored rather than rejected: a broken header from
        an upstream service should cost you a trace, not a request.
        """
        if not value:
            return None
        parts = str(value).strip().split('-')
        if len(parts) < 4:
            return None
        version, trace_id, span_id, flags = parts[:4]

        if version == 'ff' or len(version) != 2:
            return None
        if len(trace_id) != 32 or trace_id == _INVALID_TRACE_ID:
            return None
        if len(span_id) != 16 or span_id == _INVALID_SPAN_ID:
            return None
        try:
            int(trace_id, 16), int(span_id, 16)
            sampled = bool(int(flags, 16) & 0x01)
        except ValueError:
            return None

        return cls(trace_id=trace_id, span_id=span_id, sampled=sampled,
                   state=state or '')


_current_trace: ContextVar[TraceContext | None] = ContextVar(
    'remote_framework_trace', default=None)


def current_trace() -> TraceContext | None:
    """The trace this code is running under, or ``None``."""
    return _current_trace.get()


def set_trace(trace: TraceContext | None) -> Token[TraceContext | None]:
    """Install ``trace``. Returns a token for :func:`reset_trace`."""
    return _current_trace.set(trace)


def reset_trace(token: Token[TraceContext | None]) -> None:
    _current_trace.reset(token)


# --- SPANS ------------------------------------------------------------------


class Span:
    """One measured operation.

    The default implementation records nothing; it exists so call sites can be
    written once, unconditionally, without ``if instrumentation is not None``
    scattered through the transport.
    """

    def __init__(self, name: str, attributes: Mapping[str, t.Any] | None = None) -> None:
        self.name = name
        self.attributes = dict(attributes or {})

    def set_attribute(self, key: str, value: t.Any) -> None:
        self.attributes[key] = value

    def set_attributes(self, attributes: Mapping[str, t.Any] | None) -> None:
        self.attributes.update(attributes or {})

    def record_exception(self, exception: BaseException) -> None:
        pass

    def set_error(self, error_type: str) -> None:
        self.attributes['error.type'] = error_type

    def rename(self, name: str) -> None:
        """Name the span by what turned out to serve it: a route, once routed."""
        self.name = name

    def end(self) -> None:
        pass

    def __enter__(self) -> Span:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> t.Literal[False]:
        if exc is not None:
            self.record_exception(exc)
            self.set_error(type(exc).__name__)
        self.end()
        return False


class Instrumentation:
    """Where spans and metrics go.

    The default propagates trace context and drops the rest, which is what
    makes telemetry optional without making the call sites conditional.
    """

    def start_span(self, name: str, attributes: Mapping[str, t.Any] | None = None) -> Span:
        """Begin a span, and make its trace context current for its duration."""
        return _TracingSpan(name, attributes)

    def start_server_span(self, name: str,
                          attributes: Mapping[str, t.Any] | None = None) -> Span:
        """Begin the span for one request this process serves.

        :meth:`start_span` is a call this process makes; this is one it
        answers. A tracer files them as different kinds, and without the
        server one a service that only answers never shows up in the trace.

        This sink records no span, so its server span is a plain one that
        leaves the trace context as the caller sent it: the ids it would mint
        would name a span no collector ever sees. A sink that exports spans
        overrides this, as :class:`~remote_framework.otel.OpenTelemetryInstrumentation`
        does.
        """
        return Span(name, attributes)

    def counter(self, name: str, value: float = 1,
                attributes: Mapping[str, t.Any] | None = None) -> None:
        """Add to a monotonic counter."""

    def histogram(self, name: str, value: float,
                  attributes: Mapping[str, t.Any] | None = None) -> None:
        """Record one observation of a distribution -- a latency, typically."""

    def inject(self, headers: MutableMapping[str, str]) -> None:
        """Add propagation headers for the current trace to ``headers``.

        The sink owns this because the sink owns span identity. A subclass
        backed by a real tracer must inject *its* ids, not ours, or the callee
        joins a trace tree that does not exist on the collector.
        """
        trace = current_trace()
        if trace is None:
            return
        headers[TRACEPARENT_HEADER] = trace.to_header()
        if trace.state:
            headers[TRACESTATE_HEADER] = trace.state

    @contextmanager
    def extract(self, headers: Mapping[str, str]) -> Iterator[TraceContext | None]:
        """Continue the caller's trace for the duration of the block.

        The mirror of :meth:`inject`, and the sink's job for the same reason:
        whoever reads the incoming ids has to be whoever will later write the
        outgoing ones. ``headers`` is a case-insensitive mapping -- Django's
        ``request.headers`` is one.

        An absent or malformed header is not an error. A new trace simply
        starts here, which is what happens at the edge of a system anyway.
        """
        trace = TraceContext.from_header(
            headers.get(TRACEPARENT_HEADER),
            state=headers.get(TRACESTATE_HEADER) or '')
        if trace is None:
            yield None
            return
        token = set_trace(trace)
        try:
            yield trace
        finally:
            reset_trace(token)


class _TracingSpan(Span):
    """A span that maintains the in-house trace context and nothing else."""

    def __init__(self, name: str, attributes: Mapping[str, t.Any] | None = None) -> None:
        super().__init__(name, attributes)
        self._token: Token[TraceContext | None] | None = None

    def __enter__(self) -> _TracingSpan:
        parent = current_trace()
        trace = parent.child() if parent is not None else TraceContext.start()
        self._token = set_trace(trace)
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> t.Literal[False]:
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            if self._token is not None:
                reset_trace(self._token)
                self._token = None


# --- THE SPAN FOR THE REQUEST BEING SERVED ----------------------------------

_server_span: ContextVar[Span | None] = ContextVar(
    'remote_framework_server_span', default=None)


@contextmanager
def server_span(method: str, route: str | None = None,
                attributes: Mapping[str, t.Any] | None = None) -> Iterator[Span]:
    """The span for the request being served, opened once per request.

    Named ``"{method} {route}"`` -- the route a template such as
    ``/v1/orders/{id}``, never the path with the id in it, which would give
    every record its own operation -- or just the method when the door does
    not know the route. Every door opens it, inside the caller's trace; one
    nested in another (a middleware in front of a contract door) reuses the
    span already open, so a request is one server span, not two.
    """
    current = _server_span.get()
    if current is not None:
        yield current
        return
    sink = get_instrumentation()
    # A sink written before servers had spans may have only start_span().
    start = getattr(sink, 'start_server_span', None) or sink.start_span
    named = {'http.request.method': method, **(attributes or {})}
    if route:
        named['http.route'] = route
    started = time.monotonic()
    error_type: str | None = None
    with start(f'{method} {route}' if route else method, named) as span:
        token = _server_span.set(span)
        try:
            yield span
        except BaseException as error:
            error_type = type(error).__name__
            raise
        finally:
            _server_span.reset(token)
            _record_duration(span, time.monotonic() - started, error_type)


def _record_duration(span: Span, seconds: float, error_type: str | None) -> None:
    """``http.server.request.duration`` for the request ``span`` served.

    Labelled by what the span learned while serving -- the route a router
    matched, the status :func:`answered` recorded -- and nothing else: a
    path, a caller or a user would each be a time series per value.
    """
    attributes: dict[str, t.Any] = {key: span.attributes[key]
                  for key in ('http.request.method', 'http.route',
                              'http.response.status_code')
                  if key in span.attributes}
    status = attributes.get('http.response.status_code')
    if error_type is not None:
        attributes['error.type'] = error_type
    elif isinstance(status, int) and status >= 500:
        attributes['error.type'] = str(status)
    try:
        get_instrumentation().histogram(SERVER_DURATION_METRIC, seconds, attributes)
    except Exception:  # pragma: no cover - a broken sink must not break serving
        pass


def routed(method: str, route: str) -> None:
    """Name the request being served by the route that served it.

    For a door that only learns the route after the request has gone through
    it -- Django resolves the URL inside the middleware's ``get_response``.
    """
    span = _server_span.get()
    if span is None or not route:
        return
    span.rename(f'{method} {route}')
    span.set_attribute('http.route', route)


def current_server_span() -> Span | None:
    """The span of the request being served, or ``None`` outside one."""
    return _server_span.get()


def answered(status: int) -> None:
    """Record the status this process answered the request being served with.

    A 5xx marks the span failed; a 4xx is the server working and saying no.
    """
    span = _server_span.get()
    if span is None:
        return
    span.set_attribute('http.response.status_code', status)
    if status >= 500:
        span.set_error(str(status))


# --- THE PROCESS-WIDE SINK --------------------------------------------------

_instrumentation: Instrumentation | OpenTelemetryInstrumentation | None = None
_DEFAULT = Instrumentation()


def _load(path: object) -> t.Any:
    """Import a dotted path and call it if it is a class or factory."""
    module_name, _, attribute = str(path).rpartition('.')
    if not module_name:
        raise ValueError(
            f"REMOTE_MODEL_INSTRUMENTATION must be a dotted path, got {path!r}")
    import importlib
    target = getattr(importlib.import_module(module_name), attribute)
    return target() if callable(target) else target


def get_instrumentation() -> Instrumentation | OpenTelemetryInstrumentation:
    """The configured sink, resolved once per process.

    Resolution is deferred to first use rather than done at import: the sink
    may need Django configured, and importing this module must not.
    """
    global _instrumentation
    if _instrumentation is None:
        from .config import SETTINGS
        path = SETTINGS.get_value('REMOTE_MODEL_INSTRUMENTATION', None)
        _instrumentation = _load(path) if path else _DEFAULT
    return _instrumentation


def set_instrumentation(
    instrumentation: Instrumentation | OpenTelemetryInstrumentation | None,
) -> Instrumentation | OpenTelemetryInstrumentation | None:
    """Install a sink directly, bypassing settings. Returns the previous one."""
    global _instrumentation
    previous = _instrumentation
    _instrumentation = instrumentation
    return previous


def reset_instrumentation() -> None:
    """Forget the resolved sink so the next call re-reads settings."""
    global _instrumentation
    _instrumentation = None
