"""The request policy, written once, for any transport.

Everything the HTTP backend decides about a request that is not "how do these
bytes get there": retrying only what is safe to repeat, backing off with
jitter, the circuit breaker, the deadline, refreshing the credential after a
401, walking redirects and revalidating each hop, the span and the metrics.

It is written as a generator that **asks** for its two kinds of side effect
instead of performing them -- :class:`Send` ("send this and give me the
response") and :class:`Sleep` -- and :func:`drive` performs them. There are two
drivers over the same generator: a synchronous one over ``requests`` and the
asynchronous one of :mod:`remote_framework.backends.async_http`. The alternative,
two copies of this logic, is how sync and async halves of a library drift
apart, and every resilience test here would then cover only one of them.

What the policy reads from a response is the part ``requests`` and ``httpx``
share: ``status_code``, ``headers``, ``is_redirect`` and ``url``.
"""

from __future__ import annotations

import logging
import math
import random
import time
import uuid
from collections.abc import Awaitable, Callable, Generator, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import urljoin, urlparse

from .context import context_headers, current_context
from .deadlines import DeadlineExceeded, clamp_timeout, current_deadline, remaining_time
from .exceptions import (
    ConfigurationError,
    InvalidFilter,
    RealServiceCalled,
    RemoteAPIError,
    RemoteConnectionError,
    RemoteTimeout,
    SecurityError,
    UnresolvableHost,
)
from .logging import redact
from .observability import (
    CACHE_METRIC,
    DURATION_METRIC,
    RETRY_METRIC,
    Span,
    count,
    get_instrumentation,
)
from .read_cache import Keep, ReadCache, request_key
from .resilience import CircuitOpen, service_key
from .usage import READS_HEADER, reads_to_tell
from .wire import UNCHANGED_HEADER

if TYPE_CHECKING:
    from .security import IPAddress

# The same logger name as before the split, so existing log configuration
# and filters keep matching.
logger = logging.getLogger('remote_framework.http')

REMOTE_EXCEPTIONS = (RemoteConnectionError, RemoteAPIError, SecurityError,
                     CircuitOpen, DeadlineExceeded, InvalidFilter, RealServiceCalled)

#: Failures that retrying cannot fix, and that must reach the caller intact.
NON_RETRYABLE_EXCEPTIONS = (SecurityError, ConfigurationError, CircuitOpen,
                            DeadlineExceeded)

#: A response at or above this status counts as the service failing, not as the
#: service correctly refusing. A 404 must never open a circuit.
SERVER_ERROR_STATUS = 500


def _dependency_failed(response: Any) -> bool:
    """Whether the service said its 5xx is a dependency's, not its own.

    ``X-Remote-Dependency: failed``, sent by every HTTP door of this
    framework for a :class:`~remote_framework.handler.HandlerError` marked
    ``dependency``. The value is compared, not just the presence, so a proxy
    that echoes odd headers cannot switch the breaker off by accident.
    """
    headers = getattr(response, 'headers', None)
    if headers is None:
        return False
    value = headers.get('X-Remote-Dependency') or headers.get('x-remote-dependency')
    return isinstance(value, str) and value.strip().lower() == 'failed'

#: Redirect statuses where the follow-up request must become a GET without a
#: body, matching what browsers and `requests` do.
_REDIRECT_TO_GET_STATUSES = (301, 302, 303)

#: Methods whose repetition is safe by definition. A network failure tells you
#: nothing about whether the server processed the request, so retrying anything
#: else risks acting twice -- a timeout after a POST was handled creates a
#: second resource.
IDEMPOTENT_METHODS = frozenset(
    {'GET', 'HEAD', 'OPTIONS', 'TRACE', 'PUT', 'DELETE'})

#: A caller who sets this header asserts the server deduplicates by it, which
#: makes a non-idempotent method safe to retry. Every door of this library
#: does.
IDEMPOTENCY_KEY_HEADER = 'idempotency-key'

_T = TypeVar('_T')


