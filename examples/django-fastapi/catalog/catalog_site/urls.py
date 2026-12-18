"""The catalog contract, served at /api/ by the framework's DRF door."""

from django.urls import include, path
from products.actions import ACTIONS
from products.models import Product
from shop_contracts import Catalog

from remote_framework.server import serve

urlpatterns = [
    path('api/', include(serve(Catalog, Product=Product.objects.all(), actions=ACTIONS))),
]
