from rest_framework.pagination import LimitOffsetPagination
from rest_framework import filters, viewsets
from url_filter.integrations.drf import DjangoFilterBackend
from django.utils.functional import cached_property
from django.db.models import Q

class RemoteFrameworkMixin:
    """
    Mixin for ViewSets that enables compatibility with django-remote-model.
    
    Features:
    - Automatic field discovery for filtering, searching, and ordering.
    - Support for exclusion filters via 'exclude__' prefix in query parameters.
    - Standardized pagination (LimitOffset).
    """
    
    pagination_class = LimitOffsetPagination
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    
    @cached_property
    def _get_exposed_fields(self):
        """Identify fields that can be filtered/ordered."""
        if hasattr(self, 'get_queryset'):
            model = self.get_queryset().model
            return [f.name for f in model._meta.get_fields() if hasattr(f, 'name') and f.name not in ['id', 'pk']]
        return []

    def get_filter_fields(self):
        return getattr(self, 'filterset_fields', self._get_exposed_fields)

    @property
    def filter_fields(self):
        # Compatibility with older DRF/url-filter versions
        return self.get_filter_fields()

    @property
    def ordering_fields(self):
        return getattr(self, 'ordering_fields', self._get_exposed_fields)

    @property
    def search_fields(self):
        return getattr(self, 'search_fields', self._get_exposed_fields)

    def filter_queryset(self, queryset):
        """
        Enhances standard filtering with exclusion support.
        Expects query params like 'exclude__field=value'.
        """
        # 1. Apply standard filters (DjangoFilterBackend, Search, Ordering)
        queryset = super().filter_queryset(queryset)
        
        # 2. Apply Custom Exclusions
        query_params = self.request.query_params
        exclude_params = {}
        
        for param, value in query_params.items():
            if param.startswith('exclude__'):
                # Extract the actual lookup (e.g., exclude__name__icontains -> name__icontains)
                lookup = param[len('exclude__'):]
                
                # Normalize values (DRF specific strings to Python types)
                if value.lower() == 'true':
                    value = True
                elif value.lower() == 'false':
                    value = False
                elif value.lower() == 'null':
                    value = None
                
                exclude_params[lookup] = value
        
        if exclude_params:
            queryset = queryset.exclude(**exclude_params)
            
        return queryset
