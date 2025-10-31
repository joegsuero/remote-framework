from remote_framework.backends.auth.exceptions import AuthError
from .backends import get_backend
from .exceptions import (
    MultipleObjectsReturned,
    ObjectDoesNotExist,
    RemoteConnectionError,
    RemoteAPIError,
)

REPR_OUTPUT_SIZE = 20


class RemoteQuerySet:
    """QuerySet for remote models that mimics Django ORM behavior over HTTP APIs."""

    def __init__(self, model, backend=None):
        self.model = model
        self._cached_raw = None
        self._cached_count = None

        self._backend = self._initialize_backend(backend)

        self._filters = {}
        self._limit = None
        self._offset = None
        self._ordering = []

    def _initialize_backend(self, backend=None):
        """
        Initialize backend.
        Si el manager nos pasa un backend, lo usamos.
        Si no, creamos uno (fallback).
        """
        if backend:
            return backend

        # --- INICIO DEL FALLBACK ---
        # Esta lógica ahora es redundante si siempre se usa el Manager,
        # pero es bueno mantenerla por robustez.
        try:
            auth_method = getattr(self.model, 'remote_auth_method', None)
            auth_config = getattr(self.model, 'remote_auth_config', {})
            timeout = getattr(self.model, 'remote_timeout', None)
            max_retries = getattr(self.model, 'remote_max_retries', None)

            backend_class = get_backend('http')
            return backend_class(
                auth_method=auth_method,
                auth_config=auth_config,
                timeout=timeout,
                max_retries=max_retries
            )
        except Exception as e:
            raise RemoteConnectionError(f"Failed to initialize backend: {e}")

    # === QUERY METHODS (CHAINABLE) ===

    def all(self):
        """Return a new QuerySet copy."""
        return self._clone()

    def filter(self, **kwargs):
        """Return new QuerySet with matching objects."""
        clone = self._clone()
        clone._filters.update(kwargs)
        return clone

    def exclude(self, **kwargs):
        """Return new QuerySet with non-matching objects."""
        clone = self._clone()
        # TODO: Implement proper exclusion when backend supports it
        return clone

    def order_by(self, *fields):
        """Return new QuerySet with specified ordering."""
        clone = self._clone()
        clone._ordering = list(fields)
        return clone

    def limit(self, count):
        """Limit number of results (equivalent to [:count])."""
        clone = self._clone()
        clone._limit = count
        return clone

    def offset(self, count):
        """Skip number of results (equivalent to [count:])."""
        clone = self._clone()
        clone._offset = count
        return clone

    # === EXECUTION METHODS (RETURN RESULTS) ===

    def get(self, **kwargs):
        """Get exactly one matching object."""
        try:
            queryset = self.filter(**kwargs) if kwargs else self
            results = list(queryset[:2])
            if not results:
                raise ObjectDoesNotExist(
                    f"{self.model._meta.object_name} matching query does not exist.")
            if len(results) > 1:
                raise MultipleObjectsReturned(
                    f"get() returned more than one {self.model._meta.object_name}")

            return results[0]
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise  # Re-raise specific remote exceptions
        except Exception as e:
            raise RemoteConnectionError(f"Failed to retrieve object: {e}")

    def first(self):
        """Return first object or None."""
        try:
            clone = self._clone()
            clone._limit = 1
            raw = clone._fetch_raw()
            return self.model(**raw[0]) if raw else None
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to get first object: {e}")

    def last(self):
        """Return last object or None."""
        try:
            results = list(self)
            return results[-1] if results else None
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to get last object: {e}")

    def count(self):
        """Return total number of objects."""
        try:
            if self._cached_count is not None:
                return self._cached_count
            clone = self._clone()
            clone._limit = 0
            clone._fetch_raw()
            self._cached_count = clone._cached_count
            return self._cached_count
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to count objects: {e}")

    def exists(self):
        """Return True if QuerySet contains any results."""
        try:
            clone = self._clone()
            clone._limit = 1
            return bool(clone._fetch_raw())
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to check existence: {e}")

    # === WRITE OPERATIONS ===

    def create(self, **kwargs):
        """Create new object with given parameters."""
        try:
            return self._backend.create(self.model, data=kwargs)
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to create object: {e}")

    def update(self, **kwargs):
        """Update all objects in QuerySet.

        WARNING: Executes 1 GET + N PATCH/PUT requests. Avoid on large querysets.
        """
        if not kwargs:
            return 0

        try:
            rows_updated = 0
            for obj in self:
                pk_name = self.model._meta.pk.name
                remote_id = getattr(obj, pk_name)

                if hasattr(self._backend, 'patch'):
                    self._backend.patch(self.model, remote_id, data=kwargs)
                else:
                    self._backend.update(self.model, remote_id, data=kwargs)

                rows_updated += 1

            return rows_updated
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to update objects: {e}")

    def delete(self):
        """Delete all objects in QuerySet.

        WARNING: Executes 1 GET + N DELETE requests. Avoid on large querysets.
        """
        try:
            rows_deleted = 0
            objects_to_delete = list(self)
            pk_name = self.model._meta.pk.name

            for obj in objects_to_delete:
                remote_id = getattr(obj, pk_name)
                self._backend.delete(self.model, remote_id)
                rows_deleted += 1

            return rows_deleted
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to delete objects: {e}")

    # === CONVENIENCE METHODS ===

    def get_or_create(self, defaults=None, **kwargs):
        """Lookup object with given parameters, create it if doesn't exist.

        WARNING: Not atomic for remote APIs.
        """
        try:
            defaults = defaults or {}
            try:
                obj = self.get(**kwargs)
                return obj, False
            except ObjectDoesNotExist:
                params = {**kwargs, **defaults}
                obj = self.create(**params)
                return obj, True
            except MultipleObjectsReturned:
                obj = self.filter(**kwargs).first()
                return obj, False
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed in get_or_create: {e}")

    def update_or_create(self, defaults=None, **kwargs):
        """Update object with defaults, or create it if doesn't exist.

        WARNING: Not atomic for remote APIs.
        """
        try:
            defaults = defaults or {}
            try:
                obj = self.get(**kwargs)
                if defaults:
                    pk_name = self.model._meta.pk.name
                    pk_value = getattr(obj, pk_name)
                    self.model.objects.filter(
                        **{pk_name: pk_value}).update(**defaults)
                    obj = self.get(**{pk_name: pk_value})
                return obj, False
            except ObjectDoesNotExist:
                params = {**kwargs, **defaults}
                obj = self.create(**params)
                return obj, True
            except MultipleObjectsReturned:
                obj = self.filter(**kwargs).first()
                if obj and defaults:
                    pk_name = self.model._meta.pk.name
                    pk_value = getattr(obj, pk_name)
                    self.model.objects.filter(
                        **{pk_name: pk_value}).update(**defaults)
                    obj = self.get(**{pk_name: pk_value})
                return obj, False
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed in update_or_create: {e}")

    def bulk_create(self, objs, batch_size=None):
        """Create multiple objects in single operation."""
        try:
            if not objs:
                return []

            objects_data = []
            for obj in objs:
                data = {}
                for field in self.model._meta.fields:
                    if hasattr(obj, field.name):
                        value = getattr(obj, field.name)
                        if value is not None:
                            data[field.name] = value
                objects_data.append(data)

            if hasattr(self._backend, 'bulk_create'):
                return self._backend.bulk_create(self.model, objects_data)
            else:
                return [self.create(**data) for data in objects_data]
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed in bulk_create: {e}")

    # === UTILITY METHODS ===

    def earliest(self, field_name=None):
        """Return earliest object by given field."""
        try:
            if field_name is None:
                field_name = self.model._meta.pk.name
            return self.order_by(field_name).first()
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to get earliest object: {e}")

    def latest(self, field_name=None):
        """Return latest object by given field."""
        try:
            if field_name is None:
                field_name = self.model._meta.pk.name
            return self.order_by(f'-{field_name}').first()
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to get latest object: {e}")

    def in_bulk(self, id_list=None, field_name='remote_id'):
        """Return dictionary mapping IDs to objects."""
        try:
            if id_list is None:
                queryset = self.all()
            else:
                queryset = self.filter(**{f'{field_name}__in': id_list})
            return {getattr(obj, field_name): obj for obj in queryset}
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to get objects in bulk: {e}")

    def none(self):
        """Return empty QuerySet."""
        clone = self._clone()
        clone._cached_raw = []
        clone._cached_count = 0
        return clone

    def json(self):
        """Return raw serialized data as list of dicts."""
        return list(self._fetch_raw())

    # === UNIMPLEMENTED METHODS (FOR FUTURE) ===

    def values(self, *fields):
        """Return QuerySet that returns dictionaries instead of model instances."""
        raise NotImplementedError(
            "values() not implemented for RemoteQuerySet")

    def values_list(self, *fields, flat=False):
        """Return QuerySet that returns tuples of values."""
        raise NotImplementedError(
            "values_list() not implemented for RemoteQuerySet")

    def iterator(self, chunk_size=None):
        """Return iterator over results."""
        return iter(self)

    # === INTERNAL METHODS ===

    def _clone(self):
        """Create exact copy of current queryset."""
        clone = self.__class__(self.model, self._backend)
        clone._filters = self._filters.copy()
        clone._limit = self._limit
        clone._offset = self._offset
        clone._ordering = self._ordering.copy()
        return clone

    def _fetch_raw(self):
        """Fetch and cache raw results from backend."""
        if self._cached_raw is not None:
            return self._cached_raw

        try:
            data = self._backend.list(
                self.model,
                filters=self._filters,
                limit=self._limit,
                offset=self._offset,
                ordering=self._ordering
            )

            self._cached_raw = data.get('results', [])
            self._cached_count = data.get('count', len(self._cached_raw))
            return self._cached_raw
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to execute query: {e}")

    # === PYTHON PROTOCOLS ===

    def __iter__(self):
        """Make QuerySet iterable."""
        try:
            for item in self._fetch_raw():
                yield self.model(**item)
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Failed to iterate over queryset: {e}")

    def __getitem__(self, key):
        """Support slicing and index access."""
        try:
            if isinstance(key, slice):
                clone = self._clone()
                start = key.start or 0
                if self._offset:
                    start += self._offset
                clone._offset = start
                if key.stop is not None:
                    clone._limit = key.stop - start
                if key.step is not None:
                    raise NotImplementedError("Slicing step not supported")
                return clone
            else:
                if key < 0:
                    if self._cached_count is None:
                        self.count()
                    if abs(key) > self._cached_count:
                        raise IndexError("Index out of range")
                    key = self._cached_count + key

                clone = self._clone()
                clone._offset = (clone._offset or 0) + key
                clone._limit = 1
                raw = clone._fetch_raw()
                if not raw:
                    raise IndexError("Index out of range")
                return self.model(**raw[0])
        except (RemoteConnectionError, RemoteAPIError, AuthError):
            raise
        except Exception as e:
            if isinstance(e, (IndexError, ValueError)):
                raise
            raise RemoteConnectionError(f"Failed to access element: {e}")

    def __len__(self):
        """Return number of elements in QuerySet."""
        return self.count()

    def __bool__(self):
        """Return True if QuerySet contains elements."""
        return self.exists()

    def __repr__(self):
        try:
            data = list(self[: REPR_OUTPUT_SIZE + 1])
            if len(data) > REPR_OUTPUT_SIZE:
                data[-1] = "...(remaining elements truncated)..."
            return "<%s %r>" % (self.__class__.__name__, data)
        except (RemoteConnectionError, RemoteAPIError, AuthError) as e:
            return f"<RemoteQuerySet: {self.model.__name__} [Error: {e}]>"
        except Exception as e:
            return (f"<RemoteQuerySet: {self.model.__name__} "
                    f"[filters: {self._filters}, limit: {self._limit}, "
                    f"offset: {self._offset}, ordering: {self._ordering}] "
                    f"(Error: {e})>")