def idempotency_headers(key: object = None, idempotent: bool = False) -> dict[str, str]:
    """The ``Idempotency-Key`` of one write: the caller's, a fresh one for an
    idempotent action, or none.

    One per call, the same across its retries: it is what lets the policy
    retry a POST, and the server answer the repeat without running it again.
    """
    if key is not None:
        return {'Idempotency-Key': str(key)}
    return {'Idempotency-Key': uuid.uuid4().hex} if idempotent else {}


# --- WHAT A TRANSPORT RAISES -----------------------------------------------

class TransportError(Exception):
    """A request that got no answer: refused, reset, unresolvable, TLS failure.

    Raised by a transport in place of its library's own exception, which it
    keeps as ``original``. The policy retries this, and only this, as a
    network failure.
    """

    def __init__(self, original: BaseException) -> None:
        super().__init__(str(original))
        self.original = original


class TransportTimeout(TransportError):
    """No answer in time. The server may still have done the work."""


# --- THE EFFECTS ------------------------------------------------------------

@dataclass(frozen=True)
class Send:
    """Send one request to ``url``, dialling one of the ``approved`` addresses.

    ``timeout`` is already clamped to the deadline. ``kwargs`` are what the
    transport passes on: headers, params, body, ``allow_redirects=False``.
    """

    method: str
    url: str
    approved: tuple[IPAddress, ...]
    timeout: float | None
    kwargs: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Sleep:
    """Wait ``seconds`` before the next attempt."""

    seconds: float


if TYPE_CHECKING:
    #: What a policy yields, and a ``perform`` is handed.
    Effect = Send | Sleep


def drive(policy: Generator[Effect, Any, _T], perform: Callable[[Effect], Any]) -> _T:
    """Run ``policy`` to completion, performing each effect with ``perform``.

    ``perform(effect)`` returns what the policy receives back -- the response
    for a :class:`Send`, ``None`` for a :class:`Sleep`. An exception it raises
    is thrown into the policy at the point that asked, exactly as if the
    policy had made the call itself, so its ``except`` clauses see it. The
    policy is never abandoned half-way: its ``finally`` blocks (the span, the
    duration metric, the breaker's half-open trial) always run.
    """
    try:
        effect = next(policy)
        while True:
            try:
                outcome = perform(effect)
            except BaseException as error:
                effect = policy.throw(error)
            else:
                effect = policy.send(outcome)
    except StopIteration as done:
        return done.value


async def drive_async(policy: Generator[Effect, Any, _T],
                      perform: Callable[[Effect], Awaitable[Any]]) -> _T:
    """:func:`~remote_framework.pipeline.drive`, awaiting each effect."""
    try:
        effect = next(policy)
        while True:
            try:
                outcome = await perform(effect)
            except BaseException as error:
                effect = policy.throw(error)
            else:
                effect = policy.send(outcome)
    except StopIteration as done:
        return done.value


def perform_blocking(send: Callable[[Send], Any]) -> Callable[[Effect], Any]:
    """A ``perform`` for :func:`drive` that sleeps for real and sends with ``send``."""
    def perform(effect: Effect) -> Any:
        if isinstance(effect, Sleep):
            time.sleep(effect.seconds)
            return None
        return send(effect)
    return perform


#: How many fakes of each service are open, by the service's name. Written by
#: :class:`remote_framework.testing.Fake`; empty in a process that runs no test.
#: Of the process and not of the context: a test client serves in a thread of its own.
FAKED: dict[str, int] = {}


