"""Serving a contract without a web framework: the handler and its stores.

A :class:`ResourceHandler` is everything a server for one resource decides that
is not HTTP and not storage: what a list request may ask (read by the REST
binding into a :class:`~remote_framework.binding.rest.Query`), how big a page
is, what a write must carry and what it may not, what each value
looks like on the wire, and that no record breaking the contract is ever sent.
It takes and returns plain Python: decoded JSON in, JSON-ready dicts out.

Storage is a :class:`Store`, a five-method protocol, so the same handler
serves a Django table (``remote_framework.server.DjangoStore``), an in-memory
list (:class:`MemoryStore`, which is what the generated fakes run on), or
anything else. A web framework adapter -- DRF today, ASGI and WSGI next --
only turns a request into one of these calls and the result into a response.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import contextvars
import copy
import dataclasses
import datetime
import decimal
import enum
import hashlib
import hmac
import inspect
import itertools
import json
import logging
import random
import threading
import time
import uuid
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeVar

from .binding.rest import Query, comparable, cursor_after, parse_value
from .context import current_caller, current_context
from .contract import (
    DomainError,
    FieldSpec,
    ResourceSpec,
    constraint_problem,
    contract_of,
    count_problem,
)
from .deadlines import compensating, remaining_time
from .effects import Call, Operation, Resume, Wait, is_async, run_async, run_blocking
from .exceptions import ConfigurationError
from .openapi import batched
from .scopes import Limits, Scope
from .wire import UNCHANGED_HEADER, record_problems, value_problem

if TYPE_CHECKING:
    from .binding.rest import Condition
    from .contract import ActionSpec, ErrorSpec, MessageSpec, ServiceSpec
    from .usage import Usage

    #: A record as a store keeps it: contract field name -> Python value.
    _Record = dict[str, Any]
    _Write = Callable[[_Record], Generator[Any, Any, _Record]]
    from .effects import RunSync

_T = TypeVar('_T')

logger = logging.getLogger('remote_framework.server')


# --- WHAT A HANDLER RAISES ----------------------------------------------------

class HandlerError(Exception):
    """Something a server answers with an error status. ``status`` is the HTTP one."""

    status: int = 500

    #: Seconds after which the same request may succeed, sent as ``Retry-After``
    #: by every HTTP door; ``None`` for a refusal that waiting does not change.
    retry_after: float | None = None

    #: The failure is of something this service depends on -- another
    #: service, its Redis -- and not of this service, which is up and
    #: answering. HTTP doors say so with ``X-Remote-Dependency: failed``, and
    #: the caller's circuit breaker does not count it against this service.
    dependency: bool = False

    def body(self) -> dict[str, Any]:
        """The JSON every HTTP door answers it with."""
        return {'detail': str(self)}


class NotFound(HandlerError):
    """No record has that key."""

    status = 404


class InvalidInput(HandlerError):
    """A request the contract refuses; ``errors`` maps a field or parameter to messages."""

    status = 400

    def __init__(self, errors: dict[str, list[str]]) -> None:
        super().__init__('; '.join(f'{k}: {" ".join(v)}' for k, v in errors.items()))
        self.errors = errors

    def body(self) -> dict[str, Any]:
        return self.errors


class BusinessError(HandlerError):
    """A :class:`~remote_framework.DomainError` the operation declares, on its way out.

    What the doors answer: the status, the message, and ``code`` and ``data``,
    which is what the client builds the same exception from.
    """

    def __init__(self, status: int, message: str, code: str, data: dict[str, Any]) -> None:
        super().__init__(message)
        self.status, self.code, self.data = status, code, data

    def body(self) -> dict[str, Any]:
        return {'detail': str(self), 'code': self.code, 'data': self.data}


class NotAuthenticated(HandlerError):
    """A 401: the contract names who may call this, and the request is from nobody."""

    status = 401


class NotAllowed(HandlerError):
    """A 403: the caller is authenticated, and not one the contract allows here."""

    status = 403


class Conflict(HandlerError):
    """The record changed between reading it and writing it; nothing was written.

    A 409. Raised by a conditional :meth:`Store.update` whose ``expected``
    values no longer hold, and by :meth:`ResourceHandler.act` when that kept
    happening for every attempt it makes.
    """

    status = 409


class _LostRace(Conflict):
    """The store's conditional write found another record than the one that was read.

    Only this makes a read-decide-write run again. A :class:`Conflict` an action
    or a hook raises is its decision, and running it again would only repeat it.
    """

    #: A hook ran and undid its steps, so the next run takes them again, under
    #: other keys: the ones of this run are answered with what was undone.
    undone = False


class StillReferenced(HandlerError):
    """A 409: the record was not deleted, because others in the database point at it.

    Not a :class:`Conflict`, which a hook's write is run again after: it would
    only be refused again.
    """

    status = 409


class KeyInUse(HandlerError):
    """A 409: a request with this ``Idempotency-Key`` is still running.

    Only once the server has waited for that request as long as it may.
    It carries ``Retry-After``, which is what tells a client this 409, unlike a
    :class:`Conflict`, goes away by itself: the client's retry policy repeats a
    keyed request on it, and gets the first request's answer.
    """

    status = 409
    retry_after = 1.0


class KeyReused(HandlerError):
    """A 422: this ``Idempotency-Key`` was sent with another request."""

    status = 422


class ContractViolation(HandlerError):
    """The service produced a record that breaks its own contract, and did not send it.

    A 500: the fault is the server's, and sending the record would only move
    the failure to a client that cannot see why. Details go to the log, never
    the values.
    """

    status = 500


# --- WIRE FORMS ---------------------------------------------------------------

def to_wire(spec: FieldSpec, value: Any) -> Any:
    """A stored value in its JSON form."""
    if value is None:
        return None
    if spec.many:
        return [_one_to_wire(spec, item) for item in value]
    return _one_to_wire(spec, value)


def _one_to_wire(spec: FieldSpec, value: Any) -> Any:
    if spec.message is not None:
        return _message_to_wire(spec.message, value)
    if isinstance(value, enum.Enum):
        value = value.value
    if spec.type is decimal.Decimal:
        return str(value)
    if spec.type is datetime.datetime:
        # A trailing Z rather than +00:00 for UTC: the form DRF writes, so a
        # client cannot tell which server answered.
        text = value.isoformat()
        return text[:-6] + 'Z' if text.endswith('+00:00') else text
    if spec.type in (datetime.date, uuid.UUID):
        return value.isoformat() if spec.type is datetime.date else str(value)
    return value


def _message_to_wire(message: MessageSpec, value: Any) -> Any:
    if hasattr(value, 'as_dict'):
        value = value.as_dict()       # a Message instance, from an implementation
    if not isinstance(value, dict):
        return value                  # left for the check of the answer to name
    return {field.name: to_wire(field, value.get(field.name)) for field in message.fields}


def _undeclared(names: Iterable[str], specs: Iterable[FieldSpec],
                what: str) -> dict[str, list[str]]:
    """What a write says of the names it carries that ``specs`` does not declare.

    Refused and not ignored: the caller would take a record answered without
    the value for one that holds it. It is a typo, or a client newer than this
    service, and either has to be known.
    """
    declared = {spec.name for spec in specs}
    return {name: [f'not {what} in this service'] for name in names if name not in declared}


def _from_wire(spec: FieldSpec, value: Any) -> Any:
    """A value received in a request body, as the stored Python type, or ValueError."""
    if spec.many:
        if not isinstance(value, list):
            raise ValueError('not a list')
        if any(item is None for item in value):
            raise ValueError('a list cannot hold null')
        problem = count_problem(spec, len(value))
        if problem:
            raise ValueError(problem)
        if spec.message is None:
            return [_one_from_wire(spec, item) for item in value]
        parsed: list[Any] = []
        for index, item in enumerate(value):
            try:
                parsed.append(_one_from_wire(spec, item))
            except ValueError as error:
                # Which line of the order, not only what is wrong with it.
                raise ValueError(f'element {index}: {error}') from None
        return parsed
    return _one_from_wire(spec, value)


def _message_from_wire(message: MessageSpec, value: Any) -> dict[str, Any]:
    """A message from a request body: a dict of Python values, or ValueError
    naming every field of it that was refused.

    A key it does not declare is refused, as a write refuses one.
    """
    if hasattr(value, 'as_dict'):
        value = value.as_dict()
    if not isinstance(value, dict):
        raise ValueError(f'not a JSON object, as a {message.name} is')
    parsed: dict[str, Any] = {}
    problems = [f'{name}: {why}' for name, (why,) in _undeclared(
        value, message.fields, f'a field of {message.name}').items()]
    for field in message.fields:
        if value.get(field.name) is None:
            if field.name not in value and field.has_default:
                parsed[field.name] = field.default
            elif field.nullable:
                parsed[field.name] = None
            else:
                problems.append(f'{field.name}: ' + (
                    'may not be null' if field.name in value else 'required'))
            continue
        try:
            parsed[field.name] = _from_wire(field, value[field.name])
        except ValueError as error:
            problems.append(f'{field.name}: {error}')
    if problems:
        raise ValueError('; '.join(problems))
    return parsed


def from_json(spec: FieldSpec, value: Any) -> Any:
    """A value read back from its JSON form, without judging it: from a JSON
    column a store wrote, or from an answer the server already checked."""
    if value is None:
        return None
    if spec.many:
        return [_one_from_json(spec, item) for item in value]
    return _one_from_json(spec, value)


def _one_from_json(spec: FieldSpec, value: Any) -> Any:
    if spec.message is not None:
        if not isinstance(value, dict):
            return value
        return {field.name: from_json(field, value.get(field.name))
                for field in spec.message.fields}
    if isinstance(value, str) and spec.type is not str:
        return parse_value(spec, value)
    return value


def _one_from_wire(spec: FieldSpec, value: Any) -> Any:
    if spec.message is not None:
        return _message_from_wire(spec.message, value)
    parsed = _scalar_from_wire(spec, value)
    if spec.choices and parsed not in spec.choices:
        raise ValueError(f"not one of {', '.join(map(str, spec.choices))}")
    problem = constraint_problem(spec, parsed)
    if problem:
        raise ValueError(problem)
    return parsed


def _scalar_from_wire(spec: FieldSpec, value: Any) -> Any:
    kind = spec.type
    if kind is bool:
        if not isinstance(value, bool):
            raise ValueError('not a boolean')
        return value
    if kind is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError('not an integer')
        return value
    if kind is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError('not a number')
        return float(value)
    if kind is str:
        if not isinstance(value, str):
            raise ValueError('not a string')
        return value
    if kind is decimal.Decimal and isinstance(value, (int, float)) \
            and not isinstance(value, bool):
        # Accepted as DRF accepts it, through its text so a float's binary
        # expansion is not what gets stored.
        value = repr(value)
    if not isinstance(value, str):
        raise ValueError(f'not a valid {kind.__name__}')
    parsed = parse_value(spec, value)
    if kind is datetime.datetime and parsed.tzinfo is None:
        raise ValueError('a date-time with no offset: RFC 3339 requires one')
    return parsed


def deprecation_headers(service: ServiceSpec) -> list[tuple[str, str]]:
    """The headers a deprecated version answers with: ``Deprecation`` and ``Sunset``.

    ``Deprecation: true`` is the form of the IETF draft most tooling reads;
    RFC 9745 wants the date it happened, which the contract does not record.
    ``Sunset`` is RFC 8594's, as an HTTP-date.
    """
    if service.deprecated is None:
        return []
    headers = [('Deprecation', 'true')]
    if service.sunset is not None:
        from email.utils import format_datetime
        day = datetime.datetime.combine(datetime.date.fromisoformat(service.sunset),
                                        datetime.time(), tzinfo=datetime.timezone.utc)
        headers.append(('Sunset', format_datetime(day, usegmt=True)))
    return headers


# --- THE STORE PROTOCOL -------------------------------------------------------

def _resource_spec(resource: Any) -> ResourceSpec:
    """A ``ResourceSpec`` from itself or from the ``Resource`` class declaring it."""
    if isinstance(resource, ResourceSpec):
        return resource
    return contract_of(resource)


class Store:
    """Where a handler keeps records. Records are dicts of contract field -> value.

    ``list(query, limit, offset)`` returns ``(records, count)``; ``count`` is
    the number matching before the page is cut. ``get``, ``update`` and
    ``delete`` return ``None`` / ``False`` for a key no record has. Values are
    Python values of the contract's types. Uniqueness a store enforces is
    reported as :class:`InvalidInput`, not as an exception of its own.

    ``update(pk, values, expected=None)``: with ``expected`` -- field to
    value -- the write happens only if the record still holds those values,
    checked and written as one step; otherwise it raises :class:`Conflict`
    and writes nothing. It is what lets an action read, decide and write
    without a lock and without losing a concurrent write. A store
    may leave out list fields from the comparison, and has to say so.
    """

    #: Whether ``list`` reads ``query.after``. When it is not ``None``, the page
    #: starts at the first record whose place in ``query.ordering`` is past
    #: those values, and the store answers ``(records, None)``: nobody counts a
    #: list again on every page. A store that sets this pages without skipping
    #: or repeating a record when others are written or deleted meanwhile; one
    #: that does not is asked by offset, and does both.
    pages_by_cursor = False

    #: Fields whose value belongs to another record that this one refers to,
    #: each with the fields of the contract that say which. No write carries
    #: one, so a scope by it cannot say whose a new record is.
    read_elsewhere: Mapping[str, frozenset[str]] = {}

    def list(self, query: Query, limit: int,
             offset: int) -> tuple[list[dict[str, Any]], int | None]:  # pragma: no cover
        raise NotImplementedError

    def get(self, pk: Any) -> dict[str, Any] | None:  # pragma: no cover - protocol
        raise NotImplementedError

    def create(self, values: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover - protocol
        raise NotImplementedError

    def update(self, pk: Any, values: dict[str, Any],
               expected: dict[str, Any] | None = None
               ) -> dict[str, Any] | None:  # pragma: no cover - protocol
        raise NotImplementedError

    def delete(self, pk: Any) -> bool:  # pragma: no cover - protocol
        raise NotImplementedError

    # builtins.list: in this class `list` is the method.
    def get_many(self, pks: builtins.list[Any]) -> builtins.list[dict[str, Any]]:
        """The records with those keys, in any order; a key no record has is left
        out. One :meth:`get` each, unless a store has a better way."""
        return [record for pk in pks for record in [self.get(pk)] if record is not None]

    def write_many(self, writes: builtins.list[Write]
                   ) -> builtins.list[Any]:  # pragma: no cover - protocol
        """Every one of ``writes`` or none, in one transaction; what serves a
        resource with ``batch=``.

        The answer has one item per write, in their order: the record after a
        create or an update, ``True`` for a delete. A key no record has is
        ``None``, and no error, unless the write has ``expected``, which then
        raises :class:`Conflict`, as it does when the record holds other
        values. The store runs what :meth:`check` answers for each create and
        update before it, inside the transaction, so that two records of one
        batch with the same unique value are refused; and the ``steps`` of
        each after it, as it runs those of :func:`take_steps`. An error of one
        write is raised inside ``with write.named():``, which says of which.
        """
        raise NotImplementedError

    def check(self, values: dict[str, Any],
              pk: Any = None) -> dict[str, builtins.list[str]]:
        """What the store would refuse in ``values`` -- a duplicate key, a
        unique column already holding the value -- as ``{field: [messages]}``.

        Asked before the write, so that a client hears about every problem at
        once rather than one per attempt. ``pk`` is the record being updated,
        ``None`` for a create.
        """
        return {}


@dataclass
class Write:
    """One of the writes of :meth:`Store.write_many`."""

    #: Its place among the records of the request, for the message of an error.
    index: int
    #: ``'create'``, ``'update'`` or ``'delete'``.
    kind: str
    pk: Any = None
    values: dict[str, Any] = dataclasses.field(default_factory=dict)
    #: The values the record has to hold still, as :meth:`Store.update` takes
    #: them. An empty one only asks that the record exists.
    expected: dict[str, Any] | None = None
    #: What :func:`with_the_write` asked to run after this write.
    steps: list[Callable[[Any, Any], Any]] = dataclasses.field(default_factory=list)

    @contextlib.contextmanager
    def named(self) -> Iterator[None]:
        """Say in an error raised inside which record of the request it is about."""
        with record_named(self.index):
            yield


@contextlib.contextmanager
def record_named(index: int) -> Iterator[None]:
    """Name the record ``index`` of a batch in the errors raised inside."""
    try:
        yield
    except InvalidInput as error:
        raise InvalidInput(named_errors(index, error.errors)) from error
    except (HandlerError, DomainError) as error:
        error.args = (f'record {index}: {error}', *error.args[1:])
        if isinstance(error, DomainError):
            error.message = error.args[0]
        raise


def named_errors(index: int, errors: Mapping[str, list[str]]) -> dict[str, list[str]]:
    """Errors by field, as those of the record ``index`` of a batch."""
    return {f'record {index}: {name}': messages for name, messages in errors.items()}


class AsyncStore(Store):
    """A :class:`Store` whose methods are coroutines: an ``async`` driver, an
    ``AsyncSession``, an HTTP API awaited with httpx.

    The same protocol, written with ``async def``; a store may also mix the
    two, and only what is a coroutine is awaited. ``unfilled()``, when a
    store has it, stays a plain method: the handler asks it once, when it is
    built, with no loop. Served on an event loop only -- ``asgi_app()``,
    ``contract_router()``, or the handler's ``a`` methods -- since a door
    without one has nothing to await with, and refuses to start.
    """

    async def list(self, query: Query, limit: int,  # type: ignore[override]  # the async form
                   offset: int
                   ) -> tuple[builtins.list[dict[str, Any]], int | None]:  # pragma: no cover
        raise NotImplementedError

    async def get(self, pk: Any) -> dict[str, Any] | None:  # type: ignore[override]  # async form
        raise NotImplementedError  # pragma: no cover - protocol

    async def create(self, values: dict[str, Any]  # type: ignore[override]  # the async form
                     ) -> dict[str, Any]:  # pragma: no cover - protocol
        raise NotImplementedError

    async def update(self, pk: Any, values: dict[str, Any],  # type: ignore[override]  # async
                     expected: dict[str, Any] | None = None
                     ) -> dict[str, Any] | None:  # pragma: no cover - protocol
        raise NotImplementedError

    async def delete(self, pk: Any) -> bool:  # type: ignore[override]  # the async form
        raise NotImplementedError  # pragma: no cover - protocol

    async def get_many(self, pks: builtins.list[Any]  # type: ignore[override]  # async form
                       ) -> builtins.list[dict[str, Any]]:
        """As :meth:`Store.get_many`, awaited."""
        return [record for pk in pks for record in [await self.get(pk)] if record is not None]

    async def write_many(self, writes: builtins.list[Write]  # type: ignore[override]  # async
                         ) -> builtins.list[Any]:  # pragma: no cover - protocol
        """As :meth:`Store.write_many`."""
        raise NotImplementedError

    async def check(self, values: dict[str, Any],  # type: ignore[override]  # the async form
                    pk: Any = None) -> dict[str, builtins.list[str]]:
        """As :meth:`Store.check`; nothing refused unless a store says otherwise."""
        return {}


#: What a hook can wrap. ``create(values)``, ``update(record, changes)`` and
#: ``delete(record)``; see :func:`_hooked`.
HOOKS = ('create', 'update', 'delete')


def _hooked(hook: Callable[..., Any], args: tuple[Any, ...],
            write: Callable[[Any], Operation[_T]]) -> Operation[_T]:
    """Run ``hook(*args)`` around ``write``, settling the undos it recorded.

    What the hook recorded with :func:`remote_framework.saga.undo_later` is
    forgotten when the write was committed and run when it was not, after
    the hook's own handling of the failure.
    """
    from . import saga
    committed: list[bool] = []

    def tracked(values: Any) -> Operation[_T]:
        written = yield from write(values)
        committed.append(True)
        return written

    with saga._collecting() as recorded:
        try:
            written = yield from _run_hook(hook, args, tracked)
        except GeneratorExit:
            raise           # closed: nothing may be asked for any more
        except BaseException as error:
            if isinstance(error, _LostRace):
                error.undone = bool(recorded) or inspect.isgeneratorfunction(hook) \
                    or inspect.isasyncgenfunction(hook)
            yield from saga._settle(recorded, undo=not committed)
            raise
        yield from saga._settle(recorded, undo=False)
        return written


def _run_hook(hook: Callable[..., Any], args: tuple[Any, ...],
              write: Callable[[Any], Operation[_T]]) -> Operation[_T]:
    """Run ``hook(*args)`` around ``write``: what it returns is what is written.

    A plain function returns the values to write (``create``, ``update``) or
    ``None`` (``delete``). A generator yields them instead, and what follows
    its ``yield`` runs after the write -- or, when the write fails, receives
    the exception at the ``yield``, which is where it compensates (release a
    reservation it made). The failure is raised either way: a hook cannot
    turn a failed write into a success. On success the ``yield`` gives the
    hook what was written (``record = yield values``), with the key the
    store gave the record.

    Each may be ``async`` -- a coroutine function, or an async generator --
    when the request is served on an event loop.
    """
    waiting, values = yield from _start_hook(hook, args)
    try:
        written = yield from write(values)
    except GeneratorExit:
        raise
    except BaseException as error:
        yield from _fail_hook(waiting, error)
        raise
    yield from _finish_hook(hook, waiting, written)
    return written


def _start_hook(hook: Callable[..., Any], args: tuple[Any, ...]) -> Operation[tuple[Any, Any]]:
    """``(the generator waiting for the write or None, the values to write)``."""
    with _dependencies():
        produced = yield Call(hook, *args)
    if not (inspect.isgenerator(produced) or inspect.isasyncgen(produced)):
        return None, produced if produced is not None else args[-1]
    with _dependencies():
        going, values = yield Resume(produced, 'next')
        if not going:
            raise TypeError(f'the {getattr(hook, "__name__", "hook")} hook ended without '
                            f'yielding the values to write')
    return produced, values if values is not None else args[-1]


def _fail_hook(waiting: Any, error: BaseException) -> Operation[None]:
    """Tell the hook that its write failed. Raises only what the hook raised instead."""
    if waiting is None:
        return
    # What the hook does with the failure is undo work, and the failure
    # is often the deadline running out: the undo gets a budget of its
    # own, or it is refused before it is sent.
    with _dependencies(), compensating():
        try:
            yield Resume(waiting, 'throw', error)
        except BaseException as raised:
            if raised is not error:
                raise


def _finish_hook(hook: Callable[..., Any], waiting: Any, written: Any) -> Operation[None]:
    """Run what the hook has after its ``yield``, now that the write is done."""
    if waiting is None:
        return
    with _dependencies():
        # ``record = yield values``: the record as stored, with the key the
        # store gave it.
        going, _ = yield Resume(waiting, 'send', written)
        if not going:
            return
    raise TypeError(f'the {getattr(hook, "__name__", "hook")} hook yielded twice')


#: The write being served right now: one id per run of it.
_ATTEMPT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    'remote_framework_attempt', default=None)

#: The request being served, when it carries an ``Idempotency-Key``: the same
#: on every repeat of it from the same caller.
_REQUEST: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    'remote_framework_request', default=None)


@contextlib.contextmanager
def _attempt(request: str | None = None, attempt: str | None = None) -> Iterator[None]:
    """A fresh attempt id for one run of a write, for :func:`attempt_key`.

    ``request`` names the request for :func:`request_key`; an inner attempt
    with none keeps the outer one's. ``attempt`` goes back to one that began.
    """
    token = _ATTEMPT.set(attempt or uuid.uuid4().hex)
    request_token = _REQUEST.set(request) if request is not None else None
    try:
        yield
    finally:
        if request_token is not None:
            _REQUEST.reset(request_token)
        _ATTEMPT.reset(token)


def attempt_key(step: str) -> str:
    """An ``Idempotency-Key`` for one step of the write being served, this attempt.

    For a step a hook **undoes** when the write fails -- a reservation it
    releases, a charge it refunds::

        def al_crear(values):
            inventory.Stock.reserve(sku, quantity=2,
                                    idempotency_key=attempt_key(f'reserve-{sku}'))
            try:
                yield values
            except BaseException:
                inventory.Stock.release(sku, quantity=2,
                                        idempotency_key=attempt_key(f'release-{sku}'))
                raise

    The same within one run of the write -- so a step repeated after a
    network failure, or an action run again after a conflict, is answered
    once -- and new on the next run. That is the point: a key derived from
    the record (``f'{order}-reserve'``) would make a repeat of a write that
    failed and was compensated get back the *first* reservation's answer,
    which was already released, and confirm an order with no stock behind
    it. For a step that is kept when the write fails, a key derived from
    the record is the right one, since the repeat must find it done.

    Raises :class:`RuntimeError` outside a write a server is running.
    """
    if not isinstance(step, str) or not step:
        raise TypeError('attempt_key() takes the name of the step, such as "reserve-SKU-1", '
                        'so that two steps of one write never share a key')
    attempt = _ATTEMPT.get()
    if attempt is None:
        raise RuntimeError('attempt_key() names a step of the write a server is running, '
                           'and none is running here. Call it from a hook or an action.')
    return f'{attempt}-{step}'


def request_key(step: str = '') -> str:
    """A key for one step of the request being served, the same on its repeats.

    Where :func:`attempt_key` is new on every run, this one is derived from
    the request's ``Idempotency-Key`` and who sent it, so a repeat of the
    request -- a timeout, a retry of the gateway -- gets the same one.
