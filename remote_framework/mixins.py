from rest_framework.pagination import LimitOffsetPagination
from url_filter.integrations.drf import DjangoFilterBackend
from rest_framework import filters
from django.utils.functional import cached_property
from rest_framework.response import Response
from rest_framework import status

from remote_framework.exceptions import ObjectDoesNotExist


class RemoteFrameworkMixin:
    """
    Mixin para ModelViewSet que adapta el comportamiento del ORM remoto
    e implementa la lógica 'get_instance' para la acción DELETE.
    """

    pagination_class = LimitOffsetPagination
    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter
    ]

    @cached_property
    def _model_fields(self):
        """A property that is used by the following methods"""
        if hasattr(self, 'queryset') and self.queryset is not None:
            # Asumiendo que RemoteModel hereda de models.Model o sigue un patrón similar
            model = self.queryset.model
            return [f.name for f in model._meta.fields if f.name not in ['pk', 'id']]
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

    def destroy(self, request, *args, **kwargs):
        """
        Sobrescribe la acción DELETE para enviar 'get_instance'
        al ORM remoto (RemoteQuerySet) y manejar la respuesta.
        """

        try:
            instance = self.get_object()
        except Exception:
            return Response(
                {"detail": "No encontrado."},
                status=status.HTTP_404_NOT_FOUND
            )

        get_instance = request.query_params.get(
            'get_instance', 'false').lower() in ('true', '1')

        try:
            deleted_object_data = instance.delete()
        except ObjectDoesNotExist:
            return Response(
                {"detail": "No encontrado."},
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            return Response(
                {"error": f"Fallo en el servicio remoto al eliminar: {e}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        if deleted_object_data is not None and get_instance:
            serializer = self.get_serializer(instance=instance)

            return Response(serializer.data, status=status.HTTP_200_OK)

        else:
            return Response(status=status.HTTP_204_NO_CONTENT)
