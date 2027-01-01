"""An event, from the write it belongs to, to your queue.

:func:`~remote_framework.handler.with_the_write` puts a row beside a record in one
transaction, which is the half of an outbox that a service cannot get wrong twice:
no order without its event, no event without its order. This is the other half,
the one everybody writes by hand: the table, and the process that takes what is in
it to the queue::

    # orders/events.py
    outbox = SQLAlchemyOutbox(outbox_table(metadata), engine, send=publish)

    # in a hook or an action
    outbox.add(lambda order: Orders.OrderPlaced(order=order['id']))

    # beside the service
    #   remote relay orders.events:outbox

    # in the worker of another service
    placed = Event.from_json(raw).read(Orders)

**Declared, or free.** An event the contract declares
(:class:`~remote_framework.DomainEvent`) is checked when it is written and when it is
read, ``contract diff`` judges its changes, and it travels as a CloudEvent, which other
languages have libraries for. One that is only a name and a dictionary,
``outbox.add('order-placed', {...})``, is sent as it is given.

**It is not a queue.** ``send`` is yours, and so are the broker, who subscribes, and
what they do when it goes wrong. What is here ends when ``send`` returns.

**At least once.** A row is deleted after ``send`` returned, so a relay that dies
between the two sends it again. ``event.id`` is the same both times: whoever
receives it drops the one it has seen.

**In the order they were written, when nothing fails.** An event that fails waits
and the rest go on without it, so that one nobody can send does not stop them all;
and two relays take turns. What depends on the order has to read the record.

**Nothing is given up.** An event that keeps failing is tried again, less and less
often, up to once an hour, and each time it is logged. It is yours to delete.

The Django one is :class:`remote_framework.django.outbox.DjangoOutbox`.
"""

from __future__ import annotations

import datetime
import inspect
import json
import logging
import threading
import uuid
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, overload

from . import codec
from .concurrency import capture, restore
from .contract import (
    MAX_EVENT_TYPE,
    DomainEvent,
    FieldSpec,
    ServiceSpec,
    contract_of,
    event_class,
)
from .effects import is_async
from .exceptions import ConfigurationError
from .handler import in_a_write, to_wire, with_the_write
from .wire import completed, event_problems

if TYPE_CHECKING:
    import sqlalchemy as sa

logger = logging.getLogger('remote_framework.outbox')

#: How many rows a pass takes, and holds locked while it sends them.
BATCH = 100

#: The longest wait before an event that failed is tried again, and before a
#: relay that cannot send anything tries at all. Seconds.
MAX_WAIT = 3600.0
MAX_PAUSE = 30.0

#: The longest type of an event, which is what its column holds.
MAX_TYPE = MAX_EVENT_TYPE

#: The CloudEvents a declared event is written as, and the ones that are read.
SPEC_VERSION = '1.0'

#: Where each part of a request's context travels in a CloudEvent. The trace and the
#: correlation are documented extensions of the specification, with these names; the user
#: is the one of its auth context, ``authid``, which needs ``authtype`` beside it.
_ATTRIBUTES = {'tenant': 'tenantid', 'user_id': 'authid', 'correlation_id': 'correlationid',
               'traceparent': 'traceparent', 'tracestate': 'tracestate',
               'deadline_ms': 'deadlinems'}
#: The kind of principal ``user_id`` is. Anything else there is no user of ours.
_USER = 'app_user'

#: What an event says: its data, or a function of the record that gives it.
Data = Mapping[str, Any] | Callable[[Any], Mapping[str, Any]]

#: An event the contract declares, or a function of the record that gives it.
Declared = DomainEvent | Callable[[Any], DomainEvent]


