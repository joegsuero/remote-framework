from rest_framework.pagination import LimitOffsetPagination
from url_filter.integrations.drf import DjangoFilterBackend
from rest_framework import filters
from django.utils.functional import cached_property


class RemoteFrameworkMixin:
    pagination_class = LimitOffsetPagination
    filter_backends = [DjangoFilterBackend,
                       filters.SearchFilter, filters.OrderingFilter]

    @cached_property
    def _model_fields(self):
        """Una sola propiedad que usan ambos"""
        if hasattr(self, 'queryset') and self.queryset is not None:
            model = self.queryset.model
            print("Here")
            return [f.name for f in model._meta.fields if f.name not in ['id', 'pk']]
        return []

    @property
    def filter_fields(self):
        return self._model_fields

    @property
    def ordering_fields(self):
        return self._model_fields

    @property
    def search_fields(self):
        return self._model_fields