It is what a step **kept** when the write fails takes,
    and what a hook can use to name the record before the store gives it an
    id (a reference on a charge, to find it again)::

        def al_crear(values):
            values['referencia'] = request_key()
            return values

    The client's key itself never appears: this is a digest of it, scoped
    by resource, operation and caller, as the stored answer is. A request
    that carries no key cannot be told from a new one, so then it is the
    attempt's own, as :func:`attempt_key` gives it. ``step`` is appended,
    ``request_key('charge')``.

    Raises :class:`RuntimeError` outside a write a server is running.
    """
    base = _REQUEST.get() or _ATTEMPT.get()
    if base is None:
        raise RuntimeError('request_key() names the request a server is running, and '
                           'none is running here. Call it from a hook or an action.')
    return f'{base}-{step}' if step else base


class _Steps:
    """What a hook or an action asked to run inside the coming write."""

    def __init__(self) -> None:
        self.pending: list[Callable[[Any, Any], Any]] = []
        self.open = True
        # Set when the handler hands the write to its store: a store the hook
        # itself writes to, before that, must not take what was meant for it.
        self.armed = False


_STEPS: contextvars.ContextVar[_Steps | None] = contextvars.ContextVar(
    'remote_framework_steps', default=None)


@contextlib.contextmanager
def _write_steps(steps: _Steps | None = None) -> Iterator[_Steps]:
    """A fresh place for :func:`with_the_write`, for one run of a hook or action."""
    steps = steps or _Steps()
    token = _STEPS.set(steps)
    try:
        yield steps
    finally:
        _STEPS.reset(token)


def in_a_write() -> bool:
    """Whether a hook or an action is running, for :func:`with_the_write` to add to."""
    return _STEPS.get() is not None


def with_the_write(step: Callable[[Any, Any], Any]) -> None:
    """Run ``step(record, connection)`` inside the store's own transaction.

    For what has to be written with the record or not at all -- the event of
    an outbox, a line in a ledger. Called from a hook, before
    it returns or yields the values, or from an action; the store runs it
    after its write and before committing, with the record as it is then
    (before it went, for a delete) and its connection: a SQLAlchemy
    ``Connection`` for :class:`~remote_framework.sqlalchemy_store.SQLAlchemyStore`,
    Django's for :class:`~remote_framework.server.DjangoStore`, where the ORM
    is inside the same transaction anyway, ``None`` for :class:`MemoryStore`.
    If it raises, nothing is written: the record neither.

    A write lost to a conflict runs none of them, and the hook or action
    that asked runs again and asks again. A store that cannot run them
    (``runs_steps_with_the_write`` not set) refuses the write rather than
    leave the guarantee unkept; one written for this calls
    :func:`take_steps` inside its transaction.
    """
    steps = _STEPS.get()
    if steps is None:
        raise RuntimeError('with_the_write() adds to the write a hook or an action is '
                           'about to make, and none is here. Call it from one.')
    if not steps.open:
        raise RuntimeError('with_the_write() was called after the write: it has been '
                           'committed. Call it before the hook returns or yields.')
    steps.pending.append(step)


def take_steps() -> list[Callable[[Any, Any], Any]]:
    """For a store's ``create``, ``update`` and ``delete``: what to run inside the write.

    Call it once, inside the transaction, and run each ``step(record,
    connection)`` after writing and before committing. Empty when nothing
    was asked, or outside a server.
    """
    steps = _STEPS.get()
    if steps is None or not steps.armed:
        return []
    steps.open = False
    taken, steps.pending = steps.pending, []
    return taken


class DependencyFailed(HandlerError):
    """A service this one calls failed while serving the request: 502, 503 or 504."""

    dependency = True

    def __init__(self, status: int, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


@contextlib.contextmanager
def _dependencies() -> Iterator[None]:
    """Answer for another service's failure that escapes a hook or an action.

    Without it, the error from the generated client was a 500 here, and every
    service wrote the same translation by hand: the other
    service's 400 is this request's 400, with its errors by field; its 409 a
    409; down, cut by the breaker, out of time or taking no more requests from
    this service for now (its 429), a 503 or 504 -- the caller may retry later,
    and ``Retry-After`` says when if the other service did; anything else (it
    refused this service's credentials, or answered 404 to something the hook
    did not handle) a 502, since it is not the caller's doing.

    A :class:`~remote_framework.DomainError` passes through: whether it is
    this operation's answer is for its contract to say, once the hooks have
    undone what they did (:meth:`ResourceHandler._business_errors`).

    What the other service said stays in this service's log, under the
    request's correlation id, and never in the answer: chained hop by hop,
    it spelled the whole topology out to the public API. Errors by
    field are the exception, since they name what the caller sent.
    """
    from .deadlines import DeadlineExceeded
    from .exceptions import (
        RemoteAPIError,
        RemoteConflict,
        RemoteConnectionError,
        RemoteRateLimited,
        RemoteServerError,
        RemoteTimeout,
        RemoteValidationError,
    )
    from .resilience import CircuitOpen
    try:
        yield
    except DomainError:
        raise
    except RemoteValidationError as error:
        _log_dependency(error)
        errors = error.error_dict
        if not isinstance(errors, dict) or not errors:
            errors = {'non_field_errors': ['a service this one depends on refused '
                                           'the values of this request']}
        raise InvalidInput({str(k): (v if isinstance(v, list) else [str(v)])
                            for k, v in errors.items()}) from error
    except RemoteConflict as error:
        _log_dependency(error)
        raise Conflict('a service this one depends on answered that what it '
                       'holds changed or conflicts with this request; nothing '
                       'was written. Retry it.') from error
    except (RemoteTimeout, DeadlineExceeded) as error:
        _log_dependency(error)
        raise DependencyFailed(504, f'a service this one depends on did not answer in '
                                    f'time: {type(error).__name__}') from error
    except (RemoteConnectionError, RemoteServerError, CircuitOpen) as error:
        _log_dependency(error)
        raise DependencyFailed(503, f'a service this one depends on is unavailable: '
                                    f'{type(error).__name__}',
                               retry_after=getattr(error, 'retry_after', None)) from error
    except RemoteRateLimited as error:
        # Not a 429 here: it is this service that asked too much, not its caller.
        _log_dependency(error)
        raise DependencyFailed(503, 'a service this one depends on takes no more requests '
                                    'from it for now', error.retry_after) from error
    except RemoteAPIError as error:
        _log_dependency(error)
        raise DependencyFailed(502, f'a service this one depends on refused the request: '
                                    f'{type(error).__name__}') from error


def _log_dependency(error: BaseException) -> None:
    """What another service said, for whoever reads this service's log."""
    from .context import current_context
    logger.warning('a service this one depends on failed the request '
                   '(correlation id %s): %s: %s',
                   current_context().correlation_id or '-', type(error).__name__, error)


