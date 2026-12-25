"""Models the generated server serves in tests.

Managed, unlike the remote models in ``tests/models.py``: the server reads
and writes a real table. No migrations, so the test database creates the
table directly.
"""
from django.db import models

from remote_framework.django.outbox import OutboxEvent


class Categoria(models.Model):
    nombre = models.CharField(max_length=50)

    class Meta:
        app_label = 'serverapp'
        # So that ordering by a ForeignKey to it would visibly differ from
        # ordering by the key.
        ordering = ['-nombre']


class Producto(models.Model):
    sku = models.CharField(max_length=20, unique=True)
    nombre = models.CharField(max_length=100)
    precio = models.DecimalField(max_digits=20, decimal_places=10)
    stock = models.IntegerField(null=True, blank=True)
    activo = models.BooleanField(default=True)
    ratio = models.FloatField(default=0)
    alta = models.DateTimeField()
    caduca = models.DateField(null=True, blank=True)
    lote = models.UUIDField(null=True, blank=True)
    # Not in the contract: never sent, never filterable.
    coste = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    notas = models.TextField(blank=True, default='')
    # Not editable: what a contract declaring it writable would drop.
    actualizado = models.DateTimeField(auto_now=True, null=True)
    # An enumeration and a list.
    estado = models.CharField(max_length=10, default='abierto')
    etiquetas = models.JSONField(default=list)
    # A message, in its wire form.
    envio = models.JSONField(null=True, blank=True)
    # A reference, served by a ForeignKey.
    categoria = models.ForeignKey(Categoria, null=True, blank=True,
                                  on_delete=models.SET_NULL)

    class Meta:
        app_label = 'serverapp'


class Product(models.Model):
    """The table behind ``remote_framework.conformance``'s ``Catalog.Product``."""
    sku = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=100)
    price = models.DecimalField(max_digits=20, decimal_places=10)
    stock = models.IntegerField(null=True, blank=True)
    active = models.BooleanField(default=True)
    created = models.DateTimeField()
    status = models.CharField(max_length=10, default='open')
    tags = models.JSONField(default=list)
    address = models.JSONField(null=True, blank=True)

    class Meta:
        app_label = 'serverapp'


class Evento(OutboxEvent):
    class Meta:
        app_label = 'serverapp'
