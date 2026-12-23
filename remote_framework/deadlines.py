"""Deadlines: one budget for a whole call chain.

A timeout is per call. A deadline is per *operation*, and that difference is
the whole point.

``REMOTE_MODEL_TIMEOUT = 30`` does not mean a request finishes in 30 seconds.
It means each hop gets 30 seconds. A page that calls three services, each
retrying twice with backoff, is a two-minute page under a thirty-second
timeout -- and the user gave up long ago. Worse, every one of those services is
still working on an answer nobody will read, holding a worker thread each.

A deadline is an absolute point in time, carried through the call chain, that
answers "is it still worth doing this?". It shrinks as time passes, it clamps
every socket timeout under it, it cuts retries short when there is no room for
another attempt, and it travels to the callee so the callee can stop early too.

Usage::

    from remote_framework.deadlines import deadline

    with deadline(2.0):
        products = Product.objects.filter(active=True)
        prices = Price.objects.filter(sku__in=[p.sku for p in products])

Both calls share the two seconds. If listing products takes 1.9s, the price
lookup gets 0.1s, not another 30.

Nesting can only ever **shrink** the budget::

    with deadline(5.0):
        with deadline(30.0):   # still 5 seconds
            ...

which is what makes it safe to write ``with deadline(...)`` inside a function
without knowing who called it.

On the wire the budget travels as **remaining milliseconds**, not as an
absolute timestamp -- the same reason this library only reads the
delta-seconds form of ``Retry-After``. Two machines agreeing on the clock is an
assumption, and a wrong one is silently catastrophic; two machines agreeing on
how long a second is, is not.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any

from .exceptions import RemoteModelException

#: Default header carrying the remaining budget, in integer milliseconds.
#: There is no standard for this over HTTP; gRPC's ``grpc-timeout`` is the
#: closest thing, and it is relative for the same reason.
DEADLINE_HEADER = 'X-Request-Deadline-Ms'

_current_deadline: ContextVar[Deadline | None] = ContextVar('remote_framework_deadline',
                                                            default=None)


class DeadlineExceeded(RemoteModelException):
    """The budget ran out; the request was **not** sent.

    Deliberately not a :class:`~remote_framework.exceptions.RemoteConnectionError`,
    for the same reason :class:`~remote_framework.resilience.CircuitOpen` is
    not: nothing reached the network, so there is no ambiguity about
    server-side state.

    When a deadline expires *mid-flight* the caller does not see this. The
    socket timeout was already clamped to whatever was left, so the failure
    arrives as :class:`~remote_framework.exceptions.RemoteTimeout` -- and that
    one really is ambiguous, because the server may have done the work.
    """

    def __init__(self, message: str, deadline: Deadline | None = None,
                 overrun: float | None = None) -> None:
        #: The deadline that was already spent.
        self.deadline = deadline
        #: Seconds past it, at the moment of the refusal.
        self.overrun = overrun
        super().__init__(message)


class Deadline:
    """An absolute point in time by which an operation must be finished.

    Measured on a monotonic clock, so it survives NTP steps and daylight
    saving. ``time_source`` is injectable purely so tests do not have to sleep.
    """

    __slots__ = ('expires_at', '_now')

    def __init__(self, expires_at: float,
                 time_source: Callable[[], float] = time.monotonic) -> None:
        self.expires_at = expires_at
        self._now = time_source

    @classmethod
    def after(cls, seconds: float, time_source: Callable[[], float] = time.monotonic) -> Deadline:
        """A deadline ``seconds`` from now."""
        return cls(time_source() + seconds, time_source=time_source)

    def remaining(self) -> float:
        """Seconds left. Negative once it has passed."""
        return self.expires_at - self._now()

    def remaining_ms(self) -> int:
        """Seconds left, as the integer milliseconds that go on the wire.

        Rounded **down**: handing the callee a millisecond you no longer have
        is how a chain of services each overruns by a hair.
        """
        return max(0, int(self.remaining() * 1000))

    @property
    def expired(self) -> bool:
        return self.remaining() <= 0

    def check(self, operation: str | None = None) -> float:
        """Raise :class:`DeadlineExceeded` if there is no time left."""
        remaining = self.remaining()
        if remaining > 0:
            return remaining
        where = f" before {operation}" if operation else ''
        raise DeadlineExceeded(
            f"Deadline exceeded{where}: the budget ran out "
            f"{-remaining:.3f}s ago and the request was not sent.",
            deadline=self,
            overrun=-remaining,
        )

    def __repr__(self) -> str:
        return f'<Deadline remaining={self.remaining():.3f}s>'


def current_deadline() -> Deadline | None:
    """The deadline in force here, or ``None``."""
    return _current_deadline.get()


def remaining_time() -> float | None:
    """Seconds left on the current deadline, or ``None`` when there is none."""
    active = current_deadline()
    return None if active is None else active.remaining()


def set_deadline(new_deadline: Deadline | None) -> Token[Deadline | None]:
    """Install ``new_deadline``, keeping whichever budget is tighter.

    Returns a token for :func:`reset_deadline`. Prefer the :func:`deadline`
    context manager; this exists for callers that cannot use ``with``, such as
    middleware written the old way.

    A caller can always promise *less* time than it was given, and never more.
    Letting an inner scope extend the budget would mean a page with a 2-second
    SLA could be held for 30 by a library it happens to call.
    """
    if new_deadline is None:
        return _current_deadline.set(None)

    active = current_deadline()
    if active is not None and active.remaining() <= new_deadline.remaining():
        # Comparing remaining time, not `expires_at`: the two may be measured
        # on different clocks, and only the durations are comparable.
        return _current_deadline.set(active)
    return _current_deadline.set(new_deadline)


def reset_deadline(token: Token[Deadline | None]) -> None:
    """Undo a :func:`set_deadline`."""
    _current_deadline.reset(token)


@contextmanager
def deadline(budget: float | Deadline | None,
             time_source: Callable[[], float] = time.monotonic) -> Iterator[Deadline | None]:
    """Run the block under a budget, in seconds or as a :class:`Deadline`.

    ``None`` clears the deadline for the block -- for the background job that
    deliberately outlives the request that scheduled it.
    """
    if budget is None:
        new = None
    elif isinstance(budget, Deadline):
        new = budget
    else:
        new = Deadline.after(float(budget), time_source=time_source)

    token = set_deadline(new)
    try:
        yield current_deadline()
    finally:
        reset_deadline(token)


#: Seconds an undo gets when :func:`compensating` is not told otherwise.
DEFAULT_COMPENSATION_GRACE = 5.0


@contextmanager
def compensating(grace: float | None = None) -> Iterator[Deadline]:
    """Run the block that undoes work under a fresh budget of its own.

    Compensation runs exactly when something went wrong, and the usual thing
    to have gone wrong is time: the step after a reservation timed out, so
    the request's deadline is spent by the time the code that releases the
    reservation runs. Under that deadline the release is refused before it is
    sent ("the budget ran out ... and the request was not sent") and the
    reservation is never given back. This was found by a
    demo with its payments service stopped.

    The caller has given up by then; the undo is not for the caller, it is
    for the stock and the money. So the block gets ``grace`` seconds
    (``REMOTE_MODEL_COMPENSATION_GRACE``, default 5) from now, whatever was
    left of the request's budget -- the one place where an inner scope is
    allowed more time than its outer one, and bounded, so an undo against a
    dead service still ends. A serving hook's code after its ``yield`` already
    runs under it when the write fails; a hook that undoes its own earlier
    steps in an ``except`` before the ``yield`` wraps that undo::

        try:
            reservation = inventory.Stock.reserve(..., idempotency_key=attempt_key('reserve'))
            charge = payments.Charge.create(..., idempotency_key=attempt_key('charge'))
        except BaseException:
            with compensating():
                inventory.Stock.release(..., idempotency_key=attempt_key('release'))
            raise
    """
    if grace is None:
        from .config import SETTINGS
        grace = SETTINGS.get_value('REMOTE_MODEL_COMPENSATION_GRACE',
                                   DEFAULT_COMPENSATION_GRACE)
    budget = Deadline.after(max(0.0, float(grace)))
    # Set, not set_deadline(): set_deadline keeps the tighter of the two, and
    # the tighter one here is the deadline that already ran out.
    token = _current_deadline.set(budget)
    try:
        yield budget
    finally:
        _current_deadline.reset(token)


def clamp_timeout(timeout: float | None, operation: str | None = None) -> float | None:
    """The shorter of ``timeout`` and what is left of the deadline.

    Raises :class:`DeadlineExceeded` when nothing is left, rather than sending
    a request whose answer is already too late to use.
    """
    active = current_deadline()
    if active is None:
        return timeout
    remaining = active.check(operation)
    if timeout is None:
        return remaining
    return min(timeout, remaining)


def parse_deadline_header(value: Any,
                          time_source: Callable[[], float] = time.monotonic) -> Deadline | None:
    """Turn an inbound header into a :class:`Deadline`, or ``None``.

    Junk is ignored rather than rejected: a malformed header from an upstream
    service should degrade to "no deadline", not to a 400 on a request that was
    otherwise fine.
    """
    if not value:
        return None
    try:
        milliseconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(milliseconds):
        # "nan" is a number to float() and compares as neither more nor less
        # than anything, so it would win over this service's own ceiling.
        return None
    if milliseconds <= 0:
        # Already spent by the time it reached us. Zero, not negative: the
        # handler should refuse immediately, and it will.
        milliseconds = 0
    return Deadline.after(milliseconds / 1000.0, time_source=time_source)
