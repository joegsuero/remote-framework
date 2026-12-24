"""Many records of a resource written by one request, all of them or none.

What ``batch=`` in a contract turns on. The rules are the ones a single write
is served by -- the caller, the scope, the names and values the contract
allows, the hooks, the business errors -- asked of every record before any is
written, and the store writes them in one transaction
(:meth:`~remote_framework.handler.Store.write_many`). An error names its
record (``record 3: price``), counted from 0 as the caller sent them.

A create answers the records. An update and a delete answer how many were
written: a key no record has, or one of somebody else, is left out of that
number and is no error, as in the ``UPDATE`` and the ``DELETE`` of a database.

An action with ``batch=`` runs its one implementation on each record, and
answers for each. There a key no record has is a 404 and nothing is written:
whoever reserves five things has not reserved them with four.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .contract import ActionSpec
from .effects import Call, Operation
from .handler import (
    _REQUEST,
    Conflict,
    InvalidInput,
    NotFound,
    Write,
    _attempt,
    _decided,
    _dependencies,
    _fail_hook,
    _finish_hook,
    _from_wire,
    _LostRace,
    _start_hook,
    _Steps,
    _write_steps,
    named_errors,
    record_named,
)

if TYPE_CHECKING:
    from .handler import ResourceHandler
    from .scopes import Limits


def write(handler: ResourceHandler, operation: str | ActionSpec,
          body: Any) -> Operation[dict[str, Any] | None]:
    """Run ``operation`` on every record of ``body``; what the doors answer."""
    items = _items(handler, operation, body)
    if isinstance(operation, ActionSpec):
        return (yield from _act(handler, operation, items))
    limits = yield from handler._limits()
    if operation == 'create':
        records = yield from _create(handler, items, limits)
        return {'records': [handler._out(record) for record in records]}
    if operation == 'update':
        return {'count': (yield from _update(handler, items, limits))}
    return {'count': (yield from _delete(handler, items, limits))}


def _items(handler: ResourceHandler, operation: str | ActionSpec, body: Any) -> list[Any]:
    name = 'keys' if operation == 'delete' else 'records'
    most = operation.batch if isinstance(operation, ActionSpec) else handler.resource.batch
    if not isinstance(body, dict):
        raise InvalidInput({'non_field_errors': ['the body has to be a JSON object']})
    errors = {other: ['not a part of this batch'] for other in body if other != name}
    items = body.get(name)
    if not isinstance(items, list) or not 1 <= len(items) <= (most or 0):
        errors[name] = [f'a list of 1 to {most}'
                        + (f', and this one holds {len(items)}: send it in several'
                           if isinstance(items, list) and items else '')]
    if errors:
        raise InvalidInput(errors)
    return items or []


# --- the operations -----------------------------------------------------------

def _create(handler: ResourceHandler, items: list[Any],
            limits: Limits) -> Operation[list[dict[str, Any]]]:
    runs: list[_Run] = []
    errors: dict[str, list[str]] = {}
    for index, item in enumerate(items):
        try:
            values = yield from handler._in(limits.own(item), creating=True, partial=False,
                                            pk=None, limits=limits, check=False)
        except InvalidInput as error:
            errors.update(named_errors(index, error.errors))
            continue
        handler._owned(values, limits)
        runs.append(_Run(index, (dict(values),), _created(index)))
    if errors:
        raise InvalidInput(errors)
    return (yield from _together(handler, 'create', runs, _Names()))


def _created(index: int) -> Callable[[Any], Write]:
    return lambda values: Write(index, 'create', values=values)


def _update(handler: ResourceHandler, items: list[Any], limits: Limits) -> Operation[int]:
    key = handler.resource.pk
    changes: dict[Any, tuple[int, dict[str, Any]]] = {}
    errors: dict[str, list[str]] = {}
    for index, item in enumerate(items):
        try:
            pk = _key(handler, item.get(key.name) if isinstance(item, dict) else None)
            values = yield from handler._in(item, creating=False, partial=True, pk=pk,
                                            limits=limits, check=False)
            if pk in changes:
                # Which of the two would stand is the order they came in, and
                # one that decided on the other would never know.
                raise InvalidInput({key.name: [
                    f'also the key of record {changes[pk][0]}: name each once']})
            changes[pk] = index, values
        except InvalidInput as error:
            errors.update(named_errors(index, error.errors))
    if errors:
        raise InvalidInput(errors)
    hook, names = handler.hooks.get('update'), _Names()

    def run() -> Operation[int]:
        seen = (yield from _visible(handler, list(changes), limits)) \
            if hook is not None or limits.allowed else None
        runs = []
        for pk, (index, values) in changes.items():
            if seen is None:
                runs.append(_Run(index, (dict(values),), _changed(index, pk, None)))
            elif pk in seen:
                record = seen[pk]
                # As one update: a hook decided on the whole record, a scope
                # only on whose it is.
                expected = (handler._seen(record) if hook is not None
                            else {name: record.get(name) for name in limits.allowed})
                runs.append(_Run(index, (dict(record), dict(values)),
                                 _changed(index, pk, expected)))
        written = yield from _together(handler, 'update', runs, names)
        return sum(record is not None for record in written)
    return (yield from handler._retried('a batch', 'the update', run))


def _changed(index: int, pk: Any, expected: dict[str, Any] | None) -> Callable[[Any], Write]:
    return lambda values: Write(index, 'update', pk, values=values, expected=expected)


def _delete(handler: ResourceHandler, items: list[Any], limits: Limits) -> Operation[int]:
    keys: dict[Any, int] = {}
    errors: dict[str, list[str]] = {}
    for index, item in enumerate(items):
        try:
            keys.setdefault(_key(handler, item), index)
        except InvalidInput as error:
            errors.update(named_errors(index, error.errors))
    if errors:
        raise InvalidInput(errors)
    hook, names = handler.hooks.get('delete'), _Names()

    def run() -> Operation[int]:
        seen = (yield from _visible(handler, list(keys), limits)) \
            if hook is not None or limits.allowed else None
        # With a hook the record has to be there still: what the hook did for
        # its going (a refund) is undone if somebody else deleted it first.
        runs = [_Run(index, (dict(seen[pk]) if seen is not None else None,),
                     _deleted(index, pk, None if hook is None else {}))
                for pk, index in keys.items() if seen is None or pk in seen]
        return sum(bool(gone) for gone in (yield from _together(handler, 'delete', runs, names)))
    return (yield from handler._retried('a batch', 'the delete', run))


def _deleted(index: int, pk: Any, expected: dict[str, Any] | None) -> Callable[[Any], Write]:
    return lambda _: Write(index, 'delete', pk, expected=expected)


def _act(handler: ResourceHandler, spec: ActionSpec,
         items: list[Any]) -> Operation[dict[str, Any] | None]:
    key = handler.resource.pk.name
    asked: dict[Any, tuple[int, dict[str, Any]]] = {}
    errors: dict[str, list[str]] = {}
    for index, item in enumerate(items):
        try:
            pk = _key(handler, item.get(key) if isinstance(item, dict) else None)
            params = handler._params(spec, {name: value for name, value in item.items()
                                            if name != key})
            if pk in asked:
                # Each decides on the record as it was read: the second would
                # not know what the first did to it.
                raise InvalidInput({key: [
                    f'also the key of record {asked[pk][0]}: name each once']})
            asked[pk] = index, params
        except InvalidInput as error:
            errors.update(named_errors(index, error.errors))
    if errors:
        raise InvalidInput(errors)
    limits = yield from handler._limits()
    names = _Names()

    def run() -> Operation[tuple[dict[Any, dict[str, Any]], dict[Any, Any]]]:
        records = dict((yield from _visible(handler, list(asked), limits)))
        for pk, (index, _) in asked.items():
            if pk not in records:
                raise NotFound(f'record {index}: {handler._not_found()}')
        writes: list[Write] = []
        messages: dict[Any, Any] = {}
        for pk, (index, params) in asked.items():
            steps = _Steps()
            with names.of(index, steps), _dependencies():
                result = yield Call(handler.actions[spec.name], copy.deepcopy(records[pk]),
                                    **params)
                changes, messages[pk] = _decided(spec, result)
            steps.open = False
            if changes:
                writes.append(Write(index, 'update', pk, values=changes,
                                    expected=handler._seen(records[pk]), steps=steps.pending))
        if writes:
            written = yield from _stored(handler, writes)
            records.update((write.pk, record)
                           for write, record in zip(writes, written, strict=True))
        return records, messages
    records, messages = yield from handler._retried('a batch', spec.name, run)
    if spec.message is not None:
        return {'answers': [handler._answer(spec, messages[pk]) for pk in asked]}
    if spec.returns == 'nothing':
        return None
    return {'records': [handler._out(records[pk]) for pk in asked]}


def _key(handler: ResourceHandler, value: Any) -> Any:
    key = handler.resource.pk
    if value is None:
        raise InvalidInput({key.name: ['required: it says which record']})
    try:
        return _from_wire(key, value)
    except ValueError as error:
        raise InvalidInput({key.name: [str(error)]}) from error


def _visible(handler: ResourceHandler, pks: list[Any],
             limits: Limits) -> Operation[Mapping[Any, dict[str, Any]]]:
    """The records of ``pks`` this request may see, by key."""
    records = yield Call(handler.store.get_many, pks)
    return {record[handler.resource.pk.name]: record for record in records
            if limits.shows(record)}


# --- the hooks and the store --------------------------------------------------

@dataclass
class _Run:
    """One record on its way through a hook: what the hook is given, and the write
    its answer becomes."""

    index: int
    args: tuple[Any, ...]
    write: Callable[[Any], Write]


class _Names:
    """What :func:`attempt_key` and :func:`request_key` answer for each record.

    Its own for each: two records that reserve the same thing are two
    reservations, not a repeat of one. Kept while the batch is tried again
    after a race, unless the hooks undid their steps.
    """

    def __init__(self) -> None:
        self.attempts: dict[int, str] = {}
        self.request = _REQUEST.get()

    @contextlib.contextmanager
    def of(self, index: int, steps: _Steps) -> Iterator[None]:
        request = None if self.request is None else hashlib.sha256(
            f'{self.request}-{index}'.encode()).hexdigest()[:32]
        attempt = self.attempts.setdefault(index, uuid.uuid4().hex)
        with record_named(index), _attempt(request, attempt), _write_steps(steps):
            yield


def _together(handler: ResourceHandler, operation: str, runs: list[_Run],
              names: _Names) -> Operation[list[Any]]:
    """The hook around each of ``runs``, and one write of all of them in the middle.

    Every hook runs up to its ``yield`` before anything is written, so one
    that refuses its record leaves nothing behind: the hooks before it receive
    the error at their ``yield`` and undo their steps, the last one first, as
    they do when the store refuses the batch.
    """
    from . import saga
    if not runs:
        return []
    hook = handler.hooks.get(operation)
    if hook is None:
        return (yield from _stored(handler, [run.write(run.args[-1]) for run in runs]))

    waiting: list[tuple[_Run, Any, _Steps]] = []
    writes: list[Write] = []
    with saga._collecting() as recorded:
        try:
            for run in runs:
                steps = _Steps()
                with names.of(run.index, steps):
                    generator, values = yield from _start_hook(hook, run.args)
                    # In place before the write is made: from here on it is told
                    # of any failure.
                    waiting.append((run, generator, steps))
                    write = run.write(values)
                write.steps, steps.open = steps.pending, False
                writes.append(write)
            written = yield from _stored(handler, writes)
        except GeneratorExit:
            raise
        except BaseException as error:
            instead: BaseException | None = None
            for run, generator, steps in reversed(waiting):
                try:
                    with names.of(run.index, steps):
                        yield from _fail_hook(generator, error)
                except GeneratorExit:
                    raise
                except BaseException as raised:
                    # Its own error in place of this one, as a single write
                    # lets it; the rest of the hooks still have to undo.
                    instead = instead or raised
            if recorded or any(generator is not None for _, generator, _ in waiting):
                names.attempts.clear()
            yield from saga._settle(recorded, undo=True)
            if instead is not None:
                raise instead from error
            raise
        failed: BaseException | None = None
        for (run, generator, steps), record in zip(waiting, written, strict=True):
            try:
                with names.of(run.index, steps):
                    yield from _finish_hook(hook, generator, record)
            except GeneratorExit:
                raise
            except BaseException as raised:
                # Written already, as with one record: the rest of the hooks
                # still have their part to do.
                failed = failed or raised
        yield from saga._settle(recorded, undo=False)
        if failed is not None:
            raise failed
        return written


def _stored(handler: ResourceHandler, writes: list[Write]) -> Operation[list[Any]]:
    if any(write.steps for write in writes):
        handler._refuse_steps_apart()
    # By key, whatever order they came in: each write holds its row until the
    # last, so two batches that take the same rows in opposite orders would each
    # wait for the other, which a database ends by failing one of them.
    order = list(range(len(writes)))
    if all(write.pk is not None for write in writes):
        order.sort(key=lambda at: writes[at].pk)
    try:
        answers: list[Any] = yield Call(handler.store.write_many, [writes[at] for at in order])
    except Conflict as conflict:
        raise _LostRace(str(conflict)) from conflict
    back = dict(zip(order, answers, strict=True))
    return [back[at] for at in range(len(writes))]


__all__ = ['write']
