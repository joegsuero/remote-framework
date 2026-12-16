"""The request encoder's old home, kept so existing imports keep working.

The encoding itself lives in :mod:`remote_framework.codec`, which does not
need Django. This module used to subclass ``DjangoJSONEncoder``, and because
the HTTP backend imported it, the whole client needed Django to import.
"""

from ..codec import JSONEncoder, to_json


class RemoteModelJSONEncoder(JSONEncoder):
    """Alias of :class:`remote_framework.codec.JSONEncoder`."""


def json_serializer(data):
    """Alias of :func:`remote_framework.codec.to_json`."""
    return to_json(data)


def model_to_dict(instance, fields=None, exclude=None):
    """The model's non-null field values, like Django's ``model_to_dict``.

    Reads ``instance._meta`` only, so it imports nothing from Django.
    """
    data = {}
    for field in instance._meta.fields:
        if fields and field.name not in fields:
            continue
        if exclude and field.name in exclude:
            continue
        value = getattr(instance, field.name)
        if value is not None:
            data[field.name] = value
    return data