@dataclass(frozen=True)
class Event:
    """Something that happened, as it is sent."""

    #: Unique, and the same each time it is sent.
    id: str
    type: str
    #: When it was written, in UTC.
    created: datetime.datetime
    data: dict[str, Any] = field(default_factory=dict)
    #: The request it came from, for :func:`remote_framework.concurrency.restore`:
    #: the user, the tenant, the correlation id and the trace.
    context: dict[str, Any] = field(default_factory=dict)
    #: The service a declared event comes from, as ``/orders``: with ``id``, what tells it
    #: from any other. ``None`` for an event no contract declares.
    source: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """As it travels: a CloudEvent when a contract declares it."""
        if self.source is None:
            return {'id': self.id, 'type': self.type, 'created': codec.to_json(self.created),
                    'data': self.data, 'context': self.context}
        found = {'specversion': SPEC_VERSION, 'id': self.id, 'source': self.source,
                 'type': self.type, 'time': codec.to_json(self.created),
                 'datacontenttype': 'application/json'}
        if self.context.get('user_id') is not None:
            found['authtype'] = _USER
        found.update({attribute: self.context[key] for key, attribute in _ATTRIBUTES.items()
                      if self.context.get(key) is not None})
        return {**found, 'data': self.data}

    def to_json(self) -> str:
        """What to put in the queue. Of a declared event, a CloudEvent in its JSON format,
        whose media type is ``application/cloudevents+json``."""
        return json.dumps(self.as_dict())

    @overload
    @classmethod
    def now(cls, type: DomainEvent, *, context: dict[str, Any] | None = None) -> Event: ...

    @overload
    @classmethod
    def now(cls, type: str, data: Mapping[str, Any],
            context: dict[str, Any] | None = None) -> Event: ...

    @classmethod
    def now(cls, type: str | DomainEvent, data: Mapping[str, Any] | None = None,
            context: dict[str, Any] | None = None) -> Event:
        """An event of this moment and, unless another is given, of the request being
        served: one of a contract, or a type and its data.

        One of a contract is checked against it, and ``ValueError`` says what is wrong,
        by field and never by value.
        """
        source = None
        if isinstance(type, DomainEvent):
            if data is not None:
                raise TypeError('an event of a contract says its own data')
            type, data, source = _written(type)
        elif data is None:
            raise TypeError('an event that is only a name takes its data too: '
                            'Event.now(type, data)')
        else:
            data = codec.to_json(dict(data))
        # Without the request's deadline: whoever receives it starts long after.
        context = capture(deadline=False) if context is None else context
        unknown = sorted(context.keys() - _ATTRIBUTES.keys()) if source else []
        if unknown:
            raise ValueError(f"{', '.join(unknown)}: the context of an event of a contract is "
                             f"what capture() gives, which has a place in a CloudEvent. Put "
                             f"anything else in the event's own fields")
        return cls(id=str(uuid.uuid4()), type=type,
                   created=datetime.datetime.now(datetime.timezone.utc),
                   data=data, context=context, source=source)

    @classmethod
    def from_json(cls, text: str | bytes) -> Event:
        """The event :meth:`to_json` wrote, on the other side of the queue: of a contract
        or not. Any other CloudEvent in JSON is read too."""
        found = json.loads(text)
        if 'specversion' in found:
            return cls._from_cloud_event(found)
        return cls(id=found['id'], type=found['type'], created=_moment(found['created']),
                   data=found['data'], context=found['context'])

    @classmethod
    def _from_cloud_event(cls, found: dict[str, Any]) -> Event:
        # An attribute that is null is one that is not there.
        given = {name: value for name, value in found.items() if value is not None}
        if given.get('specversion') != SPEC_VERSION:
            raise ValueError(f'a CloudEvent of a version other than {SPEC_VERSION}')
        missing = [name for name in ('id', 'source', 'type') if not given.get(name)]
        if missing:
            raise ValueError(f"a CloudEvent without {', '.join(missing)}")
        if 'data_base64' in given:
            raise ValueError('a CloudEvent whose data is not JSON')
        context = {key: given[attribute] for key, attribute in _ATTRIBUTES.items()
                   if attribute in given}
        if given.get('authtype') != _USER:
            context.pop('user_id', None)
        return cls(id=given['id'], type=given['type'], source=given['source'],
                   # Optional there, and always in one of ours.
                   created=_moment(given['time']) if 'time' in given
                   else datetime.datetime.now(datetime.timezone.utc),
                   data=given.get('data', {}), context=context)

    def read(self, service: object) -> DomainEvent | None:
        """What it says, as the class ``service`` declares it with; ``None`` when its type is
        none of that contract's: another service's, or one newer than this copy. ``service``
        is the class decorated with ``@service``, or a ``ServiceSpec``.

        ``ValueError`` when the data is not what the contract says, naming the fields and
        never their values. Sending it again would not help.
        """
        spec = service if isinstance(service, ServiceSpec) else contract_of(service)
        if not isinstance(spec, ServiceSpec):
            raise TypeError(f'read() takes the class decorated with @service, not {service!r}')
        declared = next((event for event in spec.events if event.type == self.type), None)
        if declared is None:
            return None
        problems = event_problems(declared.fields, self.data, reading=True)
        if problems:
            raise ValueError(f"the event {self.id} is not the {declared.name} that "
                             f"{spec.name} {spec.version} declares: {'; '.join(problems)}")
        from .client import _from_wire
        data = completed(declared.fields, self.data, to_wire)
        return event_class(declared)(**{each.name: _from_wire(each, data[each.name])
                                        for each in declared.fields})