class RequestPolicy:
    """The policy, as a mixin over the backend that holds its configuration.

    Reads from ``self``: ``config``, ``auth``, ``timeout``, ``max_retries``,
    ``max_redirects``, ``retry_backoff``, ``retry_backoff_max``,
    ``circuit_breaker``, ``_url_validator``, ``propagate_trace``,
    ``propagate_deadline``, ``deadline_header`` and
    ``_setup_session_headers()``.
    """

    # Declared, not set: the backend this is mixed into provides them.
    config: Any
    auth: Any
    timeout: float | None
    max_retries: int
    max_redirects: int
    retry_backoff: float
    retry_backoff_max: float
    circuit_breaker: Any
    _url_validator: Any
    propagate_trace: bool
    propagate_deadline: bool
    deadline_header: str
    read_cache: ReadCache | None = None
    #: The service whose section of ``REMOTE_SERVICES`` said where this goes, when
    #: nobody else did: what a client gets that was handed no backend.
    from_settings_of: str | None = None
    #: The service and version whose deprecated fields this tells the reads of
    #: (:mod:`remote_framework.usage`), when its records carry any.
    tells_reads_of: tuple[str, str] | None = None

    if TYPE_CHECKING:
        def _setup_session_headers(self) -> None: ...

    def _send_effect(self, method: str, url: str, approved: Iterable[IPAddress],
                     kwargs: Mapping[str, Any]) -> Send:
        """The :class:`Send` for one hop, with the timeout clamped to the deadline.

        The socket timeout is the smaller of ``self.timeout`` and what is left
        of the deadline. Without that clamp the deadline would be advisory: a
        30-second timeout under a 2-second budget still holds the thread for 30.
        """
        return Send(method, url, tuple(approved),
                    clamp_timeout(self.timeout, f"{method} {url}"), dict(kwargs))

    # --- HEADERS AND REDIRECTS ---

    def _ambient_headers(self, headers: Mapping[str, str] | None) -> Mapping[str, str] | None:
        """Add what the current request context contributes to ``headers``.

        Recomputed for every hop and every retry: the deadline value is what is
        left *now*, and a redirect chain can spend a meaningful part of it.
        Headers the caller passed explicitly win, since they were asked for.
        """
        ambient = context_headers(self.config)

        if self.propagate_trace:
            # Delegated to the sink: whoever mints span ids owns the header,
            # or the callee joins a trace tree the collector never saw.
            get_instrumentation().inject(ambient)

        active = current_deadline()
        if active is not None and self.propagate_deadline:
            ambient[self.deadline_header] = str(active.remaining_ms())

        if self.tells_reads_of is not None:
            ambient[READS_HEADER] = reads_to_tell(self.tells_reads_of)

        if not ambient:
            return headers
        return {**ambient, **(headers or {})}

    def _send(self, method: str, url: str, **kwargs: Any) -> Generator[Send, Any, Any]:
        """Send one request, following redirects only to validated destinations.

        `requests` follows redirects itself by default, and nothing revalidated
        where they led: a 302 to `http://169.254.169.254/` passed through every
        check the original URL had to clear. Redirects are disabled on the
        session and walked here instead, validating each hop.

        The socket timeout is the smaller of `self.timeout` and what is left of
        the deadline. Without that clamp the deadline would be advisory: a
        30-second timeout under a 2-second budget still holds the thread for 30.

        Each hop resolves its destination exactly once, and the connection is
        pinned to what that resolution returned. Validating a name and then
        letting the socket layer look it up again is a race an attacker who
        controls the name gets to win.
        """
        kwargs['allow_redirects'] = False
        kwargs['headers'] = self._ambient_headers(kwargs.get('headers'))
        response = yield self._send_effect(
            method, url, self._url_validator.approve(url), kwargs)

        for hop in range(self.max_redirects):
            location = response.headers.get('location')
            if not response.is_redirect or not location:
                return response

            # str(): requests gives a str, httpx a URL object.
            current = str(response.url)
            target = urljoin(current, location)
            try:
                approved = self._url_validator.approve_redirect(
                    target, from_url=current)
            except UnresolvableHost as e:
                # The first hop reached the server, so this is not the
                # "nothing was sent" of an unresolvable first hop: it is
                # retried like any other network failure, only when the
                # request is safe to repeat.
                raise TransportError(e) from e
            # A redirect's target is where presigned credentials travel.
            logger.debug("Redirect %d: %s %s -> %s",
                         hop + 1, method, redact(current), redact(target))

            method, kwargs = self._redirect_request(response, method, kwargs)
            kwargs['headers'] = self._ambient_headers(kwargs.get('headers'))
            response = yield self._send_effect(method, target, approved, kwargs)

        if response.is_redirect:
            raise RemoteConnectionError(
                f"Exceeded {self.max_redirects} redirects starting at "
                f"{method} {url}."
            )
        return response


    @staticmethod
    def _redirect_request(response: Any, method: str,
                          kwargs: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Adjust method and body for the next hop of a redirect."""
        if response.status_code in _REDIRECT_TO_GET_STATUSES and method != 'HEAD':
            # 303 mandates it; 301 and 302 do it by convention, and `requests`
            # behaves the same way.
            kwargs = {k: v for k, v in kwargs.items()
                      if k not in ('json', 'data', 'files')}
            return 'GET', kwargs
        return method, kwargs

    # --- RETRIES ---

    @staticmethod
    def is_retryable(method: str, headers: Iterable[str] | None = None) -> bool:
        """Whether repeating ``method`` after a network failure is safe.

        A timeout says nothing about whether the server processed the request.
        Repeating a ``POST`` on that basis is how one order becomes two, so
        writes are not retried unless the caller supplies an
        ``Idempotency-Key``, which asserts the server deduplicates by it.
        """
        if any(key.lower() == UNCHANGED_HEADER.lower() for key in (headers or {})):
            # Written by a first try whose answer was lost, the record no
            # longer holds what was read, and the repeat would be told that
            # somebody else changed it.
            return False
        if method.upper() in IDEMPOTENT_METHODS:
            return True
        return any(key.lower() == IDEMPOTENCY_KEY_HEADER
                   for key in (headers or {}))

    @staticmethod
    def _retry_after_seconds(response: Any) -> float | None:
        """The server's own `Retry-After`, in seconds, when it sent one.

        Only the delta-seconds form is read; an HTTP-date needs clock
        agreement this library has no way to check.
        """
        raw = response.headers.get('retry-after')
        if not raw:
            return None
        try:
            seconds = float(raw.strip())
        except (TypeError, ValueError):
            return None
        # "inf" and "nan" are floats too, and no time to wait.
        return max(0.0, seconds) if math.isfinite(seconds) else None

    def _retry_delay(self, attempt: int) -> float:
        """Full-jitter exponential backoff, in seconds.

        The delay is drawn uniformly from ``[0, base]`` rather than being the
        base itself: fixed backoff re-synchronises every client that failed
        together, which is a retry storm with extra steps.
        """
        base = min(self.retry_backoff * (2 ** attempt), self.retry_backoff_max)
        return random.uniform(0, base)

    def _policy(self, method: str, url: str, keep: Keep | None = None,
                **kwargs: Any) -> Generator[Effect, Any, Any]:
        """The answer to a request: one kept from before, if ``keep`` says that this
        read has one that is still good, or the one :meth:`_asked` gets."""
        if FAKED:
            # Before the kept answers: one of the real service is no better.
            self._refuse_beside_a_fake(method, url)
        if self.read_cache is None:
            return (yield from self._asked(method, url, **kwargs))
        if method != 'GET':
            # Whatever it changes, and even if it seems to fail: an answer lost
            # on the way back may be of a write that was done.
            try:
                return (yield from self._asked(method, url, **kwargs))
            finally:
                self.read_cache.clear()
        key = None if keep is None else self._read_key(method, url, kwargs)
        if keep is None or key is None:
            return (yield from self._asked(method, url, **kwargs))
        kept = None if keep.fresh else self.read_cache.get(key)
        count(CACHE_METRIC, {'server.address': service_key(url),
                             'outcome': 'miss' if kept is None else 'hit'})
        if kept is not None:
            return kept
        began = self.read_cache.begin()
        response = yield from self._asked(method, url, **kwargs)
        if response.status_code == 200:
            self.read_cache.keep(key, response, keep.seconds, began)
        return response

    def _refuse_beside_a_fake(self, method: str, url: str) -> None:
        """:class:`RealServiceCalled` when a fake of this backend's service is open.

        One given its own address, a fake's included, goes where it was told.
        """
        service = self.from_settings_of
        if service is None or service not in FAKED:
            return
        raise RealServiceCalled(
            f'{method} {redact(url)} was about to leave for the real {service!r}, while a '
            f'fake of it is open. Nothing was sent. `with fake(...) as {service}:` replaces '
            f'the RemoteModels of the service, and this client is not one. Put the fake in '
            f'its place too: app.dependency_overrides[...] in FastAPI, remote.override(...) '
            f'in Flask, or the fake\'s own client() or async_client() wherever the code '
            f'keeps its client. The guide shows each under "Testing your own service".')

    def _read_key(self, method: str, url: str, kwargs: Mapping[str, Any]) -> str | None:
        """What tells this read from any other, whoever it is for included."""
        session = getattr(self, 'session', None)
        if getattr(session, 'auth', None) not in (None, getattr(self, 'signer', None)):
            # A session that signs in by itself, when the request is prepared: who
            # it does it as cannot be known here.
            return None
        asking = {**kwargs, 'headers': dict(kwargs.get('headers') or {})}
        self.auth.authenticate_request(asking)
        context = current_context()
        headers = {str(name).lower(): str(value) for name, value in {
            **dict(getattr(session, 'headers', None) or {}), **context.headers,
            **asking['headers']}.items()}
        # Not the correlation id, which is another in every request and changes no
        # answer. The user and the tenant even where they are not sent on.
        return request_key(method, url, asking, [
            context.tenant, context.user_id, sorted(headers.items()),
            sorted((c.domain, c.name, c.value) for c in getattr(session, 'cookies', None) or ())])

    def _asked(self, method: str, url: str, **kwargs: Any) -> Generator[Effect, Any, Any]:
        """Send a request through the circuit breaker, retrying if allowed.

        A generator: it yields :class:`Send` and :class:`Sleep` and is driven
        by :func:`drive`, which is what lets one policy serve a synchronous
        and an asynchronous transport.

        The gate is checked once per logical request, not once per attempt: the
        retry budget and the breaker measure different things, and letting
        retries multiply the failure count would trip the circuit N times
        faster than the configured threshold says.
        """
        service = service_key(url)
        instrumentation = get_instrumentation()

        # The span wraps the whole logical request, retries included: "how long
        # did this take to answer" is the question a caller has, and three
        # attempts of one request are one answer.
        with instrumentation.start_span(
                f'{method} {service}',
                {'http.request.method': method,
                 'server.address': service,
                 # Path only, never the query string: an API that takes a token
                 # as a query parameter would put it in the trace otherwise.
                 'url.path': urlparse(url).path},
        ) as span:
            started = time.monotonic()
            error_type = None
            try:
                return (yield from self._guarded_request(method, url, service,
                                                         span, **kwargs))
            except BaseException as e:
                # The span learns this from `__exit__`, which runs *after* this
                # `finally`. Reading it off the span here would label every
                # failed request as a successful one.
                error_type = type(e).__name__
                raise
            finally:
                # `url.path` is deliberately dropped: a metric label is a time
                # series, and one per URL is how a metrics backend falls over.
                attributes = {k: v for k, v in span.attributes.items()
                              if k != 'url.path'}
                if error_type is not None:
                    attributes['error.type'] = error_type
                instrumentation.histogram(
                    DURATION_METRIC, time.monotonic() - started, attributes)

    def _guarded_request(self, method: str, url: str, service: str, span: Span,
                         **kwargs: Any) -> Generator[Effect, Any, Any]:
        """The breaker gate and the retry budget, with the span kept honest."""
        # The deadline is checked before the gate, not after: a request that is
        # already too late must not consume the breaker's single half-open
        # trial, which is the one chance a recovering service gets.
        active = current_deadline()
        if active is not None:
            active.check(f"{method} {url}")

        self.circuit_breaker.before_request(service)

        try:
            response = yield from self._attempt_with_retries(
                method, url, span=span, **kwargs)
        except RemoteConnectionError as e:
            # The transport failed. That is the service being unreachable,
            # which is exactly what the breaker exists to notice.
            self.circuit_breaker.record_failure(service, e)
            raise
        except BaseException:
            # Ran out of budget, refused a redirect, or hit a bug here. None of
            # that is evidence about the remote host, so it must not count as a
            # failure -- but the half-open trial still has to be given back, or
            # the circuit stays half-open forever with a trial that never lands.
            self.circuit_breaker.release(service)
            raise

        span.set_attribute('http.response.status_code', response.status_code)

        if response.status_code >= SERVER_ERROR_STATUS and _dependency_failed(response):
            # The service is up and says a dependency of its own failed -- its
            # Redis, a service behind it. Counting that against it kept the
            # circuit open after the dependency came back: it is
            # neither a failure of this service nor a success.
            self.circuit_breaker.release(service)
        elif response.status_code >= SERVER_ERROR_STATUS:
            # A 5xx is the service failing. A 4xx is the service working and
            # saying no, and must not count -- otherwise one client sending bad
            # input takes a healthy service offline for everybody.
            self.circuit_breaker.record_failure(
                service, f"HTTP {response.status_code}")
        else:
            self.circuit_breaker.record_success(service)

        return response

    def _attempt_with_retries(self, method: str, url: str, span: Span | None = None,
                              **kwargs: Any) -> Generator[Effect, Any, Any]:
        """Execute request with retries and authentication handling."""
        span = span if span is not None else Span('unrecorded')
        # Whether this request may be repeated is decided from the headers the
        # caller supplied, before auth adds any of its own: an `Idempotency-Key`
        # is the caller's assertion, and nothing here should be able to create
        # one by accident.
        # A network failure may or may not have reached the server, so only
        # safely repeatable requests get more than one attempt. A 401 is
        # different -- the server answered, and answered "no" -- so an auth
        # refresh is always worth one more try, whatever the method.
        network_attempts = (self.max_retries + 1
                            if self.is_retryable(method, kwargs.get('headers'))
                            else 1)
        auth_retries_left = self.max_retries

        attempt = 0
        while True:
            try:
                # 1. Pre-check auth expiry and refresh if needed
                if self.auth.is_expired():
                    logger.debug("Auth expired, refreshing before request.")
                    self.auth.refresh_auth()
                    self._setup_session_headers()  # Update headers in session

                # Applied on every attempt, not once before the loop. A
                # request-level header wins over a session one, so applying it
                # once meant that after a 401 the credential was refreshed and
                # then the *old* one was sent again -- making the whole
                # refresh-and-retry path do nothing but spend an attempt.
                self.auth.authenticate_request(kwargs)

                logger.debug("%s %s (attempt %d/%d)",
                             method, redact(url), attempt + 1, network_attempts)

                response = yield from self._send(method, url, **kwargs)

                logger.debug("%s %s -> %d", method, redact(url), response.status_code)

                # 2. Post-check auth expiry (e.g., 401 response)
                if response.status_code == 401 and auth_retries_left > 0:
                    auth_retries_left -= 1
                    logger.warning(
                        "Received 401 on %s %s, refreshing auth.", method, redact(url))
                    self.auth.refresh_auth()  # Attempt refresh
                    self._setup_session_headers()
                    continue  # Retry request, without consuming a network try

                # 3. A keyed write whose first copy is still running (KeyInUse).
                # The server waited for it as long as it could and
                # says when to ask again: asking again gets the first copy's
                # answer, where giving up hands the caller an error for work
                # that goes on to complete -- a charge with no order behind
                # it. A 409 without Retry-After is
                # a Conflict, which waiting does not change, and is returned.
                if response.status_code == 409 and attempt + 1 < network_attempts \
                        and self._keyed(kwargs.get('headers')):
                    wait = self._retry_after_seconds(response)
                    if wait is not None and (yield from self._wait_for_key(wait)):
                        attempt += 1
                        span.set_attribute('http.request.resend_count', attempt)
                        logger.info("%s %s: the first request with this Idempotency-Key "
                                    "is still running; asking again in %.1fs",
                                    method, redact(url), wait)
                        continue

                return response

            except UnresolvableHost as e:
                # The name did not resolve, so nothing was sent: a stopped
                # service, whose name leaves DNS with its container.
                # Asking again is safe for any
                # method, since the server never saw the first try; the
                # error that ends the tries is a RemoteConnectionError, which
                # the breaker counts and a serving hook answers with a 503.
                attempt += 1
                span.set_attribute('http.request.resend_count', attempt)
                logger.warning("%s %s: %s (attempt %d/%d)", method, redact(url),
                               redact(str(e)), attempt, self.max_retries + 1)
                if attempt > self.max_retries or \
                        not (yield from self._sleep_before_retry(attempt)):
                    raise

            except NON_RETRYABLE_EXCEPTIONS:
                # A refused destination stays refused. Retrying a security
                # decision only turns one blocked request into N, and wrapping
                # it in RemoteConnectionError hides why it was refused.
                raise

            except TransportError as e:
                attempt += 1
                span.set_attribute('http.request.resend_count', attempt)
                get_instrumentation().counter(RETRY_METRIC, 1, {
                    'http.request.method': method,
                    'server.address': service_key(url),
                    # The library's own type (ConnectionError, ReadTimeout),
                    # which is what a dashboard already filters on.
                    'error.type': type(e.original).__name__,
                })
                logger.warning(
                    "Network error on %s %s (attempt %d/%d): %s",
                    method, redact(url), attempt, network_attempts, redact(str(e))
                )
                # A timeout gets its own type: unlike a refused connection, it
                # leaves open the possibility that the server did the work and
                # only lost the race to answer.
                error_class = (RemoteTimeout if isinstance(e, TransportTimeout)
                               else RemoteConnectionError)
                # Chained to the library's exception, not to the wrapper: that
                # is the one with the detail somebody debugging needs.
                if attempt >= network_attempts:
                    raise error_class(self._exhausted_message(
                        method, url, network_attempts, e,
                        retryable=self.is_retryable(method, kwargs.get('headers')))
                    ) from e.original
                if not (yield from self._sleep_before_retry(attempt)):
                    raise error_class(
                        self._out_of_budget_message(method, url, attempt, e)
                    ) from e.original

            except Exception as e:
                attempt += 1
                if attempt >= network_attempts:
                    raise RemoteConnectionError(
                        f"Unexpected error during request to {method} {url}: {e}"
                    ) from e
                if not (yield from self._sleep_before_retry(attempt)):
                    raise RemoteConnectionError(
                        self._out_of_budget_message(method, url, attempt, e)
                    ) from e

    @staticmethod
    def _keyed(headers: Iterable[str] | None) -> bool:
        return any(key.lower() == IDEMPOTENCY_KEY_HEADER for key in (headers or {}))

    def _wait_for_key(self, wait: float) -> Generator[Sleep, Any, bool]:
        """Sleep the server's ``Retry-After``, capped; ``False`` when the
        deadline leaves no room to ask again after it."""
        wait = min(wait, self.retry_backoff_max)
        remaining = remaining_time()
        if remaining is not None and remaining <= wait:
            return False
        yield Sleep(wait)
        return True

    def _sleep_before_retry(self, attempt: int) -> Generator[Sleep, Any, bool]:
        """Back off before the next attempt.

        A generator, like everything that may wait. Returns ``False`` when the
        deadline leaves no room for one -- sleeping
        out the remainder of a budget only to fail is worse than failing now,
        because the caller could have been doing something else.
        """
        delay = self._retry_delay(attempt)
        remaining = remaining_time()
        if remaining is not None and remaining <= delay:
            return False
        logger.debug("Backing off %.3fs before retry %d", delay, attempt + 1)
        yield Sleep(delay)
        return True

    @staticmethod
    def _out_of_budget_message(method: str, url: str, attempts: int,
                               error: BaseException) -> str:
        """Why the retries stopped early. The transport error is still the type.

        Not a `DeadlineExceeded`: something *was* sent, so whether the server
        acted on it is unknown, and that ambiguity is what the connection-error
        family means. `DeadlineExceeded` promises the opposite.
        """
        return (f"Network error on {method} {url} after {attempts} "
                f"attempt(s): {error}. Not retried again: the deadline leaves "
                f"less time than the backoff would take.")

    def _exhausted_message(self, method: str, url: str, attempts: int, error: BaseException,
                           retryable: bool = False) -> str:
        if attempts == 1 and retryable:
            # One attempt because retries are off, not because of the method.
            # Telling someone their GET "is not idempotent" sends them looking
            # for a problem in the wrong place.
            return (f"Network error on {method} {url}: {error}. Not retried: "
                    f"REMOTE_MODEL_MAX_RETRIES is 0.")
        if attempts == 1:
            return (
                f"Network error on {method} {url}: {error}. Not retried: "
                f"{method} is not idempotent, and a network failure does not "
                f"say whether the server processed it. Send an "
                f"'Idempotency-Key' header to make this request retryable."
            )
        return (f"Network error after {attempts} attempts for "
                f"{method} {url}: {error}")
