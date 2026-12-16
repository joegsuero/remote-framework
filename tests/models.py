"""
Shared models and sample data for remote_framework tests.
"""
from django.db import models

from remote_framework.django import RemoteModel


class FakeProduct(RemoteModel):
    """Concrete RemoteModel for testing."""
    name = models.CharField(max_length=100)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    stock = models.IntegerField(default=0)
    category = models.CharField(max_length=50, default='')

    remote_endpoint = 'products/'
    pk_field = 'id'

    class Meta:
        app_label = 'tests'
        managed = False

    def __str__(self):
        return self.name

class RemoteUser(RemoteModel):
    """The client side of ``auth.User`` served through ``RemoteFrameworkMixin``.

    For tests with a real table at the far end, where what the remote ORM
    answers can be checked against what the local ORM answers.
    """
    username = models.CharField(max_length=150)
    is_staff = models.BooleanField(default=False)
    last_login = models.DateTimeField(null=True)
    date_joined = models.DateTimeField(null=True)

    remote_endpoint = 'users/'

    class Meta:
        app_label = 'tests'
        managed = False


class CatalogItem(RemoteModel):
    """A model of the ``catalogo`` service, configured in ``REMOTE_SERVICES``."""
    name = models.CharField(max_length=100)

    remote_service = 'catalogo'
    remote_endpoint = 'items/'

    class Meta:
        app_label = 'tests'
        managed = False


class Invoice(RemoteModel):
    """A model of the ``facturacion`` service, configured in ``REMOTE_SERVICES``."""
    total = models.DecimalField(max_digits=10, decimal_places=2)

    remote_service = 'facturacion'
    remote_endpoint = 'invoices/'

    class Meta:
        app_label = 'tests'
        managed = False


SAMPLE_PRODUCTS = [
    {'id': 1, 'name': 'Widget', 'price': 9.99, 'stock': 100, 'category': 'tools'},
    {'id': 2, 'name': 'Gadget', 'price': 24.99, 'stock': 50, 'category': 'electronics'},
    {'id': 3, 'name': 'Doohickey', 'price': 4.50, 'stock': 0, 'category': 'tools'},
    {'id': 4, 'name': 'Thingamajig', 'price': 99.99, 'stock': 10, 'category': 'electronics'},
    {'id': 5, 'name': 'Whatchamacallit', 'price': 14.99, 'stock': 75, 'category': 'misc'},
]
