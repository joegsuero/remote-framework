"""Circuit breaker.

Retries help when a service hiccups. They actively hurt when it is *down*:
every caller keeps paying the full timeout, keeps holding a worker thread, and
keeps adding load to something already failing. Past a point, the useful answer
is to stop asking and fail immediately.

The breaker is keyed by **service** -- scheme plus host plus port -- not by
model or by backend instance. Two models pointing at the same host share one
opinion about whether that host is answering, which is the opinion that matters.

States::

    CLOSED  --failures reach the threshold-->  OPEN
    OPEN    --reset timeout elapses-------->   HALF_OPEN
    HALF_OPEN --a trial call succeeds----->    CLOSED
    HALF_OPEN --a trial call fails-------->    OPEN

Only transport failures and 5xx responses count. A 404 or a 400 is the service
working correctly and saying no; tripping on those would take a healthy service
offline because a client sent bad input.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from .exceptions import RemoteModelException

CLOSED = 'closed'
OPEN = 'open'
HALF_OPEN = 'half_open'


class CircuitOpen(RemoteModelException):
    """The circuit for this service is open; the request was not attempted.

    Deliberately *not* a :class:`RemoteConnectionError`: nothing was sent, so
    there is no ambiguity about server-side state, and a caller that retries
    connection errors should not retry this.
    """

    def __init__(self, message: str, service: str | None = None,
                 retry_after: float | None = None) -> None:
        self.service = service
        #: Seconds until the breaker will allow a trial request.
        self.retry_after = retry_after
        super().__init__(message)


def service_key(url: str) -> str:
    """Return the ``scheme://host:port`` key a URL belongs to."""
    parsed = urlparse(url)
    if not parsed.netloc:
        return url
    return f"{parsed.scheme}://{parsed.netloc}"


