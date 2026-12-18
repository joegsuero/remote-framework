"""Undo steps that outlive the process that took them (P-13, ADR-041).

A serving hook that takes steps in other services -- reserve stock, authorize
a charge -- undoes them when the write fails. That undo lived only in the
process running the hook: if the process died between two steps, or the undo
itself failed (the other service down), the reservation or the charge stayed
behind and nothing gave it back.

Here each undo is recorded, as data, *before* the step it undoes::

    from remote_framework.saga import undo_step, undo_later

    @undo_step('release-stock', still_needed=lambda order, **_: not orders.exists(order))
    def release_stock(order, sku, quantity, idempotency_key):
        inventory.Stock.release(sku, quantity=quantity, idempotency_key=idempotency_key)

    def on_create(values):
        undo_later('release-stock', order=values['ref'], sku=values['sku'],
                   quantity=values['quantity'],
                   idempotency_key=attempt_key('release-stock'))
        inventory.Stock.reserve(...)
        yield values

- When the write is committed, the records are forgotten.
- When the hook or the write fails, the framework runs every recorded undo,
  under ``compensating()``, and forgets each one that succeeded. One that
  fails stays recorded.
- What stays recorded -- the process died, or an undo failed -- is run by
  ``remote reconcile`` (or :func:`reconcile`), once it is older than
  ``REMOTE_MODEL_UNDO_AFTER`` seconds. Before running it, reconcile asks
  ``still_needed`` with the same arguments: the process may have died after
  committing the write and before forgetting the record, and undoing a step
  of a write that holds (releasing the stock of a confirmed order) is worse
  than not undoing it.

An undo is recorded before its step is taken, so it can run for a step that
never happened (the call failed before reaching the other service): it must
be safe then, as a release of nothing is. Arguments are JSON; the undo is
named, not pickled, because whoever writes to the journal must not be able
to make this process run code.

The journal is ``REMOTE_MODEL_UNDO_JOURNAL``: the default keeps records in
this process, which survives a failed undo but not a dead process; name
``remote_framework.redis.RedisUndoJournal`` to survive both.
"""
from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from typing import Any, Protocol

from .effects import Call, Operation, is_async, on_loop, run_async, run_blocking
from .exceptions import ConfigurationError

logger = logging.getLogger('remote_framework')

__all__ = ['InMemoryUndoJournal', 'Reconciled', 'UndoJournal', 'aundo_later', 'areconcile',
           'reconcile', 'undo_later', 'undo_step']


class UndoJournal(Protocol):
    """Where recorded undos wait. ``data`` is a JSON-ready dict."""

    def add(self, entry_id: str, data: dict[str, Any]) -> None: ...

    def update(self, entry_id: str, data: dict[str, Any]) -> None: ...

    def remove(self, entry_id: str) -> None: ...

    def pending(self) -> dict[str, dict[str, Any]]: ...


class InMemoryUndoJournal:
    """Records in this process: they survive an undo that failed, not a dead process."""

    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}

    def add(self, entry_id: str, data: dict[str, Any]) -> None:
        self.entries[entry_id] = json.loads(json.dumps(data))

    def update(self, entry_id: str, data: dict[str, Any]) -> None:
        if entry_id in self.entries:
            self.entries[entry_id] = json.loads(json.dumps(data))

    def remove(self, entry_id: str) -> None:
        self.entries.pop(entry_id, None)

    def pending(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self.entries.items()}


@dataclasses.dataclass(frozen=True)
class _Step:
    undo: Callable[..., Any]
    still_needed: Callable[..., bool]


_STEPS: dict[str, _Step] = {}


