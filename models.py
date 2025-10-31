from django.db import models
from .manager import RemoteManager
from .exceptions import RemoteConnectionError


class RemoteModel(models.Model):
    """
    Clase base para modelos remotos
    """
    remote_id = models.CharField(primary_key=True)
    id = models.BigIntegerField()

    remote_base_url = None
    remote_endpoint = None
    remote_auth_method = None
    remote_auth_config = {}
    remote_timeout = None
    remote_max_retries = None

    pk_field = 'id'

    class Meta:
        abstract = True
        managed = False

    def __init__(self, *args, **kwargs):
        self._state = {}
        kwargs['remote_id'] = kwargs.get(self.pk_field)
        self._raw_data = kwargs.copy()
        super().__init__(*args, **kwargs)

    def json(self):
        return self._raw_data

    @classmethod
    def get_remote_base_url(cls):
        if cls.remote_base_url:
            return cls.remote_base_url
        return None

    @classmethod
    def get_remote_endpoint(cls):
        if cls.remote_endpoint:
            return cls.remote_endpoint
        return f"{cls._meta.model_name}s/"

    objects = RemoteManager()

    # --- NUEVOS MÉTODOS AYUDANTES ---

    @classmethod
    def _get_backend(cls):
        """
        Obtiene la instancia del backend cacheada desde el manager.
        """
        return cls.objects.get_backend()

    def _get_serializable_data(self, update_fields=None):
        """
        Prepara el diccionario de datos para enviar a la API.
        """
        data = {}
        all_field_names = [
            f.name for f in self._meta.fields if not f.primary_key]

        if update_fields:
            fields_to_save = [f for f in update_fields if f in all_field_names]
        else:
            fields_to_save = all_field_names

        for field_name in fields_to_save:
            if hasattr(self, field_name):
                data[field_name] = getattr(self, field_name)

        return data

    def _update_self_from_instance(self, instance):
        """
        Actualiza el estado de la instancia actual con los datos
        devueltos por el backend tras un create/update.
        """
        if not instance:
            return

        for field in self._meta.fields:
            field_name = field.name
            if hasattr(instance, field_name):
                setattr(self, field_name, getattr(instance, field_name))

        if hasattr(instance, '_raw_data'):
            self._raw_data = instance._raw_data

        if getattr(self, self.pk_field) and not self.remote_id:
            self.remote_id = getattr(self, self.pk_field)

    def save(self, force_insert=False, force_update=False, update_fields=None):
        """
        Guarda la instancia en el servicio remoto.

        - Si no tiene .pk (remote_id) o se fuerza insert, hace un CREATE.
        - Si tiene .pk o se fuerza update, hace un UPDATE (PATCH o PUT).
        """
        if force_insert and force_update:
            raise ValueError("Cannot force both insert and update")

        backend = self._get_backend()
        pk_value = getattr(self, self.pk_field)
        if not pk_value:
            pk_value = getattr(self, 'pk')
        if pk_value is None:
            force_insert = True

        try:
            if force_insert:
                data = self._get_serializable_data()
                created_instance = backend.create(self.__class__, data=data)
                self._update_self_from_instance(created_instance)

            else:
                data = self._get_serializable_data(update_fields=update_fields)
                if update_fields and hasattr(backend, 'patch'):
                    updated_instance = backend.patch(
                        self.__class__, pk_value, data=data)
                else:
                    if update_fields:
                        data = self._get_serializable_data()

                    updated_instance = backend.update(
                        self.__class__, pk_value, data=data)

                self._update_self_from_instance(updated_instance)

        except Exception as e:
            raise RemoteConnectionError(f"Failed to save object: {e}")

    def delete(self, get_instance=False, **kwargs):
        """
        Borra la instancia en el servicio remoto.
        """
        pk_value = getattr(self, self.pk_field)
        if not pk_value:
            pk_value = getattr(self, 'pk')
        if pk_value is None:
            raise ValueError(
                f"{self._meta.object_name} object can't be deleted because "
                f"its {self.pk_field} attribute is set to None."
            )

        backend = self._get_backend()

        try:
            deleted_data = backend.delete(self.__class__, pk_value,
                                          get_instance=get_instance)

            if deleted_data:

                self._update_self_from_instance(deleted_data)
                setattr(self, self.pk_field, None)
            return deleted_data

        except Exception as e:
            raise RemoteConnectionError(f"Failed to delete object: {e}")
