"""The catalog's own table, and the orders service seen as a Django model."""

from django.db import models
from shop_contracts import Orders

from remote_framework.django import RemoteModel


class Product(models.Model):
    """The table the catalog contract is served from.

    ``serve()`` checks it against the contract when the URLs load: a column
    shorter than the contract's ``max_length``, or nullable where the contract
    says never null, stops the service from starting.
    """

    sku = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=100)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    stock = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=16, default='active',
                              choices=[('active', 'active'), ('retired', 'retired')])

    def __str__(self) -> str:
        return f'{self.sku} {self.name}'


class Order(RemoteModel, contract=Orders.Order):
    """An order, kept by the FastAPI service: fields, key and endpoint come from
    its contract. ``Order.objects.filter(...)`` is checked against the contract
    before anything is sent, and goes out signed as ``catalog``."""

    class Meta:
        ordering = ['id']
