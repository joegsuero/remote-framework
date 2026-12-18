"""The orders, served by the FastAPI service.

No ``from __future__ import annotations`` here: the contract reads the
annotations of the resource and of each action when the class is declared.
"""

from decimal import Decimal
from typing import Literal

from remote_framework import Field, Resource, action, service


@service(name='orders', version='v1')
class Orders:
    class Order(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True, orderable=True)
        product: int = Field(filterable=['exact', 'in'])
        quantity: int = Field(gt=0, le=100)
        # The server's to set: the total from the catalog's price when the
        # order is placed, and the status as it moves.
        total: Decimal = Field(read_only=True)
        status: Literal['placed', 'cancelled'] = Field(read_only=True, initial='placed',
                                                       filterable=True)

        @action()
        def cancel(self) -> 'Order': ...  # noqa: F821
