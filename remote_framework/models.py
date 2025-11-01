from django.db import models
from .manager import RemoteManager
from .exceptions import RemoteConnectionError


class RemoteModel(models.Model):
    """Base class for remote models"""
    remote_id = models.CharField(primary_key=True)
    # The 'id' field below might not be strictly necessary if another field is the source PK, but it's included because is Django default pk field
    id = models.BigIntegerField()

    remote_base_url = None
    remote_endpoint = None
    remote_auth_method = None
    remote_auth_config = {}
    remote_timeout = None
    remote_max_retries = None

    # The 'pk_field' field below must be overwritten in the model definition if the PK source is another field
    pk_field = 'id'

    class Meta:
        abstract = True
        managed = False

    def __init__(self, *args, **kwargs):
        # We need to call _set_pk_val on init, which super().__init__ does,
        # but the remote_id logic should run *after* raw data is set.
        self._state = {}
        self._raw_data = kwargs.copy()
        pk_value = kwargs.get(self.pk_field)
        if pk_value is not None:
            kwargs['remote_id'] = pk_value
        super().__init__(*args, **kwargs)

    def json(self):
        return self._raw_data

    @classmethod
    def get_remote_base_url(cls):
        return cls.remote_base_url

    @classmethod
    def get_remote_endpoint(cls):
        if cls.remote_endpoint:
            return cls.remote_endpoint
        return f"{cls._meta.model_name}s/"

    remotes = RemoteManager()

    # --- HELPER METHODS ---

    @classmethod
    def _get_backend(cls):
        """Gets cached backend instance from manager."""
        return cls.objects.get_backend()

    def _get_serializable_data(self, update_fields=None):
        """Prepares the data dictionary to send to the API."""
        all_field_names = [
            f.name for f in self._meta.fields if not f.primary_key]

        fields_to_save = (
            [f for f in update_fields if f in all_field_names]
            if update_fields else all_field_names
        )

        # Get values using self.__dict__ for efficiency/simplicity
        return {
            field_name: getattr(self, field_name)
            for field_name in fields_to_save
            if hasattr(self, field_name)
        }

    def _update_self_from_instance(self, instance):
        """Updates current instance state with data from backend."""
        if not instance:
            return

        for field in self._meta.fields:
            field_name = field.name
            if hasattr(instance, field_name):
                setattr(self, field_name, getattr(instance, field_name))

        if hasattr(instance, '_raw_data'):
            self._raw_data = instance._raw_data

        # Ensure remote_id (the PK) is set if the remote PK field is set.
        remote_pk_value = getattr(self, self.pk_field, None)
        if remote_pk_value and not self.remote_id:
            self.remote_id = remote_pk_value

    def _get_pk_value(self):
        """Tries to get the PK from remote_id (Django PK) or pk_field."""
        pk_value = self.pk
        if pk_value is None:
            pk_value = getattr(self, self.pk_field, None)
        return pk_value

    def _remote_create(self, backend):
        """Handles the CREATE operation."""
        data = self._get_serializable_data()
        created_instance = backend.create(self.__class__, data=data)
        self._update_self_from_instance(created_instance)

    def _remote_update(self, backend, pk_value, update_fields):
        """Handles the UPDATE operation (PATCH or PUT)."""
        data = self._get_serializable_data(update_fields=update_fields)

        # Use PATCH if update_fields is present and backend supports it
        if update_fields and hasattr(backend, 'patch'):
            updated_instance = backend.patch(
                self.__class__, pk_value, data=data)
        else:
            # For PUT/full update, ensure all fields are sent if update_fields was passed
            if update_fields:
                data = self._get_serializable_data()  # Full data

            updated_instance = backend.update(
                self.__class__, pk_value, data=data)

        self._update_self_from_instance(updated_instance)

    def _save_locally(self, force_insert=False, force_update=False, update_fields=None):
        """
        Saves the current instance data to the local Django database.
        Raises an exception if Meta.managed is False.
        """

        # EXPLICIT VALIDATION REQUIRED
        if not self._meta.managed:
            raise ValueError(
                f"Cannot save {self._meta.object_name} locally because its Meta.managed "
                f"is set to False. To use save(local=True), please define the model "
                f"with 'class Meta: managed = True' to enable local persistence."
            )

        try:
            super().save(force_insert=force_insert,
                         force_update=force_update, update_fields=update_fields)
        except Exception as e:
            raise RemoteConnectionError(f"Failed to save object locally: {e}")

    def save(self, force_insert=False, force_update=False, update_fields=None, local=False):
        """Saves instance to the remote service (default) OR to the local database (if local=True)."""
        if local:
            return self._save_locally(
                force_insert=force_insert,
                force_update=force_update,
                update_fields=update_fields
            )

        if force_insert and force_update:
            raise ValueError("Cannot force both insert and update")

        backend = self._get_backend()
        pk_value = self._get_pk_value()

        # Determine if it's a create operation
        is_create = force_insert or (pk_value is None and not force_update)

        try:
            if is_create:
                self._remote_create(backend)
            elif pk_value is not None:
                self._remote_update(backend, pk_value, update_fields)
            else:
                # Should not happen if logic is correct, but handles a safe fallback
                raise ValueError(
                    "Cannot update an object without a primary key.")

        except Exception as e:
            raise RemoteConnectionError(f"Failed to save object: {e}")

    def delete(self, get_instance=False, **kwargs):
        """Deletes instance from the remote service."""
        pk_value = self._get_pk_value()
        if pk_value is None:
            raise ValueError(
                f"{self._meta.object_name} object can't be deleted because "
                f"its primary key attribute is set to None."
            )

        backend = self._get_backend()

        try:
            deleted_data = backend.delete(
                self.__class__, pk_value, get_instance=get_instance)

            if deleted_data:
                self._update_self_from_instance(deleted_data)

            # Clear the primary key fields after a successful delete
            setattr(self, self.pk_field, None)
            self.remote_id = None

            return deleted_data

        except Exception as e:
            raise RemoteConnectionError(f"Failed to delete object: {e}")
