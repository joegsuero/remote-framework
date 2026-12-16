"""How a request body's values become JSON, without Django.

Every client request goes through here, so this module decides the wire form
of each value the client sends -- and it has to make that decision the same
way whether the process runs Django, FastAPI or nothing at all. It used to
inherit from ``DjangoJSONEncoder``, and that one line made the whole HTTP
client unimportable outside Django.

The forms are the ones the REST binding fixes (ADR-005 §4), which is also what
a DRF server reads back exactly:

==================  =========================================================
``Decimal``         a string. As a float it keeps about 17 significant digits
                    and the server stores the rounded value without an error
``date``/``datetime``/``time``  ISO 8601, offset included when there is one
``UUID``            its canonical string
``timedelta``       ISO 8601 duration, the form DRF's ``DurationField`` reads
``Enum``            its value, encoded in turn
==================  =========================================================

Two Django types are understood without importing Django: a model instance
travels as its primary key, and a lazy translation string as its text. They
are recognised only when Django is already loaded in the process, which is the
only case in which such an object can exist.
"""

from __future__ import annotations

import datetime
import decimal
import enum
import json
import sys
import uuid
from typing import Any


def duration_iso_string(duration: datetime.timedelta) -> str:
    """``timedelta`` as an ISO 8601 duration, in the shape Django writes it.

    Kept byte-compatible with ``django.utils.duration.duration_iso_string``,
    which is what the encoder sent before it stopped depending on Django.
    """
    sign = ''
    if duration < datetime.timedelta(0):
        sign = '-'
        duration = -duration
    minutes, seconds = divmod(duration.seconds, 60)
    hours, minutes = divmod(minutes, 60)
    fraction = f'.{duration.microseconds:06d}' if duration.microseconds else ''
    return (f'{sign}P{duration.days}DT{hours:02d}H{minutes:02d}M'
            f'{seconds:02d}{fraction}S')


def _django_value(value: object) -> Any:
    """The wire form of a Django object, or ``_NOT_DJANGO``.

    Looked up in ``sys.modules`` instead of imported: if Django is not loaded,
    no Django object can be in the body, and importing it here is exactly what
    this module exists to avoid.
    """
    models = sys.modules.get('django.db.models')
    if models is not None and isinstance(value, models.Model):
        return value.pk
    functional = sys.modules.get('django.utils.functional')
    if functional is not None and isinstance(value, functional.Promise):
        return str(value)
    return _NOT_DJANGO


_NOT_DJANGO = object()


def default(value: Any) -> Any:
    """``json.dumps(default=...)``: the wire form of one non-JSON value."""
    if isinstance(value, decimal.Decimal):
        return str(value)
    # datetime before date: it is a subclass, and both use isoformat anyway.
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return duration_iso_string(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, enum.Enum):
        return value.value
    if getattr(value, '__remote_message__', False):
        # A contract Message (ADR-030): its fields, encoded in turn.
        return value.as_dict()
    django_value = _django_value(value)
    if django_value is not _NOT_DJANGO:
        return django_value
    raise TypeError(
        f"{type(value).__name__} has no JSON form, so it cannot travel in a "
        f"request body. Convert it to one of the types the contract carries "
        f"(str, int, float, bool, Decimal, date, datetime, UUID) before "
        f"sending it.")


class JSONEncoder(json.JSONEncoder):
    """A ``json.JSONEncoder`` that uses :func:`default`."""

    def default(self, o: Any) -> Any:
        return default(o)


def dumps(data: Any, **kwargs: Any) -> str:
    """``data`` as JSON text, with the wire forms above."""
    return json.dumps(data, default=default, **kwargs)


def to_json(data: Any) -> Any:
    """``data`` with every value replaced by its wire form.

    What ``requests`` wants for ``json=``: plain dicts, lists, strings and
    numbers, which it serialises without needing to know any of this.
    """
    return json.loads(dumps(data))
