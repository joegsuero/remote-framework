"""The Django field each contract field implies, for ``RemoteModel(contract=...)``.

One function, :func:`django_field`, from a :class:`~remote_framework.contract.FieldSpec`
to an unbound ``models.Field`` (ADR-031). The field is what Django needs for a
form and an admin page: its kind, whether it may be empty, its default, its
choices, whether a person may edit it. It is never a column: a remote model
has no table here.

What the field does not say, the model's ``clean()`` and ``save()`` still
judge, with the contract's own judge (``constraint_problem``): a bound, a
pattern, a field inside a message. A validator per field would have to be
written into every migration ``makemigrations`` makes for the model, and a
second judge is how a client and a server end up disagreeing at an edge.
"""

from __future__ import annotations

import datetime
import decimal
import uuid
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

try:
    from django.db import models
    from django.utils.deconstruct import deconstructible
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.model_fields is part of the Django adapter, and Django "
        "is not installed. Install the django extra: "
        "pip install 'remote-framework[django]'.") from error

from .handler import to_wire

if TYPE_CHECKING:
    from .contract import FieldSpec


class ContractDecimalField(models.DecimalField):
    """A ``DecimalField`` without the precision a contract does not give.

    Django demands ``max_digits`` and ``decimal_places`` because a column
    needs them. A remote model has no column, and inventing ``max_digits=20``
    would refuse values the contract allows. The contract's bounds are still
    judged, by the model.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault('max_digits', None)
        kwargs.setdefault('decimal_places', None)
        super().__init__(*args, **kwargs)

    def check(self, **kwargs: Any) -> list[Any]:
        # Field's checks, not DecimalField's: those are about the column.
        return models.Field.check(self, **kwargs)


@deconstructible
class ListDefault:
    """A fresh copy of a list default for each instance.

    A list itself would be one object shared by every instance (Django
    warns, ``fields.E010``); a lambda could not be written into a migration.
    """

    def __init__(self, items: Iterable[Any]) -> None:
        self.items = list(items)

    def __call__(self) -> list[Any]:
        return list(self.items)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, ListDefault) and other.items == self.items


_KINDS: dict[type, Any] = {
    bool: models.BooleanField,
    # Big: an int of the contract has no 32-bit limit, and an IntegerField's
    # form would refuse a key past two thousand million.
    int: models.BigIntegerField,
    float: models.FloatField,
    decimal.Decimal: ContractDecimalField,
    datetime.date: models.DateField,
    datetime.datetime: models.DateTimeField,
    uuid.UUID: models.UUIDField,
}


def django_field(spec: FieldSpec) -> Any:
    """The unbound Django field for one field of a contract."""
    options: dict[str, Any] = {
        'null': spec.nullable or spec.pk,
        # A form may leave it empty when a create does not need it. A key the
        # service sets is read-only, so never required.
        'blank': not spec.required,
        'editable': not spec.read_only,
    }
    if spec.deprecated:
        options['help_text'] = f'Deprecated: {spec.deprecated}'
    if spec.stored_as_json:
        # A list or a message, in its wire form: what a JSONField can hold
        # and what DjangoStore keeps on the other side (ADR-030).
        if spec.has_default:
            options['default'] = (None if spec.default is None else
                                  list if not spec.default else
                                  ListDefault(to_wire(spec, spec.default)))
        return models.JSONField(**options)
    if spec.has_default:
        options['default'] = spec.default
    if spec.choices:
        options['choices'] = [(choice, str(choice)) for choice in spec.choices]
    if spec.type is str:
        if spec.max_length is None:
            return models.TextField(**options)
        return models.CharField(max_length=spec.max_length, **options)
    return _KINDS[spec.type](**options)
