"""The catalog, served by the Django service.

No ``from __future__ import annotations`` here: the contract reads the
annotations of the resource and of each action when the class is declared.
"""

from decimal import Decimal
from typing import Annotated, Literal

from remote_framework import Field, Resource, action, service


@service(name='catalog', version='v1')
class Catalog:
    class Product(Resource, operations=['list', 'get', 'create', 'update']):
        id: int = Field(pk=True, filterable=['in'], orderable=True)
        sku: str = Field(max_length=32, filterable=['exact'], orderable=True)
        name: str = Field(max_length=100, filterable=['icontains'], searchable=True)
        price: Decimal = Field(gt=Decimal('0'), filterable=['lt', 'gte'], orderable=True)
        stock: int = Field(ge=0, default=0)
        status: Literal['active', 'retired'] = Field(read_only=True, initial='active',
                                                     filterable=True)

        # Only the orders service may move stock: a key held by anyone else
        # is refused with a 403 before the implementation runs.
        @action(callers=['orders'])
        def reserve(self, quantity: Annotated[int, Field(gt=0)]) -> 'Product': ...  # noqa: F821

        @action(callers=['orders'])
        def release(self, quantity: Annotated[int, Field(gt=0)]) -> 'Product': ...  # noqa: F821

        # Retiring asks the orders service whether anything is still placed:
        # the call that goes from Django to FastAPI.
        @action()
        def retire(self) -> 'Product': ...  # noqa: F821