def _moment(text: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))


def _written(event: DomainEvent) -> tuple[str, dict[str, Any], str]:
    """The type, the data on the wire and the source of an event of a contract."""
    spec = type(event).__remote_contract__
    service = getattr(type(event), '__remote_service__', None)
    if service is None:
        raise ConfigurationError(
            f'{spec.name} is in no service, so it has no type a consumer could look for. '
            f'Declare it inside the class decorated with @service')
    data = {each.name: _as_wire(each, getattr(event, each.name)) for each in spec.fields}
    problems = event_problems(spec.fields, data)
    if problems:
        raise ValueError(f"{spec.name} was not written, because it breaks its own contract: "
                         f"{'; '.join(problems)}")
    return spec.type, data, f'/{contract_of(service).name}'


def _as_wire(spec: FieldSpec, value: Any) -> Any:
    try:
        return to_wire(spec, value)
    except (AttributeError, TypeError):
        # Of another type: a date already as text, which is right, or anything else, which
        # the check says.
        return value


def _free(type: Any, data: Data | None, context: dict[str, Any]) -> Callable[[Any], Event]:
    """What makes, of the record, an event that no contract declares."""
    if data is None:
        raise TypeError('an event that is only a name takes its data too: '
                        'outbox.add(type, data)')
    if not isinstance(type, str) or not 0 < len(type) <= MAX_TYPE:
        raise ValueError(f'the type of an event has 1 to {MAX_TYPE} characters, not {type!r}')
    return lambda record: Event.now(type, data(record) if callable(data) else data, context)


def _declared(event: Declared, context: dict[str, Any]) -> Callable[[Any], Event]:
    """What makes, of the record, an event of a contract."""
    def make(record: Any) -> Event:
        made = event(record) if callable(event) else event
        if not isinstance(made, DomainEvent):
            raise TypeError(f'the function given to outbox.add() returned a '
                            f'{made.__class__.__name__}, and an event of the contract was '
                            f'expected')
        return Event.now(made, context=context)
    if not isinstance(event, DomainEvent) and (inspect.isclass(event) or not callable(event)):
        got = (f'the class {event.__name__}' if inspect.isclass(event)
               else f'a {event.__class__.__name__}')
        raise TypeError(f"outbox.add() takes an event, or a function of the record that gives "
                        f"one: outbox.add(lambda order: Orders.OrderPlaced(order=order['id'])). "
                        f"It got {got}")
    return make


@dataclass(frozen=True)
class Passed:
    """What one pass over the table did."""

    sent: int = 0
    failed: int = 0


