"""A record against the wire form of its contract.

The server refuses to send a record this finds fault with, so both mistakes
cost something: a problem missed is a client misreading data, and a false
problem is a 500 on a record that was fine. Each type is pinned both ways.
"""
import datetime
import uuid
from decimal import Decimal

import pytest

from remote_framework.contract import FieldSpec, ResourceSpec
from remote_framework.wire import record_problems


def resource(field_type, **options):
    return ResourceSpec(name='Producto', fields=[
        FieldSpec(name='id', type=int, pk=True),
        FieldSpec(name='valor', type=field_type, **options)])


def problems(field_type, value, **options):
    return record_problems(resource(field_type, **options),
                           {'id': 1, 'valor': value})


@pytest.mark.parametrize('field_type, value', [
    (bool, True),
    (int, 3),
    (float, 1.5),
    (float, 2),                              # a JSON number, even without a point
    (Decimal, '12.50'),
    (str, 'texto'),
    (datetime.date, '2024-01-31'),
    (datetime.datetime, '2024-01-31T10:00:00Z'),
    (datetime.datetime, '2024-01-31T10:00:00.123456-06:00'),
    (uuid.UUID, str(uuid.UUID(int=7))),
])
def test_the_form_the_binding_gives_each_type_passes(field_type, value):
    assert problems(field_type, value) == []


@pytest.mark.parametrize('field_type, value, why', [
    (bool, 1, 'not a boolean'),
    (int, True, 'not an integer'),           # True is an int in Python only
    (int, 1.0, 'not an integer'),
    (float, '1.5', 'not a number'),
    (Decimal, 12.5, 'a JSON number would round'),
    (Decimal, 'doce', 'not a decimal number'),
    (Decimal, 'NaN', 'not a finite decimal number'),
    (str, 5, 'not a string'),
    (datetime.date, '31/01/2024', 'not a date in YYYY-MM-DD form'),
    (datetime.datetime, '2024-01-31T10:00:00', 'no offset'),
    (datetime.datetime, 'mañana', 'not an RFC 3339 date-time'),
    (uuid.UUID, 'abc', 'not a UUID'),
])
def test_any_other_form_is_a_problem(field_type, value, why):
    (problem,) = problems(field_type, value)

    assert problem.startswith('valor: ') and why in problem


def test_null_only_where_the_contract_allows_it():
    assert problems(int, None, nullable=True) == []
    assert problems(int, None) == [
        'valor: null, and the contract says it never is']


def test_a_missing_field_is_a_problem_and_an_extra_one_is_not():
    spec = resource(int)

    assert record_problems(spec, {'id': 1}) == [
        'valor: missing, and every declared field is in every answer']
    assert record_problems(spec, {'id': 1, 'valor': 2, 'nuevo': 'x'}) == []


def test_max_length_is_enforced():
    assert problems(str, 'x' * 5, max_length=5) == []
    assert problems(str, 'x' * 6, max_length=5) == [
        'valor: longer than its max_length of 5']


def test_a_problem_never_quotes_the_value():
    # These end up in the server's log, and a record can carry anything.
    secret = 'sk-live-do-not-print-me'
    found = problems(int, secret) + problems(str, secret * 10, max_length=5)

    assert found and not any(secret in problem for problem in found)


def test_something_that_is_not_a_record_is_a_problem():
    assert record_problems(resource(int), ['id', 1]) == [
        'the record is not a JSON object']
