"""Who still uses what a contract is retiring.

A field marked ``deprecated="use price_net"``, or a whole version, stays until
its last caller has moved, and only the callers were told: their process logs a
warning, in another team's log. Whoever wants to remove it needs the other
side: which services use it, and since when nobody does. The server keeps
that here, and ``remote contract usage`` prints it.

**What a server can see by itself** is what it is sent: a call to a deprecated
version, a write or an action's parameter that carries a deprecated field, a
list filtered or ordered by one. Each is noted with the caller the door
verified, never a name from a header.

**What it cannot see is a read.** Every record carries every field, and which
of them the caller looks at happens in the caller. So the client says it: a
record of a contract notes that its deprecated field was read, and the next
request to that service names it in ``X-Remote-Deprecated-Reads``. A client
that has nothing to tell sends ``none``, which is not the same as silence: a
caller that never sends the header -- one in another language, or from before
it existed -- is reported as one whose reads nobody knows. "Nobody uses it" is
only said when nobody could be hiding it.

**A table, not a metric.** No server metric is labelled by caller, because each
label is a time series kept for ever. This is one row for each deprecated thing,
way of using it and caller, with the last time: it exists only while something
is deprecated, and it is bounded (:data:`MAX_ROWS`).

Without ``REMOTE_MODEL_USAGE_STORE`` each process says it once in its log. With
``remote_framework.redis.RedisUsageStore`` every worker writes to one table.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .context import current_caller
from .contract import ServiceSpec, contract_of
from .effects import Call, Operation, is_async
from .exceptions import ConfigurationError

if TYPE_CHECKING:
    from .binding.rest import Query
    from .contract import ActionSpec, FieldSpec, ResourceSpec

    #: What a caller did, to what, and who it was.
    Row = tuple[str, str, str]
    #: The deprecated fields among some, by name: the item each one is, if it is
    #: deprecated itself, and those inside the message it holds.
    Tree = dict[str, tuple[str | None, 'Tree']]

logger = logging.getLogger('remote_framework.usage')

#: The deprecated fields the code of a client has read since its last request to
#: the service: ``Product.price,Stock.old``, or ``none``.
READS_HEADER = 'X-Remote-Deprecated-Reads'
NOTHING_READ = 'none'

#: The longest value of it a server reads and a client sends.
MAX_HEADER = 4096

#: Seconds between two notes of the same row by one process. "Last used" is
#: read in days; writing it on every request would cost a round trip each.
EVERY = 60.0

#: How many rows one process keeps. Past it a new caller is counted with
#: :data:`OTHERS`: behind a door that authenticates people, each is a caller.
MAX_ROWS = 2000
OTHERS = '(others)'

CALLED, WRITTEN, FILTERED, ORDERED, READ = 'called', 'written', 'filtered', 'ordered', 'read'
#: Rows that say what is known, not what was used: since when a thing is
#: watched, and a caller that got records and does not tell what it reads.
SINCE, SILENT = 'since', 'silent'


# --- WHAT IS DEPRECATED -------------------------------------------------------------


def _tree(fields: Iterable[FieldSpec], owner: str, close: str = '') -> Tree:
    found: Tree = {}
    for spec in fields:
        inner = _tree(spec.message.fields, f'{spec.message.name}.') if spec.message else {}
        if spec.deprecated or inner:
            found[spec.name] = (f'{owner}{spec.name}{close}' if spec.deprecated else None, inner)
    return found


def _named(fields: Iterable[FieldSpec], owner: str,
           close: str = '') -> Iterator[tuple[str, FieldSpec]]:
    for spec in fields:
        if spec.deprecated:
            yield f'{owner}{spec.name}{close}', spec
        if spec.message is not None:
            yield from _named(spec.message.fields, f'{spec.message.name}.')


def _parameters(resource: ResourceSpec, action: ActionSpec) -> str:
    return f'{resource.name}.{action.name}('


@dataclass(frozen=True)
class Item:
    """One thing a contract is retiring."""

    name: str
    #: What the contract says to use instead.
    reason: str
    #: The resource whose records carry it to whoever reads one, or ``None``.
    read_from: str | None = None
    #: Whether it is a field inside a message, where no client tells its reads.
    in_a_message: bool = False


def deprecated_items(service: ServiceSpec) -> list[Item]:
    """Every deprecated thing of ``service``: itself, its fields, those of its
    messages and the parameters of its actions, in the contract's order."""
    found: dict[str, Item] = {}
    if service.deprecated is not None:
        found[service.version] = Item(service.version, service.deprecated)
    for resource in service.resources:
        for name, spec in _named(resource.fields, f'{resource.name}.'):
            inside = not name.startswith(f'{resource.name}.')
            found.setdefault(name, Item(
                name, spec.deprecated or '', None if spec.write_only or inside
                else resource.name, in_a_message=inside))
        for action in resource.actions:
            for name, spec in _named(action.params, _parameters(resource, action), ')'):
                found.setdefault(name, Item(name, spec.deprecated or '',
                                            in_a_message=not name.endswith(')')))
            if action.message is not None:
                for name, spec in _named(action.message.fields, f'{action.message.name}.'):
                    found.setdefault(name, Item(name, spec.deprecated or '', in_a_message=True))
    return list(found.values())


