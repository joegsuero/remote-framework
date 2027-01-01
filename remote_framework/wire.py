"""What a record looks like on the wire, and how to check one.

The binding gives each contract type one JSON form: a ``Decimal`` is a string of digits, a ``datetime`` is RFC
3339 with its offset, a nullable field may be ``null`` and no other may. The
generated server checks every record against it before sending it, so a
record that breaks the contract is caught by the side that produced it, and
not by a client far away that misreads it.

An event is checked twice, and not alike: whole when it is written, and only for what
its class promises when it is read (:func:`event_problems`).

Problems name the field and what is wrong with it, never the value: a record
can carry anything, and these messages end up in logs.
"""

from __future__ import annotations

import datetime
import decimal
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .contract import constraint_problem, count_problem

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .contract import FieldSpec, MessageSpec, ResourceSpec

#: Carries, as a JSON object, the values an update was decided on: field to the
#: value read. The service writes only if the record still holds them. A header
#: and not a part of the body, which is the record's fields alone and is a
#: message of its own over gRPC, where this is metadata.
UNCHANGED_HEADER = 'X-Remote-If-Unchanged'


def record_problems(resource: ResourceSpec, record: object) -> list[str]:
    """Why ``record`` breaks ``resource``'s contract; empty when it does not.

    Fields the contract does not declare are not checked: the answer is open
    to fields added later. A write-only field is the one
    declared field an answer leaves out.
    """
    if not isinstance(record, dict):
        return ['the record is not a JSON object']

    problems: list[str] = []
    for field in resource.fields:
        if field.write_only:
            # Taken on writes and never answered: one in an answer is
            # a secret on its way out, not a value to check.
            if field.name in record:
                problems.append(f'{field.name}: write-only, and no answer carries it')
            continue
        if field.name not in record:
            problems.append(f'{field.name}: missing, and every declared field '
                            f'is in every answer')
            continue
        value = record[field.name]
        if value is None:
            if not field.nullable:
                problems.append(f'{field.name}: null, and the contract says it '
                                f'never is')
            continue
        problem = value_problem(field, value)
        if problem:
            problems.append(f'{field.name}: {problem}')
    return problems


def event_problems(fields: Iterable[FieldSpec], data: object, *,
                   reading: bool = False) -> list[str]:
    """Why ``data`` is not what an event with ``fields`` says; empty when it is.

    Written, every field is there, within its limits. Read (``reading``), what counts is
    what the reader's own code relies on, the types and the nulls. The service that wrote
    it may have another version of the contract: a limit it loosened, or a choice it
    added, is no reason to lose the event; and one written before a field existed is
    read with its default.
    """
    if not isinstance(data, dict):
        return ['its data is not a JSON object']
    return _fields_problems(fields, data, reading)


def completed(fields: Iterable[FieldSpec], data: dict[str, Any],
              wire: Callable[[FieldSpec, Any], Any]) -> dict[str, Any]:
    """The declared fields of ``data``, with the default of each that is missing, at any
    depth. ``wire`` writes a default as it travels."""
    found: dict[str, Any] = {}
    for field in fields:
        value = data.get(field.name, wire(field, field.default) if field.has_default else None)
        if field.message is not None and value is not None:
            inner = field.message.fields
            value = ([completed(inner, item, wire) for item in value] if field.many
                     else completed(inner, value, wire))
        found[field.name] = value
    return found


def value_problem(field: FieldSpec, value: Any, reading: bool = False) -> str | None:
    """Why a non-null wire value breaks ``field``, or ``None``; its type alone when
    ``reading``."""
    if field.many:
        if not isinstance(value, list):
            return 'not a list'
        counted = None if reading else count_problem(field, len(value))
        if counted:
            return counted
        for item in value:
            if item is None:
                return 'a list holding null'
            problem = _one(field, item, reading)
            if problem:
                return f'an element is {problem}'
        return None
    return _one(field, value, reading)


def _one(field: FieldSpec, value: Any, reading: bool) -> str | None:
    if field.message is not None:
        return _message_problem(field.message, value, reading)
    problem = _CHECKS[field.type](field, value)
    if reading:
        return problem
    if problem is None and field.choices and value not in field.choices:
        # Never the value itself: problems end up in logs.
        return 'not one of the choices the contract lists'
    if problem is None and field.constrained:
        # Judged on the value, not its wire form: a Decimal's bound is
        # compared with the number its string spells.
        return constraint_problem(
            field, decimal.Decimal(value) if field.type is decimal.Decimal else value)
    return problem


def _message_problem(message: MessageSpec, value: Any, reading: bool) -> str | None:
    """Why a value breaks a message, field by field, or ``None``.

    As a record: every field it declares is there, and keys it does not
    declare are allowed, so adding a field to a message stays compatible.
    """
    if not isinstance(value, dict):
        return f'not a JSON object, as a {message.name} is'
    problems = _fields_problems(message.fields, value, reading)
    return f'a {message.name} with ' + '; '.join(problems) if problems else None


def _fields_problems(fields: Iterable[FieldSpec], data: dict[str, Any],
                     reading: bool) -> list[str]:
    problems: list[str] = []
    for field in fields:
        if field.name not in data:
            if not (reading and (field.has_default or field.nullable)):
                problems.append(f'{field.name} missing')
        elif data[field.name] is None:
            if not field.nullable:
                problems.append(f'{field.name} null, and it never is')
        else:
            problem = value_problem(field, data[field.name], reading)
            if problem:
                problems.append(f'{field.name} {problem}')
    return problems


def _boolean(field: FieldSpec, value: Any) -> str | None:
    if not isinstance(value, bool):
        return 'not a boolean'
    return None


def _integer(field: FieldSpec, value: Any) -> str | None:
    # bool is an int in Python and not in JSON.
    if isinstance(value, bool) or not isinstance(value, int):
        return 'not an integer'
    return None


def _number(field: FieldSpec, value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 'not a number'
    return None


def _decimal(field: FieldSpec, value: Any) -> str | None:
    if not isinstance(value, str):
        return ('not a string: a decimal travels as a string of digits, which '
                'a JSON number would round')
    try:
        parsed = decimal.Decimal(value)
    except decimal.InvalidOperation:
        return 'not a decimal number'
    if not parsed.is_finite():
        return 'not a finite decimal number'
    return None


def _text(field: FieldSpec, value: Any) -> str | None:
    if not isinstance(value, str):
        return 'not a string'
    return None


def _date(field: FieldSpec, value: Any) -> str | None:
    try:
        datetime.date.fromisoformat(value)
    except (TypeError, ValueError):
        return 'not a date in YYYY-MM-DD form'
    return None


def _datetime(field: FieldSpec, value: Any) -> str | None:
    if not isinstance(value, str):
        return 'not an RFC 3339 date-time'
    # `fromisoformat` reads a trailing Z only from Python 3.11.
    text = value[:-1] + '+00:00' if value.endswith(('Z', 'z')) else value
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return 'not an RFC 3339 date-time'
    if parsed.tzinfo is None:
        return ('a date-time with no offset: RFC 3339 requires one, and a '
                'reader would have to guess the time zone')
    return None


def _uuid(field: FieldSpec, value: Any) -> str | None:
    try:
        uuid.UUID(value)
    except (AttributeError, TypeError, ValueError):
        return 'not a UUID'
    return None


_CHECKS: dict[type, Callable[[FieldSpec, Any], str | None]] = {
    bool: _boolean,
    int: _integer,
    float: _number,
    decimal.Decimal: _decimal,
    str: _text,
    datetime.date: _date,
    datetime.datetime: _datetime,
    uuid.UUID: _uuid,
}