class CircuitBreaker:
    """A per-service circuit breaker.

    Thread-safe: a Django process serves requests on many threads, and they all
    share the backend instance that owns this.
    """

    def __init__(
        self, failure_threshold: int = 5, reset_timeout: float = 30.0,
        success_threshold: int = 1, time_source: Callable[[], float] = time.monotonic,
        on_transition: Callable[[str, str, str, str | None], object] | None = None,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError('failure_threshold must be at least 1')
        #: Called as ``(service, from_state, to_state, last_error)`` whenever
        #: the state actually changes. A hook rather than a direct call into
        #: observability, so the breaker stays testable on its own and this
        #: module keeps no telemetry import.
        self.on_transition = on_transition
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        #: Consecutive successes needed in HALF_OPEN before closing again.
        self.success_threshold = success_threshold
        self._now = time_source
        self._lock = threading.RLock()
        self._circuits: dict[str, dict[str, Any]] = {}

    # --- STATE ---

    def _circuit(self, service: str) -> dict[str, Any]:
        circuit = self._circuits.get(service)
        if circuit is None:
            circuit = {
                'state': CLOSED,
                'failures': 0,
                'successes': 0,
                'opened_at': None,
                'last_error': None,
            }
            self._circuits[service] = circuit
        return circuit

    def state(self, service: str) -> str:
        """Current state of ``service``, resolving an elapsed OPEN to HALF_OPEN."""
        with self._lock:
            circuit = self._circuit(service)
            self._maybe_half_open(service, circuit)
            return circuit['state']

    def _transition(self, service: str, circuit: dict[str, Any], new_state: str) -> None:
        old_state = circuit['state']
        if old_state == new_state:
            return
        circuit['state'] = new_state
        if self.on_transition is not None:
            self.on_transition(service, old_state, new_state,
                               circuit['last_error'])

    def _maybe_half_open(self, service: str, circuit: dict[str, Any]) -> None:
        if circuit['state'] != OPEN:
            return
        if self._now() - circuit['opened_at'] >= self.reset_timeout:
            self._transition(service, circuit, HALF_OPEN)
            circuit['successes'] = 0

    def _retry_after(self, circuit: dict[str, Any]) -> float:
        elapsed = self._now() - circuit['opened_at']
        return max(0.0, self.reset_timeout - elapsed)

    # --- THE GATE ---

    def before_request(self, service: str) -> None:
        """Raise :class:`CircuitOpen` when ``service`` is not to be called.

        In HALF_OPEN exactly one caller is let through as a trial; the rest are
        rejected. Letting the whole backlog through at once is how a service
        that just came back goes down again.
        """
        with self._lock:
            circuit = self._circuit(service)
            self._maybe_half_open(service, circuit)

            if circuit['state'] == CLOSED:
                return

            if circuit['state'] == HALF_OPEN and not circuit.get('trial_in_flight'):
                circuit['trial_in_flight'] = True
                return

            raise CircuitOpen(
                f"Circuit for '{service}' is open after "
                f"{circuit['failures']} consecutive failures; the request was "
                f"not sent. Last error: {circuit['last_error']}",
                service=service,
                retry_after=self._retry_after(circuit),
            )

    def release(self, service: str) -> None:
        """Give back a half-open trial without judging the service.

        For requests that ended for a reason that says nothing about the
        remote host: a deadline that ran out, a redirect refused by the URL
        validator, a bug in the caller. Without this the trial slot stays
        marked in flight and the circuit sits half-open forever, rejecting
        every request while never admitting another trial.
        """
        with self._lock:
            self._circuit(service).pop('trial_in_flight', None)

    def record_success(self, service: str) -> None:
        """Note that ``service`` answered."""
        with self._lock:
            circuit = self._circuit(service)
            circuit.pop('trial_in_flight', None)

            if circuit['state'] == HALF_OPEN:
                circuit['successes'] += 1
                if circuit['successes'] < self.success_threshold:
                    return
                self._transition(service, circuit, CLOSED)

            circuit['failures'] = 0
            circuit['successes'] = 0
            circuit['opened_at'] = None
            circuit['last_error'] = None

    def record_failure(self, service: str, error: object = None) -> None:
        """Note that ``service`` failed in a way that counts."""
        with self._lock:
            circuit = self._circuit(service)
            circuit.pop('trial_in_flight', None)
            circuit['failures'] += 1
            circuit['last_error'] = str(error) if error is not None else None

            # A failed trial call sends it straight back to OPEN: one success
            # is needed to close, but one failure is enough to re-open.
            if (circuit['state'] == HALF_OPEN
                    or circuit['failures'] >= self.failure_threshold):
                # A re-open from HALF_OPEN is not a state *change*, but it does
                # restart the timer, so the timestamp moves either way.
                self._transition(service, circuit, OPEN)
                circuit['state'] = OPEN
                circuit['opened_at'] = self._now()
                circuit['successes'] = 0

    # --- INTROSPECTION ---

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """State of every known service. For metrics and for ``remote doctor``."""
        with self._lock:
            return {
                service: {
                    'state': circuit['state'],
                    'failures': circuit['failures'],
                    'last_error': circuit['last_error'],
                }
                for service, circuit in self._circuits.items()
            }

    def reset(self, service: str | None = None) -> None:
        """Forget one service's circuit, or all of them."""
        with self._lock:
            if service is None:
                self._circuits.clear()
            else:
                self._circuits.pop(service, None)


class NullCircuitBreaker:
    """A breaker that never trips. Used when the feature is switched off."""

    failure_threshold = 0
    reset_timeout = 0.0

    def before_request(self, service: str) -> None:
        return

    def release(self, service: str) -> None:
        return

    def record_success(self, service: str) -> None:
        return

    def record_failure(self, service: str, error: object = None) -> None:
        return

    def state(self, service: str) -> str:
        return CLOSED

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {}

    def reset(self, service: str | None = None) -> None:
        return


# --- PROCESS-WIDE INSTANCE --------------------------------------------------

_shared_breaker: CircuitBreaker | None = None
_shared_breaker_lock = threading.Lock()


def _report_transition(service: str, old_state: str, new_state: str,
                       last_error: str | None) -> None:
    """Publish a circuit transition as a metric.

    `snapshot()` has always exposed this and nothing published it, so a circuit
    could sit open for half an hour with nobody the wiser.
    """
    from .observability import CIRCUIT_METRIC, get_instrumentation
    get_instrumentation().counter(CIRCUIT_METRIC, 1, {
        'server.address': service,
        'from': old_state,
        'to': new_state,
    })


def get_shared_breaker(failure_threshold: int = 5, reset_timeout: float = 30.0,
                       success_threshold: int = 1) -> CircuitBreaker:
    """Return the process-wide breaker, creating it on first use.

    Shared on purpose. Django builds one manager -- and so one backend -- per
    model, but "is the catalog service answering?" is a fact about the service,
    not about the model asking. Ten models pointing at one host must trip
    together or the breaker protects nothing.

    Configuration comes from whoever asks first; later callers get the existing
    instance. Per-backend tuning goes through the ``circuit_breaker`` argument.
    """
    global _shared_breaker
    if _shared_breaker is None:
        with _shared_breaker_lock:
            if _shared_breaker is None:
                _shared_breaker = CircuitBreaker(
                    failure_threshold=failure_threshold,
                    reset_timeout=reset_timeout,
                    success_threshold=success_threshold,
                    on_transition=_report_transition,
                )
    return _shared_breaker


def current_shared_breaker() -> CircuitBreaker | None:
    """The process-wide breaker if one exists, without creating it.

    For observers -- a metrics callback should report on the breaker the
    application built, never bring one into being as a side effect of being
    scraped.
    """
    return _shared_breaker


def reset_shared_breaker() -> None:
    """Drop the process-wide breaker. Intended for tests."""
    global _shared_breaker
    with _shared_breaker_lock:
        _shared_breaker = None