def business_error(what: str, error: DomainError) -> HandlerError:
    """The answer to a :class:`~remote_framework.DomainError`: its status, message, code
    and values, or a :class:`ContractViolation` when its values break its contract.

    ``what`` names, for the log, the operation or the route that raised it.
    """
    spec: ErrorSpec = type(error).__remote_contract__
    data: dict[str, Any] = {}
    problems: list[str] = []
    for field in spec.fields:
        value = data[field.name] = to_wire(field, getattr(error, field.name, None))
        problem = (value_problem(field, value) if value is not None
                   else None if field.nullable else 'null, and the contract says it never is')
        if problem:
            problems.append(f'{field.name}: {problem}')
    if problems:
        logger.error('%s raised %s with values that break its contract, so it was not sent: '
                     '%s', what, spec.name, '; '.join(problems))
        return ContractViolation(
            'The service produced an answer that breaks its own contract, and did '
            'not send it. The details are in its log.')
    return BusinessError(spec.status, error.message, spec.code, data)


def _writes_together(store: Store) -> bool:
    method = getattr(type(store), 'write_many', None)
    return method is not None and method not in (Store.write_many, AsyncStore.write_many) \
        and callable(getattr(store, 'get_many', None))


def _updates_conditionally(store: Store) -> bool:
    try:
        parameters = inspect.signature(store.update).parameters
    except (TypeError, ValueError):     # a builtin or a C callable: take its word
        return True
    return 'expected' in parameters or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


# --- THE HANDLER --------------------------------------------------------------

