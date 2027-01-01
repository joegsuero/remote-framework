"""The outbox of :mod:`remote_framework.outbox`, in a Django model::

    # orders/models.py
    class OrderEvent(OutboxEvent):
        pass                               # then makemigrations and migrate

    # orders/events.py
    outbox = DjangoOutbox(OrderEvent, send=publish)

    # in a hook or an action
    outbox.add(lambda order: Orders.OrderPlaced(order=order['id']))

    # beside the service
    #   remote relay orders.events:outbox --settings orders.settings
"""

from __future__ import annotations

import datetime
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from django.conf import settings
from django.db import close_old_connections, connections, models, router, transaction
from django.utils import timezone

from ..outbox import MAX_TYPE, Event, Outbox, stored_context, stored_event


class OutboxEvent(models.Model):
    """What a model of events inherits. The library has no table of its own: the model
    is the service's, and so are its migrations."""

    # The order they were written in. The event's own id is random, so that those of
    # two services in one queue never share one.
    id = models.BigAutoField(primary_key=True)
    event_id = models.CharField(max_length=36, unique=True)
    type = models.CharField(max_length=MAX_TYPE)
    data = models.JSONField()
    context = models.JSONField()
    created = models.DateTimeField()
    due = models.DateTimeField()
    attempts = models.PositiveIntegerField(default=0)

    class Meta:
        abstract = True


class DjangoOutbox(Outbox):
    """An outbox in a model that inherits :class:`OutboxEvent`."""

    def __init__(self, model: type[OutboxEvent], send: Callable[[Event], Any]) -> None:
        super().__init__(send)
        self.model = model

    def write(self, event: Event, connection: Any = None) -> None:
        using = connection.alias if connection is not None else router.db_for_write(self.model)
        self.model._default_manager.using(using).create(
            event_id=event.id, type=event.type, data=event.data,
            context=stored_context(event),
            created=_kept(event.created), due=_kept(event.created))

    @contextmanager
    def _taken(self, limit: int) -> Iterator[Any]:
        using = router.db_for_write(self.model)
        # Nobody else does it in a process that serves no request. Inside a
        # transaction (a TestCase that calls relay()) it would lose it.
        if not connections[using].in_atomic_block:
            close_old_connections()
        rows = self.model._default_manager.using(using)
        skip = connections[using].features.has_select_for_update_skip_locked
        with transaction.atomic(using=using):
            found = list(rows.select_for_update(skip_locked=skip).filter(
                due__lte=timezone.now()).order_by('pk')[:limit])
            yield (
                [(row.pk, stored_event(row.event_id, row.type, _utc(row.created), row.data,
                                       row.context), row.attempts) for row in found],
                lambda pk: rows.filter(pk=pk).delete(),
                lambda pk, attempts, due: rows.filter(pk=pk).update(
                    attempts=attempts, due=_kept(due)))

    def waiting(self) -> int:
        return self.model._default_manager.using(router.db_for_write(self.model)).count()


def _kept(when: datetime.datetime) -> datetime.datetime:
    # With USE_TZ=False Django keeps local times, and refuses an offset.
    return when if settings.USE_TZ else timezone.make_naive(when)


def _utc(when: datetime.datetime) -> datetime.datetime:
    return (when if timezone.is_aware(when) else timezone.make_aware(when)).astimezone(
        datetime.timezone.utc)


__all__ = ['DjangoOutbox', 'OutboxEvent']
