"""Each event applied once, however many times the queue brings it.

An outbox sends an event at least once, and so does every broker: whoever receives it
gets it again when somebody died between doing the work and saying so. The usual
answer, a list of the ids already seen, has the same hole in the middle: written
before the work, a crash loses the event; written after it, a crash repeats it. Here
the line that says it was handled is written in the transaction of what it did::

    # billing/events.py
    inbox = SQLAlchemyInbox(inbox_table(metadata), engine)

    def bill(event, connection):
        placed = event.read(Orders)
        connection.execute(invoices.insert().values(order=placed.order))

    # in the worker, for each message of your queue
    inbox.once('bill-order', Event.from_json(raw), bill)

**What is applied once is what the function writes with that connection.** Both lines
are stored, or neither. A call to another service, an e-mail or a file is not in that
transaction: if the function fails after one, it happens again the next time. Give
that call a key made of the event, ``idempotency_key=event.id``, and the other
service does the same for its part.

**It is no consumer.** Reading the queue, when to try again and where to put an event
that never works are your broker's. Acknowledge the message when :meth:`Inbox.once`
returns, and not before.

The Django one is :class:`remote_framework.django.inbox.DjangoInbox`.
"""

from __future__ import annotations

import datetime
import hashlib
import json
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .effects import is_async
from .exceptions import ConfigurationError

if TYPE_CHECKING:
    import sqlalchemy as sa

    from .outbox import Event

#: The longest name of what is done once, and how much of an id the table shows.
MAX_NAME = 100
SHOWN_ID = 200

#: What an event is handled with: it gets the event and the connection to write with.
Handler = Callable[['Event', Any], Any]


class Inbox(ABC):
    """Where the service keeps which events it has handled."""

    def once(self, name: str, event: Event, handle: Callable[[Event, Any], Any]) -> bool:
        """Call ``handle(event, connection)`` unless ``name`` was done for this event.

        ``True`` when it was done now, and is stored; ``False`` when it had been done
        before, and nothing ran. Either way the message can be acknowledged. What
        ``handle`` raises goes on, with nothing stored, so that the event is handled when
        the queue brings it again.

        ``name`` says what is done once, ``'bill-order'``: two things done with one event
        have two names. Keep it when the function changes its own, or the events that come
        again are handled again.
        """
        if not isinstance(name, str) or not 0 < len(name) <= MAX_NAME:
            raise ValueError(f'the name of what is done once has 1 to {MAX_NAME} characters, '
                             f'not {name!r}')
        if is_async(handle):
            raise ConfigurationError(
                f'{name}: the function is async, and nothing here could await it inside the '
                f'transaction. Give a plain one, and from a consumer on an event loop call '
                f'await asyncio.to_thread(inbox.once, name, event, handle)')
        # The source too: an id is unique for whoever gave it. Hashed, so that it fits
        # whatever its length, and no collation takes two for the same one.
        key = hashlib.sha256(json.dumps(
            [name, event.source or '', event.id]).encode()).hexdigest()
        return self._once(key, name, event, handle)

    @abstractmethod
    def _once(self, key: str, name: str, event: Event, handle: Handler) -> bool:
        """In one transaction: store ``key``, call ``handle`` and look for ``key`` again.

        First the key, so that a second worker with the same event waits there for the
        first. And once more at the end, because PostgreSQL answers the commit of a
        transaction that failed by undoing it, with no error: a handler that caught one
        would have its event acknowledged and its work lost.
        """

    @abstractmethod
    def forget(self, older_than: datetime.timedelta) -> int:
        """Delete what was handled longer ago than that, and say how many.

        An event that comes again after it is forgotten is handled again. So it has to be
        longer than your queue keeps one, or than somebody takes to send again those
        that failed.
        """


def undone(name: str) -> RuntimeError:
    """What is raised when the transaction of a handler was undone without a word from it."""
    return RuntimeError(
        f'{name}: the function returned, but its transaction had been undone, so nothing was '
        f'stored. It caught a database error and went on, or ended the transaction itself. Let '
        f'the error out, or put what may fail in a savepoint (connection.begin_nested(), or '
        f'transaction.atomic() in Django)')


class Seen(Exception):
    """Ends the transaction of an event that had been handled."""


#: What ``info`` of the table says, for ``remote contract draft`` to leave it out.
INBOX = 'remote_framework.inbox'


def inbox_table(metadata: sa.MetaData, name: str = 'inbox_events') -> sa.Table:
    """The table of a :class:`SQLAlchemyInbox`, in the service's own ``MetaData``: its
    migrations create it like any other."""
    import sqlalchemy as sa
    return sa.Table(
        name, metadata,
        sa.Column('key', sa.String(64), primary_key=True),
        # For a person who looks: the key says nothing.
        sa.Column('name', sa.String(MAX_NAME), nullable=False),
        sa.Column('event_id', sa.String(SHOWN_ID), nullable=False),
        sa.Column('handled', sa.DateTime(timezone=True), nullable=False, index=True),
        info={INBOX: True})


class SQLAlchemyInbox(Inbox):
    """An inbox in a table of :func:`inbox_table`, in the database the handlers write to.

    ``engine`` is a plain ``Engine``, or a function that gives it.
    """

    def __init__(self, table: sa.Table, engine: sa.Engine | Callable[[], sa.Engine]) -> None:
        self.table, self._engine = table, engine

    @property
    def engine(self) -> sa.Engine:
        return self._engine() if callable(self._engine) else self._engine

    def _once(self, key: str, name: str, event: Event, handle: Handler) -> bool:
        import sqlalchemy as sa
        mine = self.table.c.key == key
        try:
            with self.engine.begin() as connection:
                try:
                    connection.execute(self.table.insert().values(
                        key=key, name=name, event_id=event.id[:SHOWN_ID],
                        handled=datetime.datetime.now(datetime.timezone.utc)))
                except sa.exc.IntegrityError:
                    raise Seen from None
                handle(event, connection)
                if connection.execute(sa.select(self.table.c.key).where(mine)).first() is None:
                    raise undone(name)
        except Seen:
            return False
        return True

    def forget(self, older_than: datetime.timedelta) -> int:
        before = datetime.datetime.now(datetime.timezone.utc) - older_than
        with self.engine.begin() as connection:
            return connection.execute(
                self.table.delete().where(self.table.c.handled < before)).rowcount


__all__ = ['Inbox', 'SQLAlchemyInbox', 'inbox_table']