# --- THE SERVER'S SIDE ---------------------------------------------------------------


class MemoryUsageStore:
    """The table of one process: for a test, or a service with a single worker."""

    def __init__(self) -> None:
        self._rows: dict[str, dict[Row, float]] = {}
        self._lock = threading.Lock()

    def record(self, service: str, seen: Mapping[Row, float],
               since: Mapping[Row, float]) -> None:
        """Write the last time of each row of ``seen``, and those of ``since`` that
        have none yet."""
        with self._lock:
            rows = self._rows.setdefault(service, {})
            rows.update(seen)
            for row, when in since.items():
                rows.setdefault(row, when)

    def read(self, service: str) -> dict[Row, float]:
        """Every row of ``service``, with its time."""
        with self._lock:
            return dict(self._rows.get(service, {}))


#: Whether the client of the request being served tells what its code reads.
_TELLS: ContextVar[bool] = ContextVar('remote_framework_tells_reads', default=True)


class Usage:
    """What one served contract notes of who uses what it is retiring.

    Never fails a request, and never holds one for a store that is away: it is
    asked again after a minute, with what was noted meanwhile.
    """

    def __init__(self, service: ServiceSpec, store: Any = None, every: float = EVERY,
                 clock: Callable[[], float] = time.time) -> None:
        self.service = f'{service.name}.{service.version}'
        self.store, self.every, self._clock = store, every, clock
        self.items = {item.name: item for item in deprecated_items(service)}
        self._version = service.version if service.deprecated is not None else None
        self._fields = {r.name: _tree(r.fields, f'{r.name}.') for r in service.resources}
        self._params = {(r.name, a.name): _tree(a.params, _parameters(r, a), ')')
                        for r in service.resources for a in r.actions}
        #: The resources whose records carry a deprecated field.
        self._answers = {item.read_from for item in self.items.values()}
        self._last: dict[Row, float] = {}
        self._pending: dict[Row, float] = {}
        self._since: dict[Row, float] = {(name, SINCE, ''): clock() for name in self.items}
        self._away_until = 0.0
        self._lock = threading.Lock()

    def note(self, item: str, how: str) -> None:
        """The current caller did ``how`` to ``item`` now."""
        now = self._clock()
        row = (item, how, current_caller() or '')
        if now - self._last.get(row, 0.0) < self.every:
            return
        with self._lock:
            if row not in self._last and len(self._last) >= MAX_ROWS:
                row = (item, how, OTHERS)
                if now - self._last.get(row, 0.0) < self.every:
                    return
            first = row not in self._last
            self._last[row] = now
            if self.store is not None:
                self._pending[row] = now
        if first and how != SILENT:
            logger.info('%s is %s by %s, and it is deprecated: %s', f'{self.service} {item}',
                        how, repr(row[2]) if row[2] else 'a caller nobody identified',
                        self.items[item].reason)

    # --- what the handler shows it ---

    def called(self, resource: str, operation: str | ActionSpec) -> None:
        """An operation the caller may run is about to."""
        if self._version is not None:
            self.note(self._version, CALLED)
        if resource in self._answers and not _TELLS.get() and operation != 'delete' \
                and getattr(operation, 'returns', 'record') == 'record':
            self.note(resource, SILENT)

    def listed(self, resource: str, query: Query) -> None:
        tree = self._fields[resource]
        if not tree:
            return
        for how, names in ((FILTERED, [c.field for c in query.conditions]),
                           (ORDERED, [name.lstrip('-') for name in query.ordering])):
            self._each(tree, names, how)

    def conditioned(self, resource: str, names: Iterable[str]) -> None:
        self._each(self._fields[resource], names, FILTERED)

    def wrote(self, resource: str, body: Any) -> None:
        self._walk(self._fields[resource], body)

    def passed(self, resource: str, action: str, body: Any) -> None:
        self._walk(self._params[resource, action], body)

    def _each(self, tree: Tree, names: Iterable[str], how: str) -> None:
        for name in names:
            item, _ = tree.get(name, (None, {}))
            if item is not None:
                self.note(item, how)

    def _walk(self, tree: Tree, body: Any) -> None:
        """Note each deprecated name ``body`` carries, at any depth. A read-only one
        too: sent back with the record it came in, it is refused the day it goes."""
        if not tree or not isinstance(body, dict):
            return
        for name, (item, inner) in tree.items():
            if name not in body:
                continue
            if item is not None:
                self.note(item, WRITTEN)
            if inner:
                value = body[name]
                for part in value if isinstance(value, list) else [value]:
                    self._walk(inner, part)

    # --- what the door shows it ---

    def told(self, header: str | None) -> None:
        """What the request says its client's code has read. Asked once the caller
        is known, since it is the caller's word about itself."""
        _TELLS.set(header is not None)
        if header is None or header == NOTHING_READ:
            return
        for name in header[:MAX_HEADER].split(','):
            item = self.items.get(name.strip())
            if item is not None and item.read_from is not None:
                self.note(item.name, READ)

    def flush(self) -> Operation[None]:
        """Write what is new to the store, if there is one and it answers."""
        if self.store is None or not (self._pending or self._since) \
                or self._clock() < self._away_until:
            return
        with self._lock:
            seen, self._pending = self._pending, {}
            since, self._since = self._since, {}
        if seen or since:
            yield Call(self._write, seen, since)

    def _write(self, seen: dict[Row, float], since: dict[Row, float]) -> None:
        try:
            self.store.record(self.service, seen, since)
        except Exception as error:
            with self._lock:
                self._pending = {**seen, **self._pending}
                self._since = {**since, **self._since}
                self._away_until = self._clock() + EVERY
            # Its class alone: a connection error can repeat a URL and its password.
            logger.warning('who uses what %s is retiring was not written (%s); trying again '
                           'in %d s', self.service, type(error).__name__, EVERY)


