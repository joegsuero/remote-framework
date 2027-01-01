"""The inbox of :mod:`remote_framework.inbox`, in a Django model::

    # billing/models.py
    class HandledEvent(InboxEvent):
        pass                               # then makemigrations and migrate

    # billing/events.py
    inbox = DjangoInbox(HandledEvent)

    def bill(event, connection):
        Invoice.objects.create(order=event.read(Orders).order)

    # in the worker, for each message of your queue
    inbox.once('bill-order', Event.from_json(raw), bill)
"""

from __future__ import annotations

import datetime

from django.db import (
    IntegrityError,
    close_old_connections,
    connections,
    models,
    router,
    transaction,
)
from django.utils import timezone

from ..inbox import MAX_NAME, SHOWN_ID, Handler, Inbox, Seen, undone
from ..outbox import Event


class InboxEvent(models.Model):
    """What a model of handled events inherits. The library has no table of its own: the
    model is the service's, and so are its migrations."""

    key = models.CharField(max_length=64, primary_key=True)
    # For a person who looks: the key says nothing.
    name = models.CharField(max_length=MAX_NAME)
    event_id = models.CharField(max_length=SHOWN_ID)
    handled = models.DateTimeField(db_index=True)

    class Meta:
        abstract = True


class DjangoInbox(Inbox):
    """An inbox in a model that inherits :class:`InboxEvent`.

    The transaction is the one of the database the router writes that model to, and the
    handler's own models have to be there. ``connection`` is Django's, and the ORM needs
    nothing of it.
    """

    def __init__(self, model: type[InboxEvent]) -> None:
        self.model = model

    def _once(self, key: str, name: str, event: Event, handle: Handler) -> bool:
        using = router.db_for_write(self.model)
        # Nobody else does it in a process that serves no request. Inside a
        # transaction (a TestCase) it would lose it.
        if not connections[using].in_atomic_block:
            close_old_connections()
        rows = self.model._default_manager.using(using)
        try:
            with transaction.atomic(using=using):
                try:
                    rows.create(key=key, name=name, event_id=event.id[:SHOWN_ID],
                                handled=timezone.now())
                except IntegrityError:
                    # Out of the block, which undoes it: to its savepoint, when somebody
                    # else opened the transaction.
                    raise Seen from None
                handle(event, connections[using])
                if not rows.filter(pk=key).exists():
                    raise undone(name)
        except Seen:
            return False
        return True

    def forget(self, older_than: datetime.timedelta) -> int:
        rows = self.model._default_manager.using(router.db_for_write(self.model))
        return rows.filter(handled__lt=timezone.now() - older_than).delete()[0]


__all__ = ['DjangoInbox', 'InboxEvent']
