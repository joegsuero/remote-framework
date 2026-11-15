"""The request encoder, without Django.

What matters: every value keeps the form it had when the encoder was a
``DjangoJSONEncoder`` subclass -- a server that read it before reads it now --
and the module works in a process that never imported Django.
"""
import datetime
import enum
import json
import subprocess
import sys
import uuid
from decimal import Decimal

import pytest
from django.contrib.auth.models import User
from django.core.serializers.json import DjangoJSONEncoder
from django.utils.translation import gettext_lazy

from remote_framework import codec
from remote_framework.utils.serializers import json_serializer


class Colour(enum.Enum):
    RED = 'red'
    NUMBERED = 3


UTC = datetime.timezone.utc

#: Values whose form must not change. Each is compared with what the old
#: encoder -- isoformat for dates, str for Decimal, Django for the rest --
#: produced, so the comparison is against the behaviour, not a transcription.
SAME_AS_BEFORE = [
    Decimal('1234567890.1234567891'),
    datetime.date(2024, 2, 29),
    datetime.datetime(2024, 1, 1, 10, 0, 0, 123456, tzinfo=UTC),
    datetime.datetime(2024, 1, 1, 10, 0),
    datetime.time(9, 30, 15),
    uuid.UUID('12345678-1234-5678-1234-567812345678'),
    datetime.timedelta(days=1, hours=2, minutes=3, seconds=4),
    datetime.timedelta(seconds=-90, microseconds=5),
    datetime.timedelta(0),
]


def old_encoder(value):
    """What `RemoteModelJSONEncoder` produced before it stopped using Django."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return DjangoJSONEncoder().default(value)


class TestTheWireFormDidNotChange:
    @pytest.mark.parametrize('value', SAME_AS_BEFORE, ids=repr)
    def test_each_value_encodes_as_it_did(self, value):
        assert codec.default(value) == old_encoder(value)

    def test_a_lazy_translation_travels_as_its_text(self):
        assert codec.to_json({'label': gettext_lazy('Name')}) == {'label': 'Name'}

    @pytest.mark.django_db
    def test_a_model_instance_travels_as_its_primary_key(self):
        user = User.objects.create(username='ana')

        assert codec.to_json({'owner': user, 'many': [user]}) == {
            'owner': user.pk, 'many': [user.pk]}

    def test_the_old_import_still_works(self):
        assert json_serializer({'amount': Decimal('1.10')}) == {'amount': '1.10'}


class TestWhatIsNew:
    def test_an_enum_travels_as_its_value(self):
        assert codec.to_json({'a': Colour.RED, 'b': Colour.NUMBERED}) == {
            'a': 'red', 'b': 3}

    def test_a_value_with_no_json_form_says_what_to_do(self):
        with pytest.raises(TypeError, match='cannot travel in a request body'):
            codec.dumps({'x': object()})

    def test_nested_values_are_encoded(self):
        body = {'items': [{'price': Decimal('2.50'),
                           'when': datetime.date(2024, 1, 2)}]}

        assert codec.to_json(body) == {
            'items': [{'price': '2.50', 'when': '2024-01-02'}]}

    def test_the_encoder_class_agrees_with_the_function(self):
        value = {'id': uuid.UUID(int=1), 'price': Decimal('9.99')}

        assert json.dumps(value, cls=codec.JSONEncoder) == codec.dumps(value)


def test_it_works_in_a_process_without_django():
    # The reason the module exists. Django is installed here, so the only
    # proof is to make it unimportable.
    code = (
        "import sys, decimal\n"
        "sys.modules['django'] = None\n"
        "from remote_framework import codec\n"
        "assert codec.to_json({'p': decimal.Decimal('1.5')}) == {'p': '1.5'}\n"
        "from remote_framework.backends.http import HttpBackend\n"
        "print('ok')\n"
    )
    result = subprocess.run([sys.executable, '-c', code], capture_output=True,
                            text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok'