def usage_store() -> Any:
    """The store ``REMOTE_MODEL_USAGE_STORE`` names, or ``None``."""
    from .config import instance_from_setting
    store = instance_from_setting('REMOTE_MODEL_USAGE_STORE')
    if store is None:
        return None
    for name in ('record', 'read'):
        method = getattr(store, name, None)
        if not callable(method) or is_async(method):
            raise ConfigurationError(
                f'REMOTE_MODEL_USAGE_STORE names {type(store).__name__}, which has no plain '
                f'{name}(): see remote_framework.usage.MemoryUsageStore for the two it needs')
    return store


def usage_for(service: ServiceSpec) -> Usage | None:
    """What a door notes with, or ``None`` for a contract that retires nothing."""
    return Usage(service, usage_store()) if deprecated_items(service) else None


# --- THE CLIENT'S SIDE ---------------------------------------------------------------

#: The deprecated fields read since they were last told, by service and version.
#: Of the process, not of a client: one made for a single request would be gone
#: before its next one.
_READ: dict[tuple[str, str], set[str]] = {}


def tells_reads_of(service: ServiceSpec) -> tuple[str, str] | None:
    """The key a backend tells the reads of ``service`` under, or ``None`` when no
    record of it carries a deprecated field."""
    if any(item.read_from for item in deprecated_items(service)):
        return service.name, service.version
    return None


def reads_to_tell(key: tuple[str, str]) -> str:
    """The value of :data:`READS_HEADER` for the request being sent now."""
    names = _READ.pop(key, None)
    if not names:
        return NOTHING_READ
    told = ''
    for name in sorted(names):
        if len(told) + len(name) >= MAX_HEADER:
            break
        told += f',{name}' if told else name
    return told


