"""An event, from the write it belongs to, to your queue.

:func:`~remote_framework.handler.with_the_write` puts a row beside a record in one
transaction, which is the half of an outbox that a service cannot get wrong twice:
no order without its event, no event without its order. This is the other half,
the one everybody writes by hand: the table, and the process that takes what is in
it to the queue::

    # orders/events.py
    outbox = SQLAlchemyOutbox(outbox_table(metadata), engine, send=publish)

    # in a hook or an action
    outbox.add('order-placed', lambda order: {'order': order['id']})

    # beside the service
    #   remote relay orders.events:outbox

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
import json
import logging
import threading
import uuid
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import codec
from .concurrency import capture, restore
from .effects import is_async
from .exceptions import ConfigurationError
from .handler import in_a_write, with_the_write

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
MAX_TYPE = 100

#: What an event says: its data, or a function of the record that gives it.
Data = Mapping[str, Any] | Callable[[Any], Mapping[str, Any]]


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

    def as_dict(self) -> dict[str, Any]:
        return {'id': self.id, 'type': self.type, 'created': codec.to_json(self.created),
                'data': self.data, 'context': self.context}

    def to_json(self) -> str:
        return json.dumps(self.as_dict())

    @classmethod
    def now(cls, type: str, data: Mapping[str, Any],
            context: dict[str, Any] | None = None) -> Event:
        """An event of this moment and, unless another is given, of the request being
        served."""
        # Without the request's deadline: whoever receives it starts long after.
        return cls(id=str(uuid.uuid4()), type=type,
                   created=datetime.datetime.now(datetime.timezone.utc),
                   data=codec.to_json(dict(data)),
                   context=capture(deadline=False) if context is None else context)

    @classmethod
    def from_json(cls, text: str | bytes) -> Event:
        """The event :meth:`to_json` wrote, on the other side of the queue."""
        found = json.loads(text)
        return cls(id=found['id'], type=found['type'],
                   created=datetime.datetime.fromisoformat(
                       found['created'].replace('Z', '+00:00')),
                   data=found['data'], context=found['context'])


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

    def add(self, type: str, data: Data) -> None:
        """Write an event with the record of the hook or action that is running.

        In the transaction of its write: both are stored, or neither. Anywhere else
        there is no such write, and :meth:`write` is the one to call.
        """
        if not isinstance(type, str) or not 0 < len(type) <= MAX_TYPE:
            raise ValueError(f'the type of an event has 1 to {MAX_TYPE} characters, not {type!r}')
        if not in_a_write():
            raise RuntimeError(
                'outbox.add() writes an event with the record a hook or an action of a '
                'contract is about to write, and none is running. In a transaction of your '
                'own, call outbox.write(Event.now(type, data), connection); in Django, '
                'without the connection.')
        context = capture(deadline=False)

        def step(record: Any, connection: Any) -> None:
            event = Event.now(type, data(record) if callable(data) else data, context)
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
            event_id=event.id, type=event.type, data=event.data, context=event.context,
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
                [(row.id, Event(row.event_id, row.type, _utc(row.created), row.data,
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
