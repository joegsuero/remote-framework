"""What a request body carries, value by value.

The body is half of the wire format. A value that changes on the way is worse
than one that is refused, because the server stores it without complaint.
"""
from decimal import Decimal

import pytest
from rest_framework import serializers

from remote_framework.utils.serializers import json_serializer


class Price(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=20, decimal_places=10)


@pytest.mark.parametrize('value', [
    Decimal('19.99'),
    Decimal('1234567890.1234567891'),   # more digits than a float holds
    Decimal('-0.0000000001'),
])
def test_a_decimal_reaches_the_server_exactly(value):
    body = json_serializer({'amount': value})
    received = Price(data=body)

    assert received.is_valid(), received.errors
    assert received.validated_data['amount'] == value


def test_a_decimal_travels_as_a_string_not_a_float():
    # As a float, 1234567890.1234567891 became 1234567890.1234567.
    assert json_serializer({'amount': Decimal('1234567890.1234567891')}) == {
        'amount': '1234567890.1234567891'}