class Page:
    """One page of a list: wire records, the total, and where the next page starts.

    ``count`` is ``None`` in a page asked for by its cursor.
    """

    __slots__ = ('records', 'count', 'limit', 'offset', 'has_next', 'next_cursor')

    def __init__(self, records: list[dict[str, Any]], count: int | None, limit: int,
                 offset: int, has_next: bool = False, next_cursor: str | None = None) -> None:
        self.records, self.count, self.limit, self.offset = records, count, limit, offset
        self.has_next, self.next_cursor = has_next, next_cursor

    @property
    def has_previous(self) -> bool:
        return self.limit > 0 and self.offset > 0

    def body(self, link: Callable[[dict[str, Any]], str]) -> dict[str, Any]:
        """The answer of the HTTP doors. ``link`` makes the URL of this request with
        the parameters it is given in place of its ``limit``, ``offset`` and ``cursor``."""
        following: dict[str, Any] = (
            {'offset': self.offset + self.limit} if self.next_cursor is None
            else {'cursor': self.next_cursor})
        before = self.offset - self.limit
        return {
            'count': self.count,
            'next': link({'limit': self.limit, **following}) if self.has_next else None,
            'next_cursor': self.next_cursor,
            'previous': link({'limit': self.limit, **({'offset': before} if before > 0 else {})})
            if self.has_previous else None,
            'results': self.records,
        }


#: Runs again of an action that lost a race, at most.
DEFAULT_CONFLICT_RETRIES = 20
#: Seconds an action that keeps losing races keeps trying.
DEFAULT_CONFLICT_PATIENCE = 2.0
#: The first wait after a conflict, and the longest, in seconds: each wait is
#: a random time up to twice the one before, never past the longest.
CONFLICT_PAUSE = (0.005, 0.2)

#: Replaced by tests that do not want to wait.
_sleep = time.sleep


def _conflict_pause(attempt: int) -> float:
    """How long to wait after the ``attempt``-th conflict: random, growing."""
    first, longest = CONFLICT_PAUSE
    return random.uniform(0, min(longest, first * 2 ** attempt))


def _parts(body: Any) -> list[Any]:
    """A request's body, and the records in it when it is a batch."""
    records = body.get('records') if isinstance(body, dict) else None
    return [body, *(records if isinstance(records, list) else ())]


def _decided(spec: ActionSpec, result: Any) -> tuple[dict[str, Any] | None, Any]:
    """``(changes to store, message to answer)`` from what an action returned."""
    changes, message = result, None
    if spec.message is not None:
        # It answers with a message; changes to the record, if any,
        # come first: `return changes, Quote(...)`.
        changes, message = (result if isinstance(result, tuple) and len(result) == 2
                            else (None, result))
    if changes and not isinstance(changes, dict):
        raise TypeError(f'the {spec.name} action returned {type(changes).__name__}; '
                        f'it returns the changes to store, as a dict, or None'
                        + (f', and its {spec.message.name}: (changes, answer)'
                           if spec.message is not None else ''))
    return changes or None, message


def _write_only(fields: Iterable[FieldSpec]) -> tuple[str, ...]:
    """The names of the fields no answer carries."""
    return tuple(field.name for field in fields if field.write_only)


