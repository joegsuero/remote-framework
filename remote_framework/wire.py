"""What a record looks like on the wire, and how to check one.

The binding gives each contract type one JSON form: a ``Decimal`` is a string of digits, a ``datetime`` is RFC
3339 with its offset, a nullable field may be ``null`` and no other may. The
generated server checks every record against it before sending it, so a
record that breaks the contract is caught by the side that produced it, and
not by a client far away that misreads it.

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


def value_problem(field: FieldSpec, value: Any) -> str | None:
    """Why a non-null wire value breaks ``field``, or ``None``."""
    if field.many:
        if not isinstance(value, list):
            return 'not a list'
        counted = count_problem(field, len(value))
        if counted:
            return counted
        for item in value:
            if item is None:
                return 'a list holding null'
            problem = _one(field, item)
            if problem:
                return f'an element is {problem}'
        return None
    return _one(field, value)


def _one(field: FieldSpec, value: Any) -> str | None:
    if field.message is not None:
        return _message_problem(field.message, value)
    problem = _CHECKS[field.type](field, value)
    if problem is None and field.choices and value not in field.choices:
        # Never the value itself: problems end up in logs.
        return 'not one of the choices the contract lists'
    if problem is None and field.constrained:
        # Judged on the value, not its wire form: a Decimal's bound is
        # compared with the number its string spells.
        return constraint_problem(
            field, decimal.Decimal(value) if field.type is decimal.Decimal else value)
    return problem


def _message_problem(message: MessageSpec, value: Any) -> str | None:
    """Why a value breaks a message, field by field, or ``None``.

    As a record: every field it declares is there, and keys it does not
    declare are allowed, so adding a field to a message stays compatible.
    """
    if not isinstance(value, dict):
        return f'not a JSON object, as a {message.name} is'
    problems: list[str] = []
    for field in message.fields:
        if field.name not in value:
            problems.append(f'{field.name} missing')
        elif value[field.name] is None:
            if not field.nullable:
                problems.append(f'{field.name} null, and it never is')
        else:
            problem = value_problem(field, value[field.name])
            if problem:
                problems.append(f'{field.name} {problem}')
    return f'a {message.name} with ' + '; '.join(problems) if problems else None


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
