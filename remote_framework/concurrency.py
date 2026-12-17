"""Doing several remote calls at once, and carrying the request's context along.

The deadline, the request context (tenant, user, correlation id), the trace
and the address pin all live in ``contextvar``\\ s. That is right within one
request and silently wrong the moment work leaves it: a
``ThreadPoolExecutor`` runs its tasks in a fresh context, so a call made there
has no deadline, no tenant and no trace -- it waits the full timeout, goes out
as nobody, and starts a new trace. Celery and RQ are worse, since the work
crosses a process.

- :func:`fan_out` runs callables concurrently in threads, each in a copy of
  the caller's context: the same deadline (one budget for all of them), the
  same tenant and correlation id, children of the same trace.
- :func:`gather` is the same for coroutines, where ``asyncio`` already copies
  the context; it exists so the two read alike.
- :func:`capture` and :func:`restore` carry the context across a task queue:
  capture it where the task is enqueued, restore it in the worker.

ADR-021 has the reasoning.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import Awaitable, Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

from .context import current_context, reset_context, set_context
from .deadlines import Deadline, current_deadline, reset_deadline, set_deadline
from .observability import TraceContext, current_trace, reset_trace, set_trace

#: Threads :func:`fan_out` uses when not told otherwise. Remote calls wait on
#: the network, not the CPU, so more threads than cores is the point; the cap
#: is what keeps one request from opening a hundred connections.
DEFAULT_WORKERS = 8

_T = TypeVar('_T')


def fan_out(*calls: Callable[[], _T], max_workers: int | None = None) -> list[_T]:
    """Run ``calls`` (callables taking no arguments) concurrently; their results, in order.

    Each runs in a copy of the caller's context, so every one of them is under
    the caller's deadline, tenant and trace. If any raises, the first
    exception (in argument order) is raised once all have finished: none is
    left running behind the caller's back.
    """
    if not calls:
        return []
    workers = min(max_workers or DEFAULT_WORKERS, len(calls))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(contextvars.copy_context().run, call) for call in calls]
        outcomes: list[tuple[bool, Any]] = []
        for future in futures:
            try:
                outcomes.append((True, future.result()))
            except BaseException as error:
                outcomes.append((False, error))
    for ok, value in outcomes:
        if not ok:
            raise value
    return [value for _, value in outcomes]


async def gather(*awaitables: Awaitable[_T]) -> list[_T]:
    """``asyncio.gather``, under the caller's context; the first error is raised."""
    return list(await asyncio.gather(*awaitables))


def capture(*, deadline: bool | float = True) -> dict[str, Any]:
    """The current context as a plain dict, to send with a task to a queue.

    What travels: the time left on the deadline (in milliseconds, since a
    monotonic clock means nothing in another process), the tenant, the user
    and the correlation id, and the trace. What does not: the context's
    backend overrides and extra headers, which can hold credentials and would
    then sit in the queue's storage. A worker that needs per-tenant backends
    rebuilds them from the tenant.

    ``deadline`` says what becomes of the request's deadline (P-11, ADR-044).
    ``True``, the default, carries the time it has left: right for work the
    request waits on, or that has to be done before its caller gives up.
    ``False`` leaves it behind, for deferred work that outlives the request
    (an email, a report, a cleanup), which would otherwise start out of time.
    A number of seconds gives the task a budget of its own, counted from when
    the worker restores it.

    Whatever can write to the queue can set these values: restore them only
    from a queue that only your services write to.
    """
    if deadline is not True and deadline is not False:
        if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                or not deadline > 0 or deadline == float('inf')):
            raise ValueError(f'capture(deadline=...) takes True, False or a positive '
                             f'number of seconds, not {deadline!r}')
    context = current_context()
    budget = current_deadline()
    trace = current_trace()
    captured = {
        'tenant': context.tenant,
        'user_id': context.user_id,
        'correlation_id': context.correlation_id,
        'deadline_ms': _deadline_ms(deadline, budget),
        'traceparent': None if trace is None else trace.to_header(),
        'tracestate': None if trace is None else (trace.state or None),
    }
    return {key: value for key, value in captured.items() if value is not None}


def _deadline_ms(deadline: bool | float, budget: Deadline | None) -> int | None:
    if deadline is False:
        return None
    if deadline is True:
        return None if budget is None else budget.remaining_ms()
    return int(deadline * 1000)


@contextlib.contextmanager
def restore(captured: Mapping[str, Any] | None) -> Iterator[None]:
    """Run the block under a context :func:`capture` produced. A worker's entry point.

    The deadline is re-anchored on this process's clock from the time that was
    left when the task was enqueued: the time spent in the queue is not
    counted, which is the only reading that cannot make a task fail for a
    clock it never saw. ``None`` or ``{}`` restores nothing.
    """
    captured = captured or {}
    context_token = set_context(current_context().merge(
        tenant=captured.get('tenant'), user_id=captured.get('user_id'),
        correlation_id=captured.get('correlation_id')))
    trace = TraceContext.from_header(captured.get('traceparent'),
                                     state=captured.get('tracestate') or '')
    trace_token = set_trace(trace) if trace is not None else None
    deadline_ms = captured.get('deadline_ms')
    deadline_token = (set_deadline(Deadline.after(max(deadline_ms, 0) / 1000))
                      if deadline_ms is not None else None)
    try:
        yield
    finally:
        if deadline_token is not None:
            reset_deadline(deadline_token)
        if trace_token is not None:
            reset_trace(trace_token)
        reset_context(context_token)


__all__ = ['DEFAULT_WORKERS', 'capture', 'fan_out', 'gather', 'restore']
