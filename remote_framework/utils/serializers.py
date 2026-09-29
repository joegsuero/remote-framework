import datetime
import json
from decimal import Decimal

from django.core.serializers.json import DjangoJSONEncoder
from django.db import models


class RemoteModelJSONEncoder(DjangoJSONEncoder):
    """
    Encoder JSON especializado para RemoteModel
    """

    def default(self, obj):
        # Manejar modelos de Django
        if isinstance(obj, models.Model):
            return obj.pk

        # As a string, which is how DRF sends a Decimal back and what its
        # DecimalField reads exactly. A float kept about 17 significant
        # digits: Decimal('1234567890.1234567891') was stored by the server as
        # 1234567890.1234567000, without an error.
        if isinstance(obj, Decimal):
            return str(obj)

        # Manejar fechas y horas
        if isinstance(obj, (datetime.date, datetime.time)):
            return obj.isoformat()

        return super().default(obj)


def json_serializer(data):
    """
    Serializar datos para envío a API remota
    """
    def convert_value(value):
        if isinstance(value, models.Model):
            return value.pk
        elif isinstance(value, (list, tuple)):
            return [convert_value(v) for v in value]
        elif isinstance(value, dict):
            return {k: convert_value(v) for k, v in value.items()}
        else:
            return value

    # Convertir valores complejos
    serializable_data = convert_value(data)

    # Serializar a JSON
    return json.loads(json.dumps(serializable_data, cls=RemoteModelJSONEncoder))


def model_to_dict(instance, fields=None, exclude=None):
    """
    Convertir instancia de modelo a dict, similar a Django model_to_dict
    pero optimizado para RemoteModel
    """
    opts = instance._meta
    data = {}

    for field in opts.fields:
        if fields and field.name not in fields:
            continue
        if exclude and field.name in exclude:
            continue

        value = getattr(instance, field.name)
        if value is not None:
            data[field.name] = value

    return data
