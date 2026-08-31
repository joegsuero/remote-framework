"""
Shared models and sample data for remote_framework tests.
"""
from django.db import models

from remote_framework.models import RemoteModel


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

SAMPLE_PRODUCTS = [
    {'id': 1, 'name': 'Widget', 'price': 9.99, 'stock': 100, 'category': 'tools'},
    {'id': 2, 'name': 'Gadget', 'price': 24.99, 'stock': 50, 'category': 'electronics'},
    {'id': 3, 'name': 'Doohickey', 'price': 4.50, 'stock': 0, 'category': 'tools'},
    {'id': 4, 'name': 'Thingamajig', 'price': 99.99, 'stock': 10, 'category': 'electronics'},
    {'id': 5, 'name': 'Whatchamacallit', 'price': 14.99, 'stock': 75, 'category': 'misc'},
]
