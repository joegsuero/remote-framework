"""A record against the wire form of its contract.

The server refuses to send a record this finds fault with, so both mistakes
cost something: a problem missed is a client misreading data, and a false
problem is a 500 on a record that was fine. Each type is pinned both ways.
"""
import datetime
import uuid
from decimal import Decimal

import pytest

from remote_framework.contract import FieldSpec, MessageSpec, ResourceSpec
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


@pytest.mark.parametrize('field_type, value, options, expected', [
    (int, -1, {'ge': 0}, 'less than its minimum of 0 (ge)'),
    (float, 1.0, {'lt': 1}, 'not less than 1 (lt)'),
    (Decimal, '0.00', {'gt': Decimal('0')}, 'not greater than 0 (gt)'),
    (Decimal, '10.001', {'le': Decimal('10')}, 'more than its maximum of 10 (le)'),
    (str, 'ab', {'min_length': 3}, 'shorter than its min_length of 3'),
    (str, 'ab1', {'pattern': '^[a-z]+$'}, 'not a match for its pattern ^[a-z]+$'),
])
def test_a_value_outside_its_constraints_is_a_problem(field_type, value, options, expected):
    # A Decimal is judged on the number its string spells, not on the text.
    assert problems(field_type, value, **options) == [f'valor: {expected}']


def test_a_list_is_judged_element_by_element():
    assert problems(int, [1, 2], many=True, ge=1) == []
    assert problems(int, [1, 0], many=True, ge=1) == [
        'valor: an element is less than its minimum of 1 (ge)']


def test_a_problem_never_quotes_the_value():
    # These end up in the server's log, and a record can carry anything.
    secret = 'sk-live-do-not-print-me'
    found = (problems(int, secret) + problems(str, secret * 10, max_length=5)
             + problems(str, secret, pattern='^[0-9]+$'))

    assert found and not any(secret in problem for problem in found)


def test_something_that_is_not_a_record_is_a_problem():
    assert record_problems(resource(int), ['id', 1]) == [
        'the record is not a JSON object']


DIRECCION = MessageSpec(name='Direccion', fields=[
    FieldSpec(name='calle', type=str, min_length=1),
    FieldSpec(name='cp', type=str, nullable=True),
    FieldSpec(name='coords', type=float, many=True, default=[])])


@pytest.mark.parametrize('value, expected', [
    ({'calle': 'Mayor', 'cp': None, 'coords': [1.0]}, []),
    ({'calle': 'Mayor', 'cp': None, 'coords': [], 'piso': 3}, []),    # open, as a record
    ('Mayor', ['valor: not a JSON object, as a Direccion is']),
    ({'calle': '', 'coords': ['x']},
     ['valor: a Direccion with calle shorter than its min_length of 1; cp missing; '
      'coords an element is not a number']),
    ({'calle': None, 'cp': None, 'coords': []},
     ['valor: a Direccion with calle null, and it never is']),
])
def test_a_message_is_judged_field_by_field(value, expected):
    # ADR-030: as a record is, every declared field there, extra keys allowed.
    assert problems(DIRECCION, value) == expected


def test_a_list_of_messages_is_judged_element_by_element():
    assert problems(DIRECCION, [{'calle': 'A', 'cp': None, 'coords': []}, 3], many=True) == [
        'valor: an element is not a JSON object, as a Direccion is']