class Outbox(ABC):
    """Where the events wait, and what takes them to the queue.

    ``send(event)`` puts one in yours, and returns only once the queue has it: a
    client that sends in the background has to be waited for, because the event is
    deleted when ``send`` returns. What it raises keeps the event here.
    """

    def __init__(self, send: Callable[[Event], Any]) -> None:
        if is_async(send):
            raise ConfigurationError(
                'send is an async function, and the relay runs on no event loop. Give a '
                'plain one, that calls the queue\'s blocking client')
        self.send = send
        #: The last events of writes to a ``MemoryStore``, which has no table to keep
        #: them in: what a test with ``fake()`` looks at. They are never sent.
        self.in_memory: deque[Event] = deque(maxlen=1000)

    @overload
    def add(self, type: Declared) -> None: ...

    @overload
    def add(self, type: str, data: Data) -> None: ...

    def add(self, type: str | Declared, data: Data | None = None) -> None:
        """Write an event with the record of the hook or action that is running::

            outbox.add(lambda order: Orders.OrderPlaced(order=order['id']))

        or, one no contract declares, a name and its data. In the transaction of its
        write: both are stored, or neither. Anywhere else there is no such write, and
        :meth:`write` is the one to call.
        """
        context = capture(deadline=False)
        make = (_declared(type, context) if data is None and not isinstance(type, str)
                else _free(type, data, context))
        if not in_a_write():
            raise RuntimeError(
                'outbox.add() writes an event with the record a hook or an action of a '
                'contract is about to write, and none is running. In a transaction of your '
                'own, call outbox.write(Event.now(type, data), connection); in Django, '
                'without the connection.')

        def step(record: Any, connection: Any) -> None:
            event = make(record)
            if connection is None:
                self.in_memory.append(event)
            else:
                self.write(event, connection)
        with_the_write(step)

    @abstractmethod
    def write(self, event: Event, connection: Any) -> None:
        """Put ``event`` in the table, in the transaction open on ``connection``: for
        a write of your own that no hook or action makes."""

    @abstractmethod
    def _taken(self, limit: int) -> AbstractContextManager[
            tuple[list[tuple[Any, Event, int]], Callable[[Any], None],
                  Callable[[Any, int, datetime.datetime], None]]]:
        """In a transaction that commits on leaving: the oldest events that are due,
        as ``(key, event, attempts)``, locked so that no other relay takes them; what
        deletes one; and what puts one off."""

    @abstractmethod
    def waiting(self) -> int:
        """How many events are in the table."""

    def relay(self, batch: int = BATCH, stop: threading.Event | None = None) -> Passed:
        """One pass: send what is waiting, the oldest first, up to ``batch``.

        Ends at the first that fails. If the queue is down, the others would fail
        too, each after its own timeout; if it is that event, it is put off, and the
        next pass starts after it. Those sent before it stay sent.
        """
        sent = 0
        with self._taken(batch) as (events, delete, put_off):
            for key, event, attempts in events:
                if stop is not None and stop.is_set():
                    break
                try:
                    with restore(event.context):
                        self.send(event)
                except Exception as error:
                    attempts += 1
                    wait = min(2.0 ** min(attempts, 20), MAX_WAIT)
                    put_off(key, attempts, datetime.datetime.now(datetime.timezone.utc)
                            + datetime.timedelta(seconds=wait))
                    # Its class alone: a connection error can repeat a URL and its password.
                    logger.error('event %s (%s) was not sent (%s), attempt %d; trying again in '
                                 '%d s', event.id, event.type, type(error).__name__, attempts,
                                 wait)
                    return Passed(sent, 1)
                delete(key)
                sent += 1
        return Passed(sent)

    def run(self, stop: threading.Event, every: float = 1.0, batch: int = BATCH) -> None:
        """Pass after pass until ``stop`` is set, looking again after ``every`` seconds
        when there was nothing left. While nothing can be sent, or the database does not
        answer, it waits longer each time, up to 30 seconds."""
        failures = 0
        while not stop.is_set():
            try:
                passed = self.relay(batch, stop)
            except Exception as error:
                logger.error('the outbox could not be read (%s); trying again',
                             type(error).__name__)
                passed = Passed(failed=1)
            if passed.sent:
                logger.info('events sent: %d', passed.sent)
            failures = failures + 1 if passed.failed and not passed.sent else 0
            if passed.sent < batch:
                stop.wait(min(every * 2 ** min(failures, 10), max(MAX_PAUSE, every)))