class ResourceHandler:
    """Serve one resource of a contract over a :class:`Store`.

    ``actions`` maps each action the resource declares to its implementation,
    ``implementation(record, **params)``: it gets the record as it stands
    (Python values) and the checked parameters, does what the action does,
    and returns the field changes to store -- a dict -- or ``None``. It never
    sees the store, which is what lets one implementation serve a Django table
    and a fake alike. Raising :class:`InvalidInput` refuses the action with a
    400 ("already cancelled").
    """

    #: How many times an action is run again after a :class:`Conflict` before
    #: the caller gets the 409. ``REMOTE_MODEL_ACTION_CONFLICT_RETRIES``.
    conflict_retries: int | None = None

    #: How long, in seconds, an action keeps running again after conflicts
    #: before the caller gets the 409, never past the request's deadline.
    #: ``REMOTE_MODEL_ACTION_CONFLICT_PATIENCE``.
    conflict_patience: float | None = None

    #: How long, in seconds, a repeat waits for the request that holds its
    #: ``Idempotency-Key`` before answering 409, never longer than
    #: the request's own deadline. ``REMOTE_MODEL_IDEMPOTENCY_WAIT``.
    idempotency_wait: float | None = None

    #: The key of the fingerprint that ties an ``Idempotency-Key`` to its
    #: body. ``REMOTE_MODEL_IDEMPOTENCY_SECRET``.
    idempotency_secret: str | bytes | None = None

    def __init__(self, resource: ResourceSpec, store: Store,
                 actions: Mapping[str, Callable[..., Any]] | None = None,
                 hooks: Mapping[str, Callable[..., Any]] | None = None,
                 idempotency: Any = None,
                 scope: Mapping[str, Callable[[], Any]] | None = None,
                 usage: Usage | None = None) -> None:
        self.resource = resource
        self.store = store
        #: Where it says who uses what the contract is retiring, or ``None``.
        self.usage = usage
        #: Whose records a request may see (:mod:`remote_framework.scopes`).
        self.scope = Scope(resource, scope or {})
        self._refuse_open_scopes()
        #: Where answers to ``Idempotency-Key`` requests are kept, or ``None``
        #: to keep none (``remote_framework.idempotency``).
        self.idempotency = idempotency
        self.actions = dict(actions or {})
        self.hooks = dict(hooks or {})
        odd = sorted(set(self.hooks) - set(HOOKS))
        if odd:
            raise ConfigurationError(
                f'{resource.name}: no hook is called {", ".join(map(repr, odd))}; the '
                f'hooks are {", ".join(HOOKS)}')
        unfilled = getattr(store, 'unfilled', None)
        missing = [name for name in (unfilled() if unfilled is not None else [])
                   if name not in self.scope.rules]
        self._unfilled = set(unfilled() if unfilled is not None else []) - set(missing)
        if missing and 'create' in resource.operations and 'create' not in self.hooks:
            raise ConfigurationError('; '.join(
                f'{resource.name}.{name}: read-only and never null, so the server has '
                f'to fill it on every create. Pass generate={{{name!r}: callable}}, or '
                f'fill it in a create hook' for name in missing))
        needs_condition = (resource.actions or 'delete' in self.hooks
                           or 'update' in resource.operations)
        if needs_condition and not _updates_conditionally(store):
            raise ConfigurationError(
                f'{resource.name}: {type(store).__name__}.update() takes no `expected`, '
                f'so an action, or an update with if_unchanged=, could not tell that the '
                f'record changed meanwhile: two at once would both read the same value and '
                f'the second write would erase the first (two reservations of the last '
                f'unit both succeed). Implement update(pk, values, expected=None) as '
                f'Store documents it')
        self._batched = batched(resource)
        if self._batched and not _writes_together(store):
            raise ConfigurationError(
                f'{resource.name}: the contract takes batches ('
                f'{", ".join(self._batched.values())}), and '
                f'{type(store).__name__} has no write_many() to write them all or none. '
                f'Implement it as Store documents it, or take batch= out of the contract')
        declared = {act.name for act in resource.actions}
        missing = sorted(declared - set(self.actions))
        unknown = sorted(set(self.actions) - declared)
        if missing or unknown:
            raise ConfigurationError(
                f'{resource.name}: '
                + '; '.join([f'no implementation for the action {n!r}' for n in missing]
                            + [f'{n!r} is not an action of the contract' for n in unknown])
                + '. A declared action nobody implemented would be a 500 on every call')

    def _refuse_open_scopes(self) -> None:
        """Refuse a scope by another record's field that a write could step out of.

        A write says which record it refers to and not whose that one is, so
        nothing would stop a caller from referring to somebody else's.
        """
        elsewhere = getattr(self.store, 'read_elsewhere', {})
        for name in self.scope.rules:
            if name not in elsewhere:
                continue
            through = sorted(other for other in elsewhere[name]
                             if not self.resource.field(other).read_only)
            what = ('a create' if 'create' in self.resource.operations else
                    f'an update of {", ".join(through)}'
                    if through and 'update' in self.resource.operations else None)
            if what is not None:
                raise ConfigurationError(
                    f'the scope of {self.resource.name} by {name!r}: its value is read from '
                    f'another record, so {what} could refer to one of somebody else and '
                    f'nothing would tell. Take the operation out of operations=, or scope by '
                    f'a column of {self.resource.name}')

    # --- reading ---

    def _authorize(self, operation: str | ActionSpec) -> None:
        """Refuse unless the caller may run ``operation`` (a name, or an action).

        Before anything else the operation does: a refused caller learns no
        more than that it was refused -- not whether the record exists, nor
        what its body got wrong. The identity is the one the door verified
        (:func:`~remote_framework.context.current_caller`), never a header.
        """
        allowed = self.resource.callers_for(operation)
        if allowed is not None:
            self._refuse_others(operation, allowed)
        if self.usage is not None:
            self.usage.called(self.resource.name, operation)

    def _refuse_others(self, operation: str | ActionSpec, allowed: frozenset[str]) -> None:
        what = f"{self.resource.name}.{getattr(operation, 'name', operation)}"
        caller = current_caller()
        if caller is None or caller not in allowed:
            from .observability import REFUSED_METRIC, count
            count(REFUSED_METRIC, {'reason': 'caller'})
        if caller is None:
            raise NotAuthenticated(
                f'{what} is only for the callers its contract names, and this request '
                f'was not authenticated as any. Sign it, or present the certificate or '
                f'token this service authenticates.')
        if caller not in allowed:
            # The list of who is allowed goes to the log, not to the caller.
            logger.warning('%s refused to %r: the contract allows %s', what, caller,
                           ', '.join(sorted(allowed)))
            raise NotAllowed(f'{caller!r} is not among the callers the contract of '
                             f'{what} allows.')

    # --- the operations, each once for both drivers -------------

    def list(self, query: Query) -> Page:
        """A :class:`Page` for ``query``, cut to the contract's page sizes."""
        return run_blocking(self._list(query))

    async def alist(self, query: Query, run_sync: RunSync | None = None) -> Page:
        """:meth:`list` on the running event loop.

        A coroutine method of the store is awaited; a plain one runs in a
        thread through ``run_sync`` (``asyncio.to_thread`` by default), so it
        never stops the loop. The same for every ``a`` method here.
        """
        return await run_async(self._list(query), run_sync)

    def get(self, pk_text: Any) -> dict[str, Any]:
        return run_blocking(self._get(pk_text))

    async def aget(self, pk_text: Any, run_sync: RunSync | None = None) -> dict[str, Any]:
        """:meth:`get` on the running event loop."""
        return await run_async(self._get(pk_text), run_sync)

    def create(self, body: Any, idempotency_key: str | None = None,
               caller: str | None = None) -> dict[str, Any]:
        """Store a new record from ``body``; the record as it was stored.

        With ``idempotency_key`` the create runs once: a repeat of it gets
        the first answer.
        """
        return run_blocking(self._create_once(body, idempotency_key, caller))

    async def acreate(self, body: Any, idempotency_key: str | None = None,
                      caller: str | None = None,
                      run_sync: RunSync | None = None) -> dict[str, Any]:
        """:meth:`create` on the running event loop."""
        return await run_async(self._create_once(body, idempotency_key, caller), run_sync)

    def update(self, pk_text: Any, body: Any, partial: bool = False,
               if_unchanged: str | None = None) -> dict[str, Any]:
        """Change one record; the record after it.

        ``if_unchanged`` is the request's ``X-Remote-If-Unchanged``: with it,
        a record that no longer holds those values is a :class:`Conflict`
        that names the fields, and nothing is written.
        """
        return run_blocking(self._update(pk_text, body, partial, if_unchanged))

    async def aupdate(self, pk_text: Any, body: Any, partial: bool = False,
                      if_unchanged: str | None = None,
                      run_sync: RunSync | None = None) -> dict[str, Any]:
        """:meth:`update` on the running event loop."""
        return await run_async(self._update(pk_text, body, partial, if_unchanged), run_sync)

    def delete(self, pk_text: Any) -> None:
        run_blocking(self._delete(pk_text))

    async def adelete(self, pk_text: Any, run_sync: RunSync | None = None) -> None:
        """:meth:`delete` on the running event loop."""
        await run_async(self._delete(pk_text), run_sync)

    def act(self, pk_text: Any, name: str, body: Any, idempotency_key: str | None = None,
            caller: str | None = None) -> Any:
        """Run the action ``name`` on one record; the record after it, or ``None``.

        An action on the collection takes ``pk_text=None``, and answers its
        message or ``None``.

        With ``idempotency_key`` it runs once, whatever the action: a repeat
        gets the first answer. The rest of this is about one run.

        Read, decide, write -- and the write is conditional on the record
        still being what the implementation saw (``Store.update(...,
        expected=...)``). If another write landed in between, nothing is
        written and the whole cycle runs again on the fresh record, up to
        ``REMOTE_MODEL_ACTION_CONFLICT_RETRIES`` times; then a 409. So an
        implementation may run more than once under contention, as a
        database transaction's body may: whatever it does besides returning
        the changes has to be safe to repeat.
        """
        return run_blocking(self._act_once(pk_text, name, body, idempotency_key, caller))

    async def aact(self, pk_text: Any, name: str, body: Any,
                   idempotency_key: str | None = None, caller: str | None = None,
                   run_sync: RunSync | None = None) -> Any:
        """:meth:`act` on the running event loop."""
        return await run_async(
            self._act_once(pk_text, name, body, idempotency_key, caller), run_sync)

    def batch(self, operation: str, body: Any, idempotency_key: str | None = None,
              caller: str | None = None) -> dict[str, Any] | None:
        """Run ``operation`` -- or the action of that name -- on every record of
        ``body``, or on none (:mod:`remote_framework.batch`). ``None`` for an
        action that answers nothing."""
        return run_blocking(self._batch(operation, body, idempotency_key, caller))

    async def abatch(self, operation: str, body: Any, idempotency_key: str | None = None,
                     caller: str | None = None,
                     run_sync: RunSync | None = None) -> dict[str, Any] | None:
        """:meth:`batch` on the running event loop."""
        return await run_async(self._batch(operation, body, idempotency_key, caller), run_sync)

    @property
    def asynchronous(self) -> builtins.list[str]:
        """What this handler would have to await: its async store methods,
        hooks, actions and idempotency store, by name. Empty when everything
        is plain, which is what a door without an event loop can serve."""
        found = [f'{type(self.store).__name__}.{name}'
                 for name in ('list', 'get', 'create', 'update', 'delete', 'check',
                              *(('get_many', 'write_many') if self._batched else ()))
                 if is_async(getattr(self.store, name, None))]
        if is_async(getattr(self.store, 'unfilled', None)):
            found.append(f'{type(self.store).__name__}.unfilled')
        found += [f'the {name} hook of {self.resource.name}'
                  for name, hook in self.hooks.items() if is_async(hook)]
        found += [f'the {name} action of {self.resource.name}'
                  for name, action in self.actions.items() if is_async(action)]
        found += self.scope.asynchronous
        if self.idempotency is not None:
            found += [f'{type(self.idempotency).__name__}.{name}'
                      for name in ('begin', 'finish', 'abandon')
                      if is_async(getattr(self.idempotency, name, None))]
        return found

    def _list(self, query: Query) -> Operation[Page]:
        self._authorize('list')
        if 'list' not in self.resource.operations:
            raise HandlerError(f"{self.resource.name} does not allow 'list'")
        if self.usage is not None:
            self.usage.listed(self.resource.name, query)
        limits = yield from self._limits()
        query = replace(query, conditions=(*query.conditions, *limits.conditions()))
        limit = (self.resource.page_size if query.limit is None
                 else min(query.limit, self.resource.max_page_size))
        if not getattr(self.store, 'pages_by_cursor', False):
            # Where a cursor points is unknown to it, and the position the
            # cursor also carries is as good a place as this store can offer.
            records, count = yield Call(self.store.list, query, limit, query.offset)
            page = [self._out(record) for record in records]
            return Page(page, count, limit, query.offset,
                        has_next=limit > 0 and query.offset + len(page) < count)
        # One record more than the page: whether there is another is seen, not
        # worked out from a count that was true before the rows were read.
        records, count = yield Call(self.store.list, query, limit + 1 if limit else 0,
                                    0 if query.after is not None else query.offset)
        if query.after is not None and count is not None:
            raise ConfigurationError(
                f'{type(self.store).__name__} says it pages by cursor and counted a list '
                f'asked for by one: its list() ignores query.after, and would answer the '
                f'first page for ever. Read query.after and answer (records, None), or '
                f'leave pages_by_cursor unset')
        page = [self._out(record) for record in records[:limit]]
        has_next = len(records) > limit
        return Page(page, count, limit, query.offset, has_next, cursor_after(
            self.resource, query.ordering, page[-1], query.offset + len(page))
            if has_next else None)

    def _get(self, pk_text: Any) -> Operation[dict[str, Any]]:
        self._authorize('get')
        pk = self._pk(pk_text)
        return self._out((yield from self._visible(pk, (yield from self._limits()))))

    def _limits(self) -> Operation[Limits]:
        """What this request may see, asked before anything is read."""
        with _dependencies():
            return (yield from self.scope.limits())

    def _visible(self, pk: Any, limits: Limits) -> Operation[_Record]:
        """The record, or the 404 of a key no record has -- the same one for a
        record of somebody else, which would otherwise be told apart."""
        record = yield Call(self.store.get, pk)
        if record is None or not limits.shows(record):
            raise NotFound(self._not_found())
        return record

    # --- writing ---

    def _create_once(self, body: Any, idempotency_key: str | None,
                     caller: str | None) -> Operation[dict[str, Any]]:
        self._authorize('create')
        with self._business_errors('create'):
            return (yield from self._once(idempotency_key, caller, 'create', body,
                                          lambda: self._create(body),
                                          secret=_write_only(self.resource.fields)))

    def _create(self, body: Any) -> Operation[dict[str, Any]]:
        limits = yield from self._limits()
        values = yield from self._in(limits.own(body), creating=True, partial=False, pk=None,
                                     limits=limits)
        self._owned(values, limits)
        hook = self.hooks.get('create')
        if hook is None:
            return self._out((yield Call(self.store.create, values)))
        with _write_steps():
            return self._out((yield from _hooked(
                hook, (dict(values),),
                lambda written: self._stored(Call(self.store.create, written)))))

    def _owned(self, values: dict[str, Any], limits: Limits) -> None:
        """Set the fields of a new record that say whose it is and no client writes."""
        hook = self.hooks.get('create')
        for name in self.scope.rules:
            if not self.resource.field(name).read_only:
                continue
            allowed = limits.allowed.get(name, ())
            if len(allowed) == 1:
                values[name] = allowed[0]
            elif hook is None and (allowed or name in self._unfilled):
                # Several, or any: which one is not in the request, and the
                # client cannot write the field.
                raise NotAllowed(f'This request does not say whose {self.resource.name} '
                                 f'it creates.')

    def _batch(self, operation: str, body: Any, idempotency_key: str | None,
               caller: str | None) -> Operation[dict[str, Any] | None]:
        from . import batch
        what = self.resource.batch_of(operation)
        carried = self.resource.fields if isinstance(what, str) else what.params
        self._authorize(what)
        with self._business_errors(what):
            return (yield from self._once(
                idempotency_key, caller, f'batch/{operation}', body,
                lambda: batch.write(self, what, body), secret=_write_only(carried)))

    def _stored(self, write: Call) -> Operation[Any]:
        """The store's write, with what :func:`with_the_write` asked of it."""
        steps = _STEPS.get()
        if steps is not None and steps.pending:
            self._refuse_steps_apart()
        if steps is not None:
            steps.armed = True
        try:
            return (yield write)
        finally:
            if steps is not None:
                steps.armed = False
                steps.open = False
                steps.pending = []

    def _refuse_steps_apart(self) -> None:
        if not getattr(self.store, 'runs_steps_with_the_write', False):
            raise ConfigurationError(
                f'{self.resource.name}: {type(self.store).__name__} cannot run a step '
                f'inside its write, and with_the_write() asked for one: written apart, '
                f'the record could be stored without it. Set runs_steps_with_the_write '
                f'on the store and run take_steps() inside its transaction')

    def _update(self, pk_text: Any, body: Any, partial: bool,
                if_unchanged: str | None = None) -> Operation[dict[str, Any]]:
        self._authorize('update')
        pk = self._pk(pk_text)
        limits = yield from self._limits()
        condition = {}
        if limits.allowed:
            # Before the body is read: what is wrong with it would tell a
            # record of somebody else from one that does not exist.
            seen = yield from self._visible(pk, limits)
            # Written only while it is still the caller's.
            condition = {'expected': {name: seen.get(name) for name in limits.allowed}}
            if not partial and isinstance(body, dict):
                body = {**{name: to_wire(self.resource.field(name), seen[name])
                           for name in limits.allowed}, **body}
        values = yield from self._in(body, creating=False, partial=partial, pk=pk,
                                     limits=limits)
        wanted = self._wanted(if_unchanged)
        if self.usage is not None:
            self.usage.conditioned(self.resource.name, wanted)
        hook = self.hooks.get('update')
        if hook is None and wanted:
            return self._out((yield from self._update_unchanged(pk, values, wanted, limits)))
        if hook is None:
            record = yield Call(self.store.update, pk, values, **condition)
            if record is None:
                raise NotFound(self._not_found())
            return self._out(record)
        # With a hook, a read-decide-write like an action's: the hook decides
        # on the record it was shown, and the write holds only if it still is.
        attempt = uuid.uuid4().hex

        def decide(record: _Record, write: _Write) -> Operation[_Record]:
            nonlocal attempt
            self._still(pk, record, wanted)
            with _attempt(attempt=attempt):
                try:
                    return (yield from _hooked(hook, (dict(record), dict(values)), write))
                except _LostRace as lost:
                    if lost.undone:
                        attempt = uuid.uuid4().hex
                    raise
        with self._business_errors('update'):
            return self._out((yield from self._cycle(pk, 'update', decide, limits)))

    def _wanted(self, header: str | None) -> dict[str, Any]:
        """The values an update was decided on, from its header."""
        if header is None:
            return {}
        try:
            given = json.loads(header)
        except ValueError:
            given = None
        if not isinstance(given, dict) or not given:
            raise InvalidInput({UNCHANGED_HEADER: [
                'a JSON object with the value read of each field']})
        problems = comparable(self.resource, given)
        wanted: dict[str, Any] = {}
        for name in given.keys() - problems.keys():
            try:
                wanted[name] = (None if given[name] is None
                                else _from_wire(self.resource.field(name), given[name]))
            except ValueError as error:
                problems[name] = [str(error)]
        if problems:
            raise InvalidInput({UNCHANGED_HEADER: [
                f'{name}: {message}' for name, messages in problems.items()
                for message in messages]})
        return wanted

    def _still(self, pk: Any, record: _Record, wanted: Mapping[str, Any]) -> None:
        """:class:`Conflict` unless ``record`` holds the values of ``wanted``."""
        changed = [name for name, value in wanted.items()
                   if to_wire(self.resource.field(name), record.get(name))
                   != to_wire(self.resource.field(name), value)]
        if changed:
            raise Conflict(f'{self.resource.name} {pk}: {", ".join(sorted(changed))} changed '
                           f'since it was read, so nothing was written. Read it again and '
                           f'decide on what it holds now.')

    def _update_unchanged(self, pk: Any, values: dict[str, Any], wanted: Mapping[str, Any],
                          limits: Limits) -> Operation[_Record]:
        """The update of a request that said what it was decided on.

        Compared here, to answer which field changed, and again by the store
        in the same step as the write, which is what makes it hold.
        """
        for last in (False, True):
            record = yield from self._visible(pk, limits)
            self._still(pk, record, wanted)
            try:
                written = yield Call(self.store.update, pk, values, expected={
                    name: record[name] for name in {*wanted, *limits.allowed}})
            except Conflict:
                # Another write landed between the two. Reading again says
                # which field it changed.
                if last:
                    raise
                continue
            if written is None:
                raise NotFound(self._not_found())
            return written
        raise AssertionError    # pragma: no cover - the loop returns or raises

    def _delete(self, pk_text: Any) -> Operation[None]:
        self._authorize('delete')
        pk = self._pk(pk_text)
        limits = yield from self._limits()
        hook = self.hooks.get('delete')
        if hook is None:
            if limits.allowed:
                yield from self._visible(pk, limits)
            if not (yield Call(self.store.delete, pk)):
                raise NotFound(self._not_found())
            return
        record = yield from self._visible(pk, limits)

        def remove(_: Any) -> Operation[None]:
            if not (yield from self._stored(Call(self.store.delete, pk))):
                raise NotFound(self._not_found())
        with self._business_errors('delete'), _attempt(), _write_steps():
            yield from _hooked(hook, (dict(record),), remove)

    def _act_once(self, pk_text: Any, name: str, body: Any, idempotency_key: str | None,
                  caller: str | None) -> Operation[Any]:
        try:
            spec = self.resource.action(name)
        except KeyError:
            raise NotFound(f'{self.resource.name} has no action {name!r}.')
        if spec.on_collection != (pk_text is None):
            # Each is served at its own path, so a key where none goes (or
            # none where one does) is a path this action does not have.
            raise NotFound(f'{self.resource.name}.{name} runs on '
                           + ('the collection, not on a record.' if spec.on_collection
                              else 'one record, named by its key.'))
        self._authorize(spec)
        if spec.on_collection:
            # '-' is no key: the scope of a collection action's key cannot
            # meet a record's.
            with self._business_errors(spec):
                return (yield from self._once(
                    idempotency_key, caller, f'-/{name}', body,
                    lambda: self._act_on_collection(spec, name, body),
                    secret=_write_only(spec.params)))
        pk = self._pk(pk_text)
        with self._business_errors(spec):
            return (yield from self._once(idempotency_key, caller, f'{pk_text}/{name}', body,
                                          lambda: self._act(spec, pk, name, body),
                                          secret=_write_only(spec.params)))

    @contextlib.contextmanager
    def _business_errors(self, operation: str | ActionSpec) -> Iterator[None]:
        """Answer a :class:`~remote_framework.DomainError` as the contract declares it.

        One the operation lists goes out with its status, code and values. One
        it does not list is a mistake of this service when it raised it, and
        says so in the log; when it came from another service it is answered
        as any other failure of that service, by its status alone, since the
        caller was never promised it.
        """
        try:
            yield
        except DomainError as error:
            spec: ErrorSpec = type(error).__remote_contract__
            what = f"{self.resource.name}.{getattr(operation, 'name', operation)}"
            if spec in self.resource.errors_for(operation):
                raise business_error(what, error) from error
            if error.status_code is not None:
                from .exceptions import exception_for_status
                with _dependencies():
                    raise exception_for_status(error.status_code)(
                        f'{spec.code}: {error.message}',
                        status_code=error.status_code) from error
            logger.error(
                '%s raised %s, which its contract does not declare, so the caller got a 500. '
                'List it: %s', what, spec.name,
                f"errors={{{operation!r}: [{spec.name}]}} on the resource"
                if isinstance(operation, str) else f'@action(errors=[{spec.name}])')
            raise ContractViolation(
                'The service refused the request with an error its own contract does not '
                'declare. The details are in its log.') from error

    def _act_on_collection(self, spec: ActionSpec, name: str, body: Any) -> Operation[Any]:
        """An action with no record: the parameters in, a message or nothing out.

        No read, no conditional write and so no retry on a conflict: there is
        no record whose change could collide. It runs once per request.
        """
        params = self._params(spec, {} if body is None else body)
        with _attempt(), _dependencies():
            result = yield Call(self.actions[name], **params)
        if spec.message is not None:
            return self._answer(spec, result)
        if result is not None:
            raise TypeError(f'the {name} action runs on the collection and answers '
                            f'nothing, as declared; it returned {type(result).__name__}')
        return None

    def _act(self, spec: ActionSpec, pk: Any, name: str, body: Any) -> Operation[Any]:
        params: dict[str, Any] = {}
        answered: dict[str, Any] = {}

        def decide(record: _Record, write: _Write) -> Operation[_Record]:
            if not params:
                params.update(self._params(spec, {} if body is None else body))
            with _dependencies():
                # A deep copy: with no changes returned, `record` is the answer,
                # and a message edited in place inside a shallow copy would be
                # shown to the caller without ever being stored.
                result = yield Call(self.actions[name], copy.deepcopy(record), **params)
            changes, answered['message'] = _decided(spec, result)
            if not changes:
                return record
            return (yield from write(changes))
        limits = yield from self._limits()
        record = yield from self._cycle(pk, name, decide, limits)
        if spec.message is not None:
            return self._answer(spec, answered.get('message'))
        if spec.returns == 'nothing':
            return None
        return self._out(record)

    def _answer(self, spec: ActionSpec, message: Any) -> Any:
        """An action's message as it goes on the wire, or ContractViolation."""
        holder = FieldSpec(name=spec.name, type=spec.message)
        wire = to_wire(holder, message)
        problem = 'missing' if wire is None else value_problem(holder, wire)
        if problem:
            logger.error('%s.%s answered something that breaks the contract, so it was '
                         'not sent: %s', self.resource.name, spec.name, problem)
            raise ContractViolation(
                'The service produced an answer that breaks its own contract, and did '
                'not send it. The details are in its log.')
        return wire

    def _once(self, key: str | None, caller: str | None, what: str, body: Any,
              run: Callable[[], Operation[_T]], secret: Sequence[str] = ()) -> Operation[_T]:
        """``run()`` once per ``Idempotency-Key``; a repeat gets its answer.

        The key is scoped by resource, operation, record and caller, so one
        client's key never answers another's request; and it is tied to the
        body, so a key sent again with a different request is refused rather
        than answered with something the client did not ask for. Only an
        answer is kept: a request that fails releases the key, and its
        repeat runs again, as a request that never arrived would.

        The body's fingerprint is an HMAC under the service's idempotency
        secret, when it has one; without one, a body that carries a value of a
        write-only field (``secret``) is served without being remembered, as
        a plain hash of a password in a shared store is a dictionary attack
        away from the password itself.
        """
        if key is None or self.idempotency is None:
            with _attempt(self._request(key, caller, what)):
                return (yield from run())
        if not isinstance(key, str) or not 1 <= len(key) <= 255 \
                or not key.isascii() or not key.isprintable():
            raise InvalidInput({'Idempotency-Key': [
                'between 1 and 255 printable ASCII characters, such as a UUID']})
        # Hashed: a cache key has its own limits on length and characters,
        # and the key a client chose never appears in the store.
        scoped = self._scoped(key, caller, what)
        request = self._request(key, caller, what)
        fingerprint = self._fingerprint(body, secret)
        if fingerprint is None:
            logger.warning('%s: an Idempotency-Key request carries %s, which is '
                           'write-only, and REMOTE_MODEL_IDEMPOTENCY_SECRET is not set, so '
                           'it is served without being remembered and a repeat runs '
                           'again. Set the secret to keep it',
                           self.resource.name, ', '.join(secret))
            with _attempt(request):
                return (yield from run())
        state, answer = yield Call(self.idempotency.begin, scoped, fingerprint)
        waited = state == 'running'
        if waited:
            state, answer = yield from self._await_answer(scoped, fingerprint)
        if state != 'new':
            from .observability import IDEMPOTENCY_METRIC, count
            count(IDEMPOTENCY_METRIC, {'outcome': {'done': 'waited' if waited else 'replayed',
                                                   'running': 'in_use'}.get(state, state)})
        if state == 'done':
            return answer
        if state == 'running':
            raise KeyInUse('A request with this Idempotency-Key is still being '
                           'served. Retry it once that one has answered.')
        if state == 'reused':
            raise KeyReused('This Idempotency-Key was sent with a different request. '
                            'Each request takes a key of its own.')
        try:
            with _attempt(request):
                result = yield from run()
        except GeneratorExit:
            raise
        except BaseException:
            yield Call(self.idempotency.abandon, scoped)
            raise
        try:
            yield Call(self.idempotency.finish, scoped, fingerprint, result)
        except Exception:
            # The write happened. Failing the request now would make the
            # client retry it, which is the duplicate this exists to prevent;
            # the key stays held until its lease ends instead.
            logger.exception('%s: the answer to an Idempotency-Key request could not '
                             'be kept; a repeat after its lease runs again',
                             self.resource.name)
        return result

    def _scoped(self, key: str, caller: str | None, what: str) -> str:
        parts = [self.resource.name, what, '' if caller is None else str(caller), key]
        if self.scope.rules:
            # A gateway calls for every user under one name, and the answer
            # kept is a record of one of them. Who they are and not what the
            # scope answered: that can change between a write and its repeat,
            # which would then run again.
            context = current_context()
            parts += [context.tenant or '', context.user_id or '']
        return hashlib.sha256('\x1f'.join(parts).encode()).hexdigest()

    def _request(self, key: str | None, caller: str | None, what: str) -> str | None:
        """What :func:`request_key` derives from, or ``None`` with no usable key.

        Another digest than the stored answer's, so the one never gives the
        other away; 32 hex digits, like an attempt's.
        """
        if not isinstance(key, str) or not 1 <= len(key) <= 255 \
                or not key.isascii() or not key.isprintable():
            return None
        scoped = self._scoped(key, caller, what)
        return hashlib.sha256(f'request\x1f{scoped}'.encode()).hexdigest()[:32]

    def _fingerprint(self, body: Any, secret: Sequence[str]) -> str | None:
        """What ties a key to its body, or ``None`` when it may not be kept."""
        canonical = json.dumps(body, sort_keys=True, default=str,
                               separators=(',', ':')).encode()
        key = self._idempotency_secret()
        if key:
            return hmac.new(key, canonical, hashlib.sha256).hexdigest()
        if any(isinstance(part, dict) and part.get(name) is not None
               for part in _parts(body) for name in secret):
            return None
        return hashlib.sha256(canonical).hexdigest()

    def _idempotency_secret(self) -> bytes | None:
        key = self.idempotency_secret
        if key is None:
            from .config import SETTINGS
            key = SETTINGS.get_value('REMOTE_MODEL_IDEMPOTENCY_SECRET')
        if not key:
            return None
        return key if isinstance(key, bytes) else str(key).encode()

    def _await_answer(self, scoped: str, fingerprint: str) -> Operation[tuple[str, Any]]:
        """Wait for the request that holds ``scoped`` to answer.

        A repeat that arrives while the first request is still running is
        almost always the same client after a timeout: the first one is about
        to finish. Refusing it with a 409 handed the client an error while
        the work went on to completion -- a charge with no order behind it,
        in the production system. Waiting turns that repeat into the answer.
        The wait ends at the request's own deadline, so it never outlives
        the caller's patience, and at ``REMOTE_MODEL_IDEMPOTENCY_WAIT``, so a
        request stuck for minutes does not pin every repeat's thread with it.

        ``('done', answer)``; ``('new', None)`` if the first request failed
        and let the key go, so this one now runs; or still ``('running', None)``.
        """
        from .deadlines import remaining_time
        patience = self._idempotency_wait()
        remaining = remaining_time()
        if remaining is not None:
            patience = min(patience, remaining)
        if patience <= 0:
            return 'running', None
        give_up = time.monotonic() + patience
        pause = 0.02
        while True:
            left = give_up - time.monotonic()
            if left <= 0:
                return 'running', None
            yield Wait(min(pause, left), time.sleep)
            pause = min(pause * 2, 0.25)
            state, answer = yield Call(self.idempotency.begin, scoped, fingerprint)
            if state != 'running':
                return state, answer

    def _idempotency_wait(self) -> float:
        if self.idempotency_wait is not None:
            return max(0.0, float(self.idempotency_wait))
        from .config import SETTINGS
        return max(0.0, float(SETTINGS.get_value('REMOTE_MODEL_IDEMPOTENCY_WAIT', 10.0)))

    def _cycle(self, pk: Any, what: str,
               decide: Callable[[_Record, _Write], Operation[_Record]],
               limits: Limits) -> Operation[_Record]:
        """Read, ``decide(record, write)``, and write only if nothing changed in
        between; on a conflict, all of it again. The written record."""
        def run() -> Operation[_Record]:
            record = yield from self._visible(pk, limits)
            seen = self._seen(record)

            def write(changes: _Record) -> Operation[_Record]:
                try:
                    written = yield from self._stored(
                        Call(self.store.update, pk, changes, expected=seen))
                except Conflict as conflict:
                    raise _LostRace(str(conflict)) from conflict
                if written is None:
                    raise NotFound(self._not_found())
                return written
            # Each run asks again what to write with it.
            with _write_steps():
                return (yield from decide(record, write))
        return (yield from self._retried(str(pk), what, run))

    def _retried(self, subject: str, what: str,  # type: ignore[return]  # count() never ends
                 run: Callable[[], Operation[_T]]) -> Operation[_T]:
        """``run()``, again after each race it loses, as many times and for as long
        as the settings allow; then a :class:`Conflict`."""
        retries = self._conflict_retries()
        patience = self._conflict_patience()
        started = time.monotonic()
        for attempt in itertools.count():
            try:
                return (yield from run())
            except _LostRace:
                # A wait before the next run, random and growing: twenty
                # requests on one row that all retry at once collide again,
                # and the same few lose every round.
                pause = _conflict_pause(attempt)
                spent = time.monotonic() - started
                left = remaining_time()
                from .observability import CONFLICT_METRIC, count
                if attempt >= retries or spent + pause > patience \
                        or (left is not None and pause >= left):
                    count(CONFLICT_METRIC, {'resource': self.resource.name,
                                            'outcome': 'exhausted'})
                    raise Conflict(
                        f'{self.resource.name} {subject}: the record kept changing while '
                        f'{what} ran ({attempt + 1} attempts in {spent:.2f}s); nothing '
                        f'was written. Retry it.')
                count(CONFLICT_METRIC, {'resource': self.resource.name, 'outcome': 'retried'})
                yield Wait(pause, _sleep)

    def _seen(self, record: Mapping[str, Any]) -> dict[str, Any]:
        # Every scalar field the implementation was shown, not only the ones it
        # changes: a reservation writes `reserved` but decided on `quantity`.
        # The key is in the WHERE already; lists are left to the store.
        return {f.name: record[f.name] for f in self.resource.fields
                if not f.pk and not f.stored_as_json and f.name in record}

    def _conflict_retries(self) -> int:
        if self.conflict_retries is not None:
            return self.conflict_retries
        from .config import SETTINGS
        return max(0, int(SETTINGS.get_value('REMOTE_MODEL_ACTION_CONFLICT_RETRIES',
                                             DEFAULT_CONFLICT_RETRIES)))

    def _conflict_patience(self) -> float:
        if self.conflict_patience is not None:
            return max(0.0, float(self.conflict_patience))
        from .config import SETTINGS
        return max(0.0, float(SETTINGS.get_value('REMOTE_MODEL_ACTION_CONFLICT_PATIENCE',
                                                 DEFAULT_CONFLICT_PATIENCE)))

    def _params(self, spec: ActionSpec, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise InvalidInput({'non_field_errors': ['the body has to be a JSON object']})
        if self.usage is not None:
            self.usage.passed(self.resource.name, spec.name, body)
        errors = _undeclared(body, spec.params, f'a parameter of {spec.name}')
        values: dict[str, Any] = {}
        for param in spec.params:
            if param.name not in body:
                if param.has_default:
                    values[param.name] = param.default
                elif param.nullable:
                    values[param.name] = None
                else:
                    errors[param.name] = ['required']
                continue
            value = body[param.name]
            if value is None:
                if param.nullable:
                    values[param.name] = None
                else:
                    errors[param.name] = ['may not be null']
                continue
            try:
                values[param.name] = _from_wire(param, value)
            except ValueError as error:
                errors[param.name] = [str(error)]
        if errors:
            raise InvalidInput(errors)
        return values

    # --- the rules ---

    def _pk(self, text: Any) -> Any:
        """The key from its text in a URL; one that cannot be a key names no record."""
        if isinstance(text, self.resource.pk.type) and not isinstance(text, bool):
            return text
        try:
            return parse_value(self.resource.pk, str(text))
        except ValueError:
            raise NotFound(self._not_found())

    def _not_found(self) -> str:
        return f'No {self.resource.name} has that {self.resource.pk.name}.'

    def _in(self, body: Any, creating: bool, partial: bool,
            pk: Any, limits: Limits, check: bool = True) -> Operation[dict[str, Any]]:
        """What a write stores, from its body, field by field.

        Read-only fields are ignored rather than refused: a client may send back
        the whole record it read, and the contract says whose value stands. A
        name the contract does not declare is refused. ``check=False`` leaves
        the store's own check to the store: a batch's runs in its transaction.
        """
        if not isinstance(body, dict):
            raise InvalidInput({'non_field_errors': ['the body has to be a JSON object']})
        if self.usage is not None:
            self.usage.wrote(self.resource.name, body)
        errors = _undeclared(body, self.resource.fields, f'a field of {self.resource.name}')
        values: dict[str, Any] = {}
        for spec in self.resource.fields:
            if spec.read_only and creating and spec.has_initial:
                # The contract's word for where it starts. Before any hook,
                # which sees it and may still set another value.
                values[spec.name] = spec.initial
                continue
            if spec.read_only or (spec.pk and not creating):
                continue    # a body cannot move a record to another key
            if spec.name not in body:
                if partial:
                    continue
                if spec.has_default:
                    # A list's default is a tuple: immutable, so no two
                    # records can end up sharing one list.
                    values[spec.name] = spec.default
                elif spec.nullable:
                    values[spec.name] = None
                else:
                    errors[spec.name] = ['required: the contract says a write '
                                         'carries it']
                continue
            value = body[spec.name]
            if value is None:
                if spec.nullable:
                    values[spec.name] = None
                else:
                    errors[spec.name] = ['may not be null']
                continue
            try:
                values[spec.name] = _from_wire(spec, value)
            except ValueError as error:
                errors[spec.name] = [str(error)]
        for name, messages in limits.refused(values).items():
            errors.setdefault(name, []).extend(messages)
        # Only the values that passed: a store asked about a value of the
        # wrong type would raise instead of answering.
        refused = (yield Call(self.store.check, values, pk)) if check else {}
        for name, messages in refused.items():
            errors.setdefault(name, []).extend(messages)
        if errors:
            raise InvalidInput(errors)
        return values

    def _out(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """A stored record as it goes on the wire, or ContractViolation."""
        # A write-only field is stored and never answered.
        wire = {spec.name: to_wire(spec, record.get(spec.name))
                for spec in self.resource.fields if not spec.write_only}
        problems = record_problems(self.resource, wire)
        if problems:
            logger.error('%s %r breaks the contract, so it was not sent: %s',
                         self.resource.name, record.get(self.resource.pk.name),
                         '; '.join(problems))
            raise ContractViolation(
                'The service produced a record that breaks its own contract, '
                'and did not send it. The details are in its log.')
        return wire


# --- AN IN-MEMORY STORE -------------------------------------------------------

def _matches(record: Mapping[str, Any], condition: Condition) -> bool:
    value = record.get(condition.field)
    lookup, wanted = condition.lookup, condition.value
    if lookup == 'isnull':
        result = (value is None) is wanted
    elif value is None:
        # NULL matches no comparison -- and its negation keeps the row. That
        # is the ORM's meaning, not SQL's: Django writes exclude(stock__gt=2)
        # as NOT (stock > 2 AND stock IS NOT NULL), so a NULL stock is not
        # excluded. Three-valued logic would drop it, and the fake would
        # answer fewer rows than production.
        result = False
    elif lookup == 'exact':
        result = value == wanted
    elif lookup == 'in':
        result = value in wanted
    elif lookup == 'gt':
        result = value > wanted
    elif lookup == 'gte':
        result = value >= wanted
    elif lookup == 'lt':
        result = value < wanted
    elif lookup == 'lte':
        result = value <= wanted
    elif lookup == 'contains':
        result = wanted in value
    elif lookup == 'icontains':
        result = wanted.casefold() in value.casefold()
    elif lookup == 'startswith':
        result = value.startswith(wanted)
    elif lookup == 'endswith':
        result = value.endswith(wanted)
    else:
        # The contract's lookups are closed; one arriving here is
        # a bug, and must not quietly become `exact` as MockBackend's did.
        raise ConfigurationError(f'MemoryStore cannot apply the lookup {lookup!r}')
    return not result if condition.negated else result


def _searched(record: Mapping[str, Any], query: Query) -> bool:
    return all(any(term.casefold() in str(record.get(name) or '').casefold()
                   for name in query.searched_fields)
               for term in query.search)


class _Reverse:
    """Wraps a sort key so that it orders backwards."""

    __slots__ = ('key',)

    def __init__(self, key: Any) -> None:
        self.key = key

    def __lt__(self, other: _Reverse) -> bool:
        return other.key < self.key

    # Any, not object: only ever compared with another _Reverse.
    def __eq__(self, other: Any) -> bool:
        return self.key == other.key


def _sort_key(ordering: Sequence[str]) -> Callable[[Mapping[str, Any]], list[Any]]:
    def key(record: Mapping[str, Any]) -> list[Any]:
        parts: list[Any] = []
        for name in ordering:
            value = record.get(name.lstrip('-'))
            # NULLs first ascending, as SQLite and MySQL order them.
            part = (value is not None, value)
            parts.append(_Reverse(part) if name.startswith('-') else part)
        return parts
    return key


class MemoryStore(Store):
    """Records in a list, behind a lock. The store the generated fakes run on.

    It applies exactly the contract's lookups and nothing else, and assigns
    keys the way a database would: an increasing integer, or a random UUID.
    A read-only field that is never null -- a creation date -- has to come
    from somewhere: ``generate`` maps its name to a callable, called on a
    create that does not bring the value, as a database default would be; or
    a create hook fills it. A create with neither is refused.
    """

    def __init__(self, resource: Any, records: Iterable[Mapping[str, Any]] = (),
                 generate: Mapping[str, Callable[[], Any]] | None = None) -> None:
        # The Resource class or its spec, as SQLAlchemyStore takes either:
        # one store refusing what the next accepts is a trap for whoever
        # swaps one for the other.
        resource = _resource_spec(resource)
        pk = resource.pk
        problems: list[str] = []
        if pk.read_only and pk.type is str:
            problems.append(
                f'{resource.name}.{pk.name}: the contract says the server '
                f'assigns it, and a text key has no next value to assign. '
                f'Declare it Field(pk=True, read_only=False)')
        self.generate = dict(generate or {})
        if problems:
            raise ConfigurationError('; '.join(problems))
        self.resource = resource
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []
        self._ids = itertools.count(1)
        for record in records:
            self._insert(dict(record))

    def unfilled(self) -> list[str]:
        """Read-only, never-null fields nothing here fills on a create.

        Asked by :class:`ResourceHandler` when it is built: without a create
        hook to fill them, every created record would break the contract, and
        that is better said at startup than as a 500 on the first create.
        """
        return [spec.name for spec in self.resource.fields
                if spec.read_only and not spec.pk and not spec.nullable
                and not spec.has_initial and spec.name not in self.generate]

    def _insert(self, values: dict[str, Any]) -> dict[str, Any]:
        pk = self.resource.pk
        if values.get(pk.name) is None:
            values[pk.name] = (uuid.uuid4() if pk.type is uuid.UUID
                               else next(self._ids))
        elif pk.type is int:
            # Keep the counter ahead of keys that were given explicitly.
            self._ids = itertools.count(max(values[pk.name] + 1, next(self._ids)))
        if self._find(values[pk.name]) is not None:
            raise InvalidInput({pk.name: ['a record with this key already exists']})
        record = {spec.name: copy.deepcopy(values.get(spec.name))
                  for spec in self.resource.fields}
        self._records.append(record)
        return copy.deepcopy(record)

    def _remove(self, pk: Any) -> None:
        name = self.resource.pk.name
        self._records[:] = [r for r in self._records if r[name] != pk]

    def _find(self, pk: Any) -> dict[str, Any] | None:
        name = self.resource.pk.name
        return next((r for r in self._records if r[name] == pk), None)

    def check(self, values: dict[str, Any], pk: Any = None) -> dict[str, list[str]]:
        key = values.get(self.resource.pk.name)
        with self._lock:
            if key is not None and key != pk and self._find(key) is not None:
                return {self.resource.pk.name: ['a record with this key already exists']}
        return {}

    pages_by_cursor = True

    def list(self, query: Query, limit: int,
             offset: int) -> tuple[list[dict[str, Any]], int | None]:
        with self._lock:
            found = [r for r in self._records
                     if all(_matches(r, c) for c in query.conditions)
                     and _searched(r, query)]
        place = _sort_key(query.ordering)
        found.sort(key=place)
        count: int | None = len(found)
        if query.after is not None:
            last = place({name.lstrip('-'): value
                          for name, value in zip(query.ordering, query.after, strict=True)})
            found, count = [r for r in found if last < place(r)], None
        page = [] if limit == 0 else found[offset:offset + limit]
        # Deep copies: a list or a message handed out is not the one stored,
        # or changing it would change the record behind every check.
        return [copy.deepcopy(r) for r in page], count

    def get(self, pk: Any) -> dict[str, Any] | None:
        with self._lock:
            record = self._find(pk)
            return copy.deepcopy(record) if record is not None else None

    def create(self, values: dict[str, Any]) -> dict[str, Any]:
        values = self._filled(values)
        with self._lock:
            return self._create(values, take_steps())

    def _filled(self, values: dict[str, Any]) -> dict[str, Any]:
        values = dict(values)
        for name, make in self.generate.items():
            # What a hook computed wins, as a column default yields to a value.
            if values.get(name) is None:
                values[name] = make()
        # Checked here and no longer when the store is built: a create hook
        # may be what fills these, and the store cannot know of it.
        missing = [spec.name for spec in self.resource.fields
                   if spec.read_only and not spec.pk and not spec.nullable
                   and values.get(spec.name) is None]
        if missing:
            raise ConfigurationError(
                f'{self.resource.name}: {", ".join(missing)} read-only and never null, so '
                f'the server has to fill it on every create, and nothing did. Pass '
                f'generate={{{missing[0]!r}: callable}} to the store, or fill it in a '
                f'create hook')
        return values

    def _create(self, values: dict[str, Any],
                steps: builtins.list[Callable[[Any, Any], Any]]) -> dict[str, Any]:
        """Under the lock, as the two below."""
        inserted = self._insert(values)
        # As a transaction would: a step that fails takes the record back.
        self._run_steps(steps, inserted, undo=lambda: self._remove(
            inserted[self.resource.pk.name]))
        return inserted

    #: It runs :func:`with_the_write`'s steps, under its lock.
    runs_steps_with_the_write = True

    def _run_steps(self, steps: builtins.list[Callable[[Any, Any], Any]], record: Any,
                   undo: Callable[[], Any]) -> None:
        try:
            for step in steps:
                step(copy.deepcopy(record), None)
        except BaseException:
            undo()
            raise

    def update(self, pk: Any, values: dict[str, Any],
               expected: dict[str, Any] | None = None) -> dict[str, Any] | None:
        with self._lock:
            return self._update(pk, values, expected, take_steps)

    def _update(self, pk: Any, values: dict[str, Any], expected: dict[str, Any] | None,
                asked: Callable[[], builtins.list[Callable[[Any, Any], Any]]]
                ) -> dict[str, Any] | None:
        record = self._find(pk)
        if record is None:
            return None
        steps = asked()
        if expected and any(record.get(k) != v for k, v in expected.items()):
            raise Conflict(f'{self.resource.name} {pk} changed since it was read')
        before = copy.deepcopy(record)
        record.update(copy.deepcopy(values))

        def restore() -> None:
            record.clear()
            record.update(before)
        self._run_steps(steps, record, undo=restore)
        return copy.deepcopy(record)

    def delete(self, pk: Any) -> bool:
        with self._lock:
            return self._delete(pk, take_steps())

    def _delete(self, pk: Any, steps: builtins.list[Callable[[Any, Any], Any]]) -> bool:
        record = self._find(pk)
        if record is None:
            return False
        index = self._records.index(record)
        self._records.remove(record)
        self._run_steps(steps, record, undo=lambda: self._records.insert(index, record))
        return True

    def write_many(self, writes: builtins.list[Write]) -> builtins.list[Any]:
        with self._lock:
            # Shallow: a write replaces the values of a record, never what is in one.
            before = [dict(record) for record in self._records]
            try:
                return [self._written(write) for write in writes]
            except BaseException:
                self._records[:] = before
                raise

    def _written(self, write: Write) -> Any:
        with write.named():
            if write.kind == 'create':
                return self._create(self._filled(write.values), write.steps)
            done = (self._delete(write.pk, write.steps) if write.kind == 'delete' else
                    self._update(write.pk, write.values, write.expected, lambda: write.steps))
            if not done and write.expected is not None:
                raise Conflict(f'{self.resource.name} {write.pk} was deleted since it was read')
            return done or None

    def records(self) -> builtins.list[dict[str, Any]]:
        """Every record, for a test to look at."""
        with self._lock:
            return [copy.deepcopy(r) for r in self._records]


class AsyncMemoryStore(AsyncStore):
    """A :class:`MemoryStore` behind coroutines, for testing an async service.

    The same records, keys, lookups and conditional writes -- it is a
    :class:`MemoryStore` inside -- with each method a coroutine that lets the
    loop run other requests before it touches them, as a real driver's await
    would: two actions on one record interleave here as they do against a
    database, and a lost race is retried as it is there.
    """

    #: It runs :func:`with_the_write`'s steps, as the store inside does.
    runs_steps_with_the_write = True
    pages_by_cursor = True

    def __init__(self, resource: Any, records: Iterable[Mapping[str, Any]] = (),
                 generate: Mapping[str, Callable[[], Any]] | None = None) -> None:
        self.memory = MemoryStore(resource, records, generate=generate)
        self.resource = self.memory.resource

    def unfilled(self) -> builtins.list[str]:
        return self.memory.unfilled()

    async def check(self, values: dict[str, Any],  # type: ignore[override]  # the async form
                    pk: Any = None) -> dict[str, builtins.list[str]]:
        await asyncio.sleep(0)
        return self.memory.check(values, pk)

    async def list(self, query: Query, limit: int,  # type: ignore[override]  # the async form
                   offset: int) -> tuple[builtins.list[dict[str, Any]], int | None]:
        await asyncio.sleep(0)
        return self.memory.list(query, limit, offset)

    async def get(self, pk: Any) -> dict[str, Any] | None:  # type: ignore[override]  # async form
        await asyncio.sleep(0)
        return self.memory.get(pk)

    async def create(self, values: dict[str, Any]  # type: ignore[override]  # the async form
                     ) -> dict[str, Any]:
        await asyncio.sleep(0)
        return self.memory.create(values)

    async def update(self, pk: Any, values: dict[str, Any],  # type: ignore[override]  # async
                     expected: dict[str, Any] | None = None) -> dict[str, Any] | None:
        await asyncio.sleep(0)
        return self.memory.update(pk, values, expected=expected)

    async def delete(self, pk: Any) -> bool:  # type: ignore[override]  # the async form
        await asyncio.sleep(0)
        return self.memory.delete(pk)

    async def write_many(self, writes: builtins.list[Write]  # type: ignore[override]  # async
                         ) -> builtins.list[Any]:
        await asyncio.sleep(0)
        return self.memory.write_many(writes)

    def records(self) -> builtins.list[dict[str, Any]]:
        """Every record, for a test to look at."""
        return self.memory.records()


__all__ = ['AsyncMemoryStore', 'AsyncStore', 'ContractViolation', 'HandlerError', 'InvalidInput', 'KeyInUse', 'KeyReused',
           'MemoryStore',
           'NotFound', 'Page', 'Query', 'ResourceHandler', 'Store', 'Write', 'attempt_key',
           'request_key', 'take_steps', 'to_wire', 'with_the_write']
