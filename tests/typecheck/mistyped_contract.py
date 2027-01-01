"""Records and values built wrong, which mypy has to refuse.

Each line that must fail ends with a comment naming the error code;
``tests/test_typing.py`` checks mypy reports exactly those lines.
"""
# mypy: disable-error-code="empty-body"

from decimal import Decimal

from remote_framework import DomainError, DomainEvent, Field, Message, Resource, service


class NotForSale(DomainError, status=409):
    product: int


class Line(Message):
    product: int = Field(ref='catalog.Product')
    quantity: int = Field(ge=1, default=1)


@service(name='catalog', version='v1')
class Catalog:
    class Product(Resource, operations=['list']):
        id: int = Field(pk=True)
        price: Decimal = Field(ge=0)

    class PriceChanged(DomainEvent):
        product: int


Catalog.Product(id='one', price=Decimal('1'))   # error: arg-type
Catalog.Product(id=1)   # error: call-arg
Line(product=1, quantity='two')   # error: arg-type
Line(product=1, colour='red')   # error: call-arg
name: str = Catalog.Product(id=1, price=Decimal('1')).price   # error: assignment
Field(precision=2)   # error: call-arg
NotForSale('no', product='one')   # error: arg-type
NotForSale('no')   # error: call-arg
NotForSale('no', produt=1)   # error: call-arg
Catalog.PriceChanged(product='one')   # error: arg-type
Catalog.PriceChanged()   # error: call-arg