def undo_step(name: str, *, still_needed: Callable[..., bool]
              ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register the function that undoes the step ``name``.

    ``still_needed`` takes the same arguments and answers whether the undo is
    still wanted when ``remote reconcile`` finds the record: ``False`` when
    the write it belonged to holds. It is required, because a process can die
    between committing a write and forgetting its record, and only the
    service knows how to tell (does the order exist?).
    """
    if not isinstance(name, str) or not name:
        raise TypeError('undo_step() takes the name of the step, such as "release-stock"')
    if not callable(still_needed):
        raise TypeError(f'undo_step({name!r}) needs still_needed=, a function that answers '
                        f'whether the undo is still wanted when reconcile finds it: the '
                        f'process may have died after the write was committed.')

    def register(undo: Callable[..., Any]) -> Callable[..., Any]:
        _STEPS[name] = _Step(undo, still_needed)
        return undo
    return register


_PENDING: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    'remote_framework_pending_undos', default=None)

_JOURNALS: dict[str, UndoJournal] = {}


def journal() -> UndoJournal:
    """The journal ``REMOTE_MODEL_UNDO_JOURNAL`` names, one per process."""
    from .config import SETTINGS, instance_from_setting
    path = str(SETTINGS.get_value('REMOTE_MODEL_UNDO_JOURNAL', None) or '')
    if path not in _JOURNALS:
        _JOURNALS[path] = (instance_from_setting('REMOTE_MODEL_UNDO_JOURNAL') if path
                           else InMemoryUndoJournal())
    return _JOURNALS[path]


def undo_later(name: str, /, **arguments: Any) -> str:
    """Record the undo of the step about to be taken, before taking it.

    Inside a serving hook only. Returns the record's id. Refused at once
    when ``name`` has no :func:`undo_step` or the arguments are not JSON,
    so the mistake shows on the first request and not on the first crash.
    A journal that cannot be written refuses the request before the step
    is taken. From an ``async`` hook, :func:`aundo_later` writes the journal
    without stopping the event loop.
    """
    pending, entry_id, data = _recording(name, arguments)
    journal().add(entry_id, data)
    pending.append(entry_id)
    return entry_id


async def aundo_later(name: str, /, **arguments: Any) -> str:
    """:func:`undo_later` for an ``async`` hook: the journal is written in a thread."""
    import asyncio
    pending, entry_id, data = _recording(name, arguments)
    await asyncio.to_thread(journal().add, entry_id, data)
    pending.append(entry_id)
    return entry_id


def _recording(name: str, arguments: dict[str, Any]
               ) -> tuple[list[str], str, dict[str, Any]]:
    pending = _PENDING.get()
    if pending is None:
        raise RuntimeError('undo_later() records the undo of a step a serving hook is about '
                           'to take, and no hook is running here.')
    if name not in _STEPS:
        raise LookupError(f'no undo_step({name!r}) is registered: decorate the function that '
                          f'undoes it, in a module the service imports.')
    step = _STEPS[name]
    if (is_async(step.undo) or is_async(step.still_needed)) and not on_loop():
        # Refused before the step is taken: recorded, its undo could only
        # fail when the write does, and the step would stay done.
        raise ConfigurationError(
            f'the undo step {name!r} is asynchronous, and this request is served '
            f'without an event loop to await it on. Serve the contract with asgi_app() '
            f'or contract_router(), or make the undo a plain function (ADR-045)')
    try:
        json.dumps(arguments)
    except (TypeError, ValueError) as error:
        raise TypeError(f'undo_later({name!r}) arguments must be JSON ({error}): they are '
                        f'kept until the undo runs, maybe in another process.') from None
    return pending, uuid.uuid4().hex, {'step': name, 'arguments': arguments,
                                       'recorded': time.time(), 'tries': 0}


@contextlib.contextmanager
def _collecting() -> Iterator[list[str]]:
    """The records one run of a hook makes, for :func:`_settle`."""
    recorded: list[str] = []
    token = _PENDING.set(recorded)
    try:
        yield recorded
    finally:
        _PENDING.reset(token)


def _settle(recorded: list[str], undo: bool) -> Operation[None]:
    """Forget the records of a committed write, or run and forget those of a failed one.

    Never raises: the write's own outcome is what the caller gets, and a
    record that could not be undone or forgotten is reconcile's.
    """
    if not recorded:
        return
    store = journal()
    if not undo:
        for entry_id in recorded:
            try:
                yield Call(store.remove, entry_id)
            except Exception as error:
                logger.warning('an undo record of a committed write was not forgotten '
                               '(%s); reconcile will ask still_needed before running it',
                               type(error).__name__)
        return
    from .deadlines import compensating
    entries = yield from _pending_safely(store)
    # The last step first, as a hook undoing by hand would.
    for entry_id in reversed(recorded):
        data = entries.get(entry_id)
        if data is None:
            continue
        with compensating():
            yield from _run(store, entry_id, data, ask=False)


def _pending_safely(store: UndoJournal) -> Operation[dict[str, dict[str, Any]]]:
    try:
        return (yield Call(store.pending))
    except Exception as error:
        logger.warning('the undo journal could not be read (%s); the undos of this write '
                       'wait for reconcile', type(error).__name__)
        return {}


def _run(store: UndoJournal, entry_id: str, data: Mapping[str, Any],
         ask: bool) -> Operation[str]:
    """Run one recorded undo: ``'undone'``, ``'not needed'`` or ``'failed'``.

    ``undo`` and ``still_needed`` may be coroutine functions, awaited when the
    request -- or :func:`areconcile` -- runs on an event loop (ADR-045).
    """
    step = _STEPS.get(str(data.get('step')))
    arguments = dict(data.get('arguments') or {})
    if step is None:
        logger.error('an undo record names step %r, which no undo_step registers in this '
                     'process; it is kept', data.get('step'))
        return 'failed'
    try:
        if ask and not (yield Call(step.still_needed, **arguments)):
            yield Call(store.remove, entry_id)
            return 'not needed'
        yield Call(step.undo, **arguments)
    except Exception as error:
        logger.warning('the undo %r failed (%s); it stays recorded for reconcile',
                       data.get('step'), type(error).__name__)
        try:
            yield Call(store.update, entry_id, dict(data, tries=int(data.get('tries', 0)) + 1))
        except Exception:
            pass        # the record stays as it was, which reconcile also finds
        return 'failed'
    try:
        yield Call(store.remove, entry_id)
    except Exception as error:
        logger.warning('the undo %r ran and its record was not forgotten (%s)',
                       data.get('step'), type(error).__name__)
    return 'undone'


@dataclasses.dataclass
class Reconciled:
    """What :func:`reconcile` did, by record."""

    undone: int = 0
    not_needed: int = 0
    failed: int = 0
    waiting: int = 0

    def as_dict(self) -> dict[str, int]:
        return dataclasses.asdict(self)


def reconcile(older_than: float | None = None, store: UndoJournal | None = None,
              dry_run: bool = False) -> Reconciled:
    """Run the recorded undos older than ``older_than`` seconds whose step is still needed.

    ``older_than`` defaults to ``REMOTE_MODEL_UNDO_AFTER`` (300): a record
    younger than that may belong to a write still running in another process.
    With an undo step that is a coroutine function, use :func:`areconcile`.
    """
    asynchronous = asynchronous_steps()
    if asynchronous and not dry_run:
        raise ConfigurationError(
            f'the undo steps {", ".join(asynchronous)} are asynchronous, and reconcile() '
            f'has no event loop to await them on. Use `await areconcile()`; '
            f'`remote reconcile` does (ADR-045)')
    return run_blocking(_reconcile(older_than, store, dry_run))


async def areconcile(older_than: float | None = None, store: UndoJournal | None = None,
                     dry_run: bool = False) -> Reconciled:
    """:func:`reconcile` on the running event loop: an ``async def`` undo or
    ``still_needed`` is awaited, a plain one runs in a thread (ADR-045)."""
    return await run_async(_reconcile(older_than, store, dry_run))


def asynchronous_steps() -> list[str]:
    """The registered undo steps that need an event loop, by name."""
    return sorted(name for name, step in _STEPS.items()
                  if is_async(step.undo) or is_async(step.still_needed))


def _reconcile(older_than: float | None, store: UndoJournal | None,
               dry_run: bool) -> Operation[Reconciled]:
    if older_than is None:
        from .config import SETTINGS
        older_than = float(SETTINGS.get_value('REMOTE_MODEL_UNDO_AFTER', 300.0) or 0.0)
    store = store if store is not None else journal()
    result = Reconciled()
    now = time.time()
    pending = yield Call(store.pending)
    for entry_id, data in sorted(pending.items(),
                                 key=lambda item: -float(item[1].get('recorded', 0))):
        if now - float(data.get('recorded', now)) < older_than:
            result.waiting += 1
            continue
        if dry_run:
            result.waiting += 1
            continue
        outcome = yield from _run(store, entry_id, data, ask=True)
        if outcome == 'undone':
            result.undone += 1
        elif outcome == 'not needed':
            result.not_needed += 1
        else:
            result.failed += 1
    return result
