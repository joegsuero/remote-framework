from django.db import models
from .manager import RemoteManager
from .exceptions import RemoteModelException


class RemoteModel(models.Model):
    """
    Clase base para modelos remotos
    """
    remote_id = models.BigIntegerField(primary_key=True)
    _remote_meta = None

    class Meta:
        abstract = True

    def __init__(self, *args, **kwargs):
        self._state = {}
        super().__init__(*args, **kwargs)

    @classmethod
    def get_remote_endpoint(cls):
        if hasattr(cls._meta, 'remote_endpoint'):
            return cls._meta.remote_endpoint
        # Por defecto, usa el nombre del modelo en plural
        return f"{cls._meta.model_name}s/"

    objects = RemoteManager()
