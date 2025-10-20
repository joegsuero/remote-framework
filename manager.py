from django.db import models
from .query import RemoteQuerySet


class RemoteManager(models.Manager):
    """
    Manager que utiliza RemoteQuerySet en lugar del QuerySet estándar.
    """

    def get_queryset(self):
        """
        Este es el "gancho" principal. Django llama a esto
        para obtener la instancia base del QuerySet.

        self.model es inyectado automáticamente por Django 
        porque heredamos de models.Manager.
        """
        return RemoteQuerySet(self.model)

    # -----------------------------------------------------------------
    # MÉTODOS DE QUERYSET (OPCIONAL, PERO RECOMENDADO)
    # -----------------------------------------------------------------
    #
    # Por defecto, Django proxificará TODOS los métodos
    # de RemoteQuerySet (filter, all, get, order_by...).

    def create(self, **kwargs):
        """
        Método de conveniencia para 'objects.create()'.
        """
        return self.get_queryset().create(**kwargs)

    # ¡YA NO NECESITAS!
    # - contribute_to_class