class Watched:
    """A deprecated field on the class of the records: reading it is noted.

    The value stays where it was, in the record's ``__dict__``, so what the
    library does with a record -- compare it, copy it, save its changes --
    reads it there and is not taken for the caller's code using it.
    """

    def __init__(self, service: ServiceSpec, resource: ResourceSpec, name: str) -> None:
        self.key, self.item, self.name = (service.name, service.version), \
            f'{resource.name}.{name}', name

    def __get__(self, record: Any, owner: type | None = None) -> Any:
        if record is None:
            return self
        try:
            value = record.__dict__[self.name]
        except KeyError:
            raise AttributeError(self.name) from None
        _READ.setdefault(self.key, set()).add(self.item)
        return value

    def __set__(self, record: Any, value: Any) -> None:
        record.__dict__[self.name] = value

    def __delete__(self, record: Any) -> None:
        record.__dict__.pop(self.name, None)


def watched_fields(service: ServiceSpec, resource: ResourceSpec) -> dict[str, Watched]:
    """What a class of records of ``resource`` gets for its deprecated fields."""
    return {spec.name: Watched(service, resource, spec.name) for spec in resource.fields
            if spec.deprecated and not spec.write_only}


# --- THE REPORT ----------------------------------------------------------------------

IN_USE, NOBODY, UNKNOWN = 'in use', 'nobody', 'unknown'


@dataclass(frozen=True)
class Use:
    """Who uses one deprecated thing, as far as can be known."""

    item: Item
    #: ``in use``, ``nobody`` or ``unknown``.
    state: str
    #: ``(how, caller, last time)``, the latest first; within the days asked for.
    uses: tuple[tuple[str, str, float], ...]
    #: Why it is not known, in sentences; empty otherwise.
    doubts: tuple[str, ...]
    #: Since when it is watched, or ``None``.
    since: float | None

    def as_dict(self) -> dict[str, Any]:
        return {'item': self.item.name, 'instead': self.item.reason, 'state': self.state,
                'watched_since': self.since, 'doubts': list(self.doubts),
                'uses': [{'how': how, 'caller': caller or None, 'last': last}
                         for how, caller, last in self.uses]}


def report(service: Any, store: Any = None, days: float = 30,
           now: float | None = None) -> list[Use]:
    """Who used each deprecated thing of ``service`` in the last ``days``.

    ``nobody`` is said only of what has been watched that long and that no
    caller could be reading without saying so.
    """
    spec = service if isinstance(service, ServiceSpec) else contract_of(service)
    store = store if store is not None else usage_store()
    if store is None:
        raise ConfigurationError(
            'REMOTE_MODEL_USAGE_STORE is not set, so each process only writes to its own log '
            'who uses what the contract retires. Set it to '
            'remote_framework.redis.RedisUsageStore, in the service and here')
    now = time.time() if now is None else now
    start = now - days * 86400
    rows: dict[Row, float] = store.read(f'{spec.name}.{spec.version}')
    found = []
    for item in deprecated_items(spec):
        uses = sorted(((how, caller, last) for (name, how, caller), last in rows.items()
                       if name == item.name and how not in (SINCE, SILENT) and last >= start),
                      key=lambda use: (-use[2], use[0], use[1]))
        since = rows.get((item.name, SINCE, ''))
        doubts = []
        if since is None:
            doubts.append('no process of the service has watched it yet')
        elif since > start:
            doubts.append(f'it has been watched for {(now - since) / 86400:.0f} of the '
                          f'{days:g} days')
        if item.in_a_message:
            doubts.append('it is inside a message, and no client tells what it reads there')
        silent = sorted(caller for (name, how, caller), last in rows.items()
                        if how == SILENT and name == item.read_from and last >= start)
        if silent:
            doubts.append(f'{", ".join(caller or "a caller nobody identified" for caller in silent)}'
                          f' got records and {"does" if len(silent) == 1 else "do"} not tell '
                          f'what {"it reads" if len(silent) == 1 else "they read"}')
        found.append(Use(item, IN_USE if uses else UNKNOWN if doubts else NOBODY,
                         tuple(uses), tuple(doubts), since))
    return found


__all__ = ['MemoryUsageStore', 'Use', 'report']
