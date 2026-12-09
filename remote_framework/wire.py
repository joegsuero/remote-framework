"""What a record looks like on the wire, and how to check one.

The binding (``.context/decisions/ADR-005-openapi.md``) gives each contract
type one JSON form: a ``Decimal`` is a string of digits, a ``datetime`` is RFC
3339 with its offset, a nullable field may be ``null`` and no other may. The
generated server checks every record against it before sending it, so a
record that breaks the contract is caught by the side that produced it, and
not by a client far away that misreads it.

Problems name the field and what is wrong with it, never the value: a record
can carry anything, and these messages end up in logs.
"""

import datetime
import decimal
import uuid

from .contract import constraint_problem


def record_problems(resource, record):
    """Why ``record`` breaks ``resource``'s contract; empty when it does not.

    Fields the contract does not declare are not checked: the answer is open
    to fields added later (ADR-005, rule 5).
    """
    if not isinstance(record, dict):
        return ['the record is not a JSON object']

    problems = []
    for field in resource.fields:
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


def value_problem(field, value):
    """Why a non-null wire value breaks ``field``, or ``None``."""
    if field.many:
        if not isinstance(value, list):
            return 'not a list'
        for item in value:
            if item is None:
                return 'a list holding null'
            problem = _one(field, item)
            if problem:
                return f'an element is {problem}'
        return None
    return _one(field, value)


def _one(field, value):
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


def _message_problem(message, value):
    """Why a value breaks a message, field by field, or ``None`` (ADR-030).

    As a record: every field it declares is there, and keys it does not
    declare are allowed, so adding a field to a message stays compatible.
    """
    if not isinstance(value, dict):
        return f'not a JSON object, as a {message.name} is'
    problems = []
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


def _boolean(field, value):
    if not isinstance(value, bool):
        return 'not a boolean'


def _integer(field, value):
    # bool is an int in Python and not in JSON.
    if isinstance(value, bool) or not isinstance(value, int):
        return 'not an integer'


def _number(field, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 'not a number'


def _decimal(field, value):
    if not isinstance(value, str):
        return ('not a string: a decimal travels as a string of digits, which '
                'a JSON number would round')
    try:
        parsed = decimal.Decimal(value)
    except decimal.InvalidOperation:
        return 'not a decimal number'
    if not parsed.is_finite():
        return 'not a finite decimal number'


def _text(field, value):
    if not isinstance(value, str):
        return 'not a string'


def _date(field, value):
    try:
        datetime.date.fromisoformat(value)
    except (TypeError, ValueError):
        return 'not a date in YYYY-MM-DD form'


def _datetime(field, value):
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


def _uuid(field, value):
    try:
        uuid.UUID(value)
    except (AttributeError, TypeError, ValueError):
        return 'not a UUID'


_CHECKS = {
    bool: _boolean,
    int: _integer,
    float: _number,
    decimal.Decimal: _decimal,
    str: _text,
    datetime.date: _date,
    datetime.datetime: _datetime,
    uuid.UUID: _uuid,
}