#: The key of the stored context that keeps the source of a declared event. The table is
#: in the migrations of every service that has one, so it gets no column for it.
_SOURCE = 'cloudevents.source'


def stored_context(event: Event) -> dict[str, Any]:
    """What the ``context`` column of ``event`` holds."""
    return event.context if event.source is None else {**event.context, _SOURCE: event.source}


def stored_event(id: str, type: str, created: datetime.datetime, data: dict[str, Any],
                 context: dict[str, Any]) -> Event:
    """The event of a row."""
    context = dict(context)
    source = context.pop(_SOURCE, None)
    return Event(id, type, created, data, context, source)


#: What ``info`` of the table says, for ``remote contract draft`` to leave it out.
OUTBOX = 'remote_framework.outbox'


def outbox_table(metadata: sa.MetaData, name: str = 'outbox_events') -> sa.Table:
    """The table of a :class:`SQLAlchemyOutbox`, in the service's own ``MetaData``: its
    migrations create it like any other."""
    import sqlalchemy as sa
    return sa.Table(
        name, metadata,
        # The order they were written in. The event's own id is random, so that
        # those of two services in one queue never share one.
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer, 'sqlite'),
                  primary_key=True, autoincrement=True),
        sa.Column('event_id', sa.String(36), nullable=False, unique=True),
        sa.Column('type', sa.String(MAX_TYPE), nullable=False),
        sa.Column('data', sa.JSON, nullable=False),
        sa.Column('context', sa.JSON, nullable=False),
        sa.Column('created', sa.DateTime(timezone=True), nullable=False),
        sa.Column('due', sa.DateTime(timezone=True), nullable=False),
        sa.Column('attempts', sa.Integer, nullable=False),
        info={OUTBOX: True})


class SQLAlchemyOutbox(Outbox):
    """An outbox in a table of :func:`outbox_table`.

    ``engine`` is what the relay reads with, or a function that gives it. It is a
    plain ``Engine``, also for a service on an ``AsyncEngine``: the relay is another
    process. :meth:`add` uses the connection of the write, of either kind.
    """

    def __init__(self, table: sa.Table, engine: sa.Engine | Callable[[], sa.Engine],
                 send: Callable[[Event], Any]) -> None:
        super().__init__(send)
        self.table, self._engine = table, engine

    @property
    def engine(self) -> sa.Engine:
        return self._engine() if callable(self._engine) else self._engine

    def write(self, event: Event, connection: sa.Connection) -> None:
        connection.execute(self.table.insert().values(
            event_id=event.id, type=event.type, data=event.data,
            context=stored_context(event),
            created=event.created, due=event.created, attempts=0))

    @contextmanager
    def _taken(self, limit: int) -> Iterator[Any]:
        import sqlalchemy as sa
        table, key = self.table.c, self.table.c.id
        now = datetime.datetime.now(datetime.timezone.utc)
        with self.engine.begin() as connection:
            rows = connection.execute(
                sa.select(self.table).where(table.due <= now).order_by(key).limit(limit)
                .with_for_update(skip_locked=True)).all()
            yield (
                [(row.id, stored_event(row.event_id, row.type, _utc(row.created), row.data,
                                       row.context), row.attempts) for row in rows],
                lambda pk: connection.execute(
                    self.table.delete().where(key == pk)),
                lambda pk, attempts, due: connection.execute(
                    self.table.update().where(key == pk)
                    .values(attempts=attempts, due=due)))

    def waiting(self) -> int:
        import sqlalchemy as sa
        with self.engine.connect() as connection:
            return int(connection.execute(
                sa.select(sa.func.count()).select_from(self.table)).scalar_one())


def _utc(when: datetime.datetime) -> datetime.datetime:
    # SQLite and MySQL keep no offset, and what was written was UTC.
    return when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)


__all__ = ['Event', 'Outbox', 'Passed', 'SQLAlchemyOutbox', 'outbox_table']
