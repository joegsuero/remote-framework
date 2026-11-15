try:
    from django.db import models
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.models is the Django adapter, and Django is not "
        "installed. Install the django extra: "
        "pip install 'django-remote-framework[django]'. The HTTP client, the "
        "contract and the CLI work without it.") from error

from .deadlines import DeadlineExceeded
from .exceptions import RemoteAPIError, RemoteConnectionError
from .manager import RemoteManager
from .resilience import CircuitOpen

#: Values Django uses for an unset field that must be read as "no primary key".
_EMPTY_PK_VALUES = (None, '')


class RemoteModel(models.Model):
    """Base class for remote models.

    Identity note: ``remote_id`` is Django's primary key and mirrors whatever
    field the remote service uses as its identifier. Which field that is comes
    from ``pk_field`` (``'id'`` by default). Both are nullable/blank because a
    freshly built instance has no remote identity yet -- that is precisely how
    ``save()`` tells a create from an update.
    """

    # Django's primary key. A mirror of the remote identifier, kept as text so
    # it can hold an int id, a UUID or a slug without changing the base class.
    remote_id = models.CharField(
        primary_key=True, max_length=255, blank=True, default='')
    # The remote identifier itself, under its default name. Nullable: an
    # unsaved instance genuinely has no id yet.
    id = models.BigIntegerField(null=True, blank=True, default=None)

    #: The ``REMOTE_SERVICES`` section this model's service is configured in.
    remote_service = None
    remote_base_url = None
    remote_endpoint = None
    remote_backend = None
    remote_auth_method = None
    remote_auth_config = None
    remote_timeout = None
    remote_max_retries = None

    # Override in the model definition when the remote PK is another field.
    pk_field = 'id'

    class Meta:
        abstract = True
        managed = False

    def __init__(self, *args, **kwargs):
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
        model_name = getattr(cls._meta, 'model_name', None) if hasattr(cls, '_meta') else cls.__name__.lower()
        return f"{model_name}s/"

    objects = RemoteManager()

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

        # Mirror the remote identifier into remote_id (Django's PK).
        remote_pk_value = getattr(self, self.pk_field, None)
        if (remote_pk_value not in _EMPTY_PK_VALUES
                and self.remote_id in _EMPTY_PK_VALUES):
            self.remote_id = remote_pk_value

    def _get_pk_value(self):
        """Return the remote primary key, or ``None`` when the object is new.

        Django initialises an unset ``CharField`` primary key to ``''``, not to
        ``None``. Reading ``self.pk`` alone therefore makes every brand-new
        instance look like an existing one, and ``save()`` issues a PUT against
        a URL with no id. Both empty forms are normalised here.
        """
        for candidate in (self.pk, getattr(self, self.pk_field, None)):
            if candidate not in _EMPTY_PK_VALUES:
                return candidate
        return None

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

    def save(self, force_insert=False, force_update=False, update_fields=None):
        """Saves instance to the remote service (CREATE or UPDATE)."""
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

        except (RemoteAPIError, RemoteConnectionError, CircuitOpen,
                DeadlineExceeded):
            # Already carries status_code and body; flattening it here would
            # report a 400 validation error as a connection failure.
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to save object: {e}") from e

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
            # Django's own delete() sets pk to None; _get_pk_value() reads
            # both None and '' as "no identity".
            setattr(self, self.pk_field, None)
            self.remote_id = None

            return deleted_data

        except (RemoteAPIError, RemoteConnectionError, CircuitOpen,
                DeadlineExceeded):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to delete object: {e}") from e
