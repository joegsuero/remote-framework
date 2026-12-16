"""The request encoder's old home, kept so existing imports keep working.

The encoding itself lives in :mod:`remote_framework.codec`, which does not
need Django. This module used to subclass ``DjangoJSONEncoder``, and because
the HTTP backend imported it, the whole client needed Django to import.
"""

from __future__ import annotations

from collections.abc import Container
from typing import Any

from ..codec import JSONEncoder, to_json


class RemoteModelJSONEncoder(JSONEncoder):
    """Alias of :class:`remote_framework.codec.JSONEncoder`."""


def json_serializer(data: Any) -> Any:
    """Alias of :func:`remote_framework.codec.to_json`."""
    return to_json(data)


def model_to_dict(instance: Any, fields: Container[str] | None = None,
                  exclude: Container[str] | None = None) -> dict[str, Any]:
    """The model's non-null field values, like Django's ``model_to_dict``.

    Reads ``instance._meta`` only, so it imports nothing from Django.
    """
    data: dict[str, Any] = {}
    for field in instance._meta.fields:
        if fields and field.name not in fields:
            continue
        if exclude and field.name in exclude:
            continue
        value = getattr(instance, field.name)
        if value is not None:
            data[field.name] = value
    return data
