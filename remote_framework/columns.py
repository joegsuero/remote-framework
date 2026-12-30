"""What a column cannot hold of a value the contract lets through.

The contract says ``int`` and the column is four bytes; it says ``str`` and the
column takes ten characters. SQLite stores either one all the same, so a suite
run on it never sees the difference, and PostgreSQL refuses the statement: a
500 for a request that only had a number too large. The stores ask here first,
and answer a write with a 400 that names the field. A filter is answered
rather than refused: no record of a four-byte column holds five billion, and
that is what the memory store says of it.

Nothing here knows Django or SQLAlchemy: each store reads the bounds of its
columns and passes them.
"""

from __future__ import annotations

import datetime
import decimal
from collections.abc import Iterable
from typing import Any

UTC = datetime.timezone.utc

#: What PostgreSQL's integer types hold, by their size in bytes.
INTEGERS = {size: (-(1 << (8 * size - 1)), (1 << (8 * size - 1)) - 1) for size in (2, 4, 8)}


def has_nul(value: Any) -> bool:
    """Whether a text, or any text in a wire form, holds the character U+0000.

    PostgreSQL keeps it in no text and in no ``jsonb``: its drivers refuse the
    statement, in a filter as in a write.
    """
    if isinstance(value, str):
        return '\0' in value
    if isinstance(value, dict):
        return any(has_nul(part) for pair in value.items() for part in pair)
    if isinstance(value, (list, tuple)):
        return any(map(has_nul, value))
    return False


def not_held(value: Any, *, between: tuple[int, int] | None = None,
             longest: int | None = None, nul: bool = True) -> list[str]:
    """Why a column cannot hold ``value``, or nothing. Never the value itself.

    ``between`` is what an integer column holds, ``longest`` how many characters
    a text one does, and ``nul`` whether this database keeps U+0000.
    """
    if isinstance(value, datetime.datetime):
        # In UTC it can be a year before the first or after the last. PostgreSQL
        # keeps it, and then no query that reads the row works.
        try:
            value.astimezone(UTC)
        except OverflowError:
            return ['outside the years 1 to 9999 once in UTC']
    elif isinstance(value, int) and not isinstance(value, bool):
        if between is not None and not between[0] <= value <= between[1]:
            return [f'outside what its column holds, {between[0]} to {between[1]}']
    elif isinstance(value, str) and longest is not None and len(value) > longest:
        return [f'longer than the {longest} characters its column holds']
    if not nul and has_nul(value):
        return ['holds the character U+0000, which the database cannot store']
    return []


def too_many_digits(value: decimal.Decimal, precision: int, scale: int) -> list[str]:
    """Why ``NUMERIC(precision, scale)`` cannot hold ``value``, or nothing.

    Decimals past ``scale`` are rounded by the database, as they always were;
    what is asked is whether the number still fits after that: 9999.999 does
    not in ``NUMERIC(6, 2)``.
    """
    # The first number that rounds up to one digit more: 9999.995. Written digit
    # by digit, since arithmetic would round it to the context's 28.
    first = decimal.Decimal((0, (9,) * precision + (5,), -scale - 1))
    if value.is_finite() and value.copy_abs() >= first:
        return [f'more than the {max(precision - scale, 0)} digits before the decimal '
                f'point its column holds']
    return []


def in_utc(value: datetime.datetime) -> datetime.datetime:
    """``value`` in UTC, or the first or last moment there is when UTC's year is neither.

    For comparing: every record is after a moment before the year 1.
    """
    try:
        return value.astimezone(UTC)
    except OverflowError:
        edge = datetime.datetime.min if value.year == 1 else datetime.datetime.max
        return edge.replace(tzinfo=UTC)


def answered(lookup: str, value: Any, between: tuple[int, int] | None,
             nul: bool = True) -> bool | None:
    """What every non-null value of a column answers to a comparison, when it is one answer.

    ``None`` when it takes the database to know. ``between`` is what an integer
    column holds: past it, ``value`` is above or below every record.
    """
    if isinstance(value, str):
        return False if not nul and has_nul(value) else None
    if between is None or not isinstance(value, int) or isinstance(value, bool):
        return None
    if value > between[1]:
        return lookup in ('lt', 'lte')
    if value < between[0]:
        return lookup in ('gt', 'gte')
    return None


def held(values: Iterable[Any], between: tuple[int, int] | None, nul: bool = True) -> list[Any]:
    """Those of ``values`` a record of the column could be equal to."""
    return [value for value in values if answered('exact', value, between, nul) is None]


__all__ = ['INTEGERS', 'answered', 'has_nul', 'held', 'in_utc', 'not_held', 'too_many_digits']
