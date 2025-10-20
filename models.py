# django_remote_model/models.py (versión simplificada)
from django.db import models
from .manager import RemoteManager


class RemoteModel(models.Model):
    """
    Clase base para modelos remotos (versión simplificada)
    """
    remote_id = models.BigIntegerField(primary_key=True)

    # Configuración remota como atributos de clase
    remote_endpoint = None
    remote_auth_method = None
    remote_auth_config = {}
    remote_timeout = None
    remote_max_retries = None

    class Meta:
        abstract = True

    def __init__(self, *args, **kwargs):
        self._state = {}
        super().__init__(*args, **kwargs)

    @classmethod
    def get_remote_endpoint(cls):
        if cls.remote_endpoint:
            return cls.remote_endpoint
        return f"{cls._meta.model_name}s/"

    objects = RemoteManager()
