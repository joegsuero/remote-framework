"""The contract, the rows and the actions every certified implementation serves.

One small service that still touches every kind of field the contract has: a
decimal, a nullable integer, a boolean, a date-time, an enumeration, a list of
scalars and a message (ADR-016, ADR-030), two actions on a record (ADR-018)
and one on the collection (ADR-043), bounds (ADR-027) and a page smaller than the data, so that a read crosses pages.

It is fixed on purpose. A suite whose contract the implementation under test
chooses certifies only what that implementation chose to show.
"""
# A contract declaration, which mypy reads as plain classes: `sku: str =
# Field(...)` is a str assigned a Field, an action's `...` body returns
# nothing, and `-> Producto` names the resource being declared. All three are
# what the contract machinery reads, not what runs (ADR-036).
# mypy: disable-error-code="assignment, name-defined, empty-body"
#
# No `from __future__ import annotations`, as in config.py and fastapi.py:
# the contract reads these annotations at import time, so they are written in
# a form Python 3.9 evaluates (t.Optional, not `X | None`).

import datetime
import typing as t
from decimal import Decimal
from typing import Any

from ..contract import Field, Message, Resource, ResourceSpec, action, contract_of, service
from ..handler import InvalidInput

UTC = datetime.timezone.utc


class Direccion(Message):
    """A structure without identity (ADR-030), kept whole by the store."""
    calle: str = Field(min_length=1)
    cp: t.Optional[str] = Field(default=None, pattern=r'^[0-9]{5}$')


class Cuenta(Message):
    """What the action on the collection answers (ADR-043)."""
    lineas: int


@service(name='catalogo', version='v1')
class Catalogo:
    """The service every implementation under test serves."""

    class Producto(Resource, operations=['list', 'get', 'create', 'update', 'delete'],
                   page_size=2, max_page_size=3):
        id: int = Field(pk=True, filterable=['in'], orderable=True)
        sku: str = Field(max_length=20, filterable=['exact', 'in', 'startswith'],
                         orderable=True)
        nombre: str = Field(max_length=100, filterable=['icontains'], searchable=True)
        precio: Decimal = Field(filterable=['lt', 'gte'], orderable=True)
        stock: t.Optional[int] = Field(ge=0, filterable=['gt', 'isnull'])
        activo: bool = Field(default=True, filterable=True)
        alta: datetime.datetime = Field(filterable=['gte'])
        estado: t.Literal['abierto', 'cerrado'] = Field(default='abierto', filterable=True)
        etiquetas: list[str] = Field(default=[])
        envio: t.Optional[Direccion] = Field(default=None)

        @action(idempotent=True)
        def cerrar(self, motivo: str) -> 'Producto': ...  # noqa: F821 -- read by name

        @action()
        def destino(self) -> Direccion: ...

        @action(on='collection')
        def contar(self, skus: t.Annotated[list[str], Field(min_items=1)]) -> Cuenta: ...


#: The resource's contract, which is what a :class:`~remote_framework.handler.Store`
#: is built for.
PRODUCTO: ResourceSpec = contract_of(Catalogo.Producto)


def cerrar(record: dict[str, Any], motivo: str) -> dict[str, Any]:
    """Closes a product: returns the changes, and refuses one already closed."""
    if record['estado'] == 'cerrado':
        raise InvalidInput({'estado': ['ya está cerrado']})
    return {'estado': 'cerrado'}


def destino(record: dict[str, Any]) -> Any:
    """An answer that is a message (ADR-030), not the record."""
    return record['envio'] or Direccion(calle='Recogida en tienda')


def contar(skus: list[str]) -> Cuenta:
    """An action on the collection: no record, only its parameters (ADR-043)."""
    return Cuenta(lineas=len(skus))


#: What a server takes as ``actions=``: one implementation for every server
#: and store, so that a difference in the answer is the server's.
ACTIONS: dict[str, dict[str, Any]] = {'Producto': {'cerrar': cerrar, 'destino': destino,
                                                           'contar': contar}}


def at(day: int) -> datetime.datetime:
    return datetime.datetime(2024, 1, 1, 10, tzinfo=UTC) + datetime.timedelta(days=day)


def rows() -> list[dict[str, Any]]:
    """The five products every store starts with, as a store keeps them.

    A fresh list each call: a store may keep the dicts it is given.
    """
    return [
        {'id': 1, 'sku': 'A-1', 'nombre': 'Tornillo', 'precio': Decimal('9.99'),
         'stock': 10, 'activo': True, 'alta': at(0), 'estado': 'cerrado',
         'etiquetas': ['acero', 'm8'], 'envio': {'calle': 'Mayor 1', 'cp': '28001'}},
        {'id': 2, 'sku': 'A-2', 'nombre': 'Tuerca', 'precio': Decimal('0.50'),
         'stock': None, 'activo': False, 'alta': at(1), 'estado': 'abierto',
         'etiquetas': [], 'envio': None},
        {'id': 3, 'sku': 'B-1', 'nombre': 'Arandela grande', 'precio': Decimal('0.10'),
         'stock': 0, 'activo': True, 'alta': at(2), 'estado': 'cerrado',
         'etiquetas': ['zinc'], 'envio': None},
        {'id': 4, 'sku': 'B-2', 'nombre': 'Tuerca ciega', 'precio': Decimal('0.75'),
         'stock': 3, 'activo': True, 'alta': at(3), 'estado': 'abierto',
         'etiquetas': [], 'envio': None},
        {'id': 5, 'sku': 'C-1', 'nombre': 'Clavo', 'precio': Decimal('0.05'),
         'stock': 100, 'activo': False, 'alta': at(4), 'estado': 'abierto',
         'etiquetas': ['acero'], 'envio': None},
    ]
