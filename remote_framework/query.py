from remote_framework.backends.auth.exceptions import AuthError
# Assuming this is still used for fallback logic
from .backends import get_backend
from .exceptions import (
    MultipleObjectsReturned,
    ObjectDoesNotExist,
    RemoteConnectionError,
    RemoteAPIError,
)

REPR_OUTPUT_SIZE = 20
REMOTE_EXCEPTIONS = (RemoteConnectionError, RemoteAPIError, AuthError)


class RemoteQuerySet:
    """QuerySet for remote models mimicking Django ORM over HTTP APIs."""

    def __init__(self, model, backend=None):
        self.model = model
        self._cached_raw = None
        self._cached_count = None
        self._backend = backend  # Expecting backend from RemoteManager

        # Query parameters
        self._filters = {}
        self._excludes = {}
        self._limit = None
        self._offset = None
        self._ordering = []
        self._values_fields = None   # For values()
        self._values_list_fields = None  # For values_list()
        self._values_list_flat = False
        self._raw_mode = False

    def _initialize_backend(self, backend=None):
        """Initializes backend (only used for robustness/testing fallback)."""
        if backend:
            return backend

        # Fallback logic (redundant if Manager is always used)
        try:
            Model = self.model
            backend_class = get_backend('http')
            return backend_class(
                auth_method=getattr(Model, 'remote_auth_method', None),
                auth_config=getattr(Model, 'remote_auth_config', {}),
                timeout=getattr(Model, 'remote_timeout', None),
                max_retries=getattr(Model, 'remote_max_retries', None)
            )
        except Exception as e:
            raise RemoteConnectionError(f"Failed to initialize backend: {e}")

    # === CHAINABLE METHODS ===

    def all(self):
        """Return a new QuerySet copy."""
        return self._clone()

    def filter(self, **kwargs):
        """Return new QuerySet with matching objects."""
        clone = self._clone()
        clone._filters.update(kwargs)
        return clone

    def exclude(self, **kwargs):
        """Return new QuerySet with non-matching objects.

        Exclusion filters are sent to the backend prefixed with 'exclude__'
        so the API can handle negation.
        """
        clone = self._clone()
        clone._excludes.update(kwargs)
        return clone

    def order_by(self, *fields):
        """Return new QuerySet with specified ordering."""
        clone = self._clone()
        clone._ordering = list(fields)
        return clone

    def limit(self, count):
        """Limit number of results."""
        clone = self._clone()
        clone._limit = count
        return clone

    def offset(self, count):
        """Skip number of results."""
        clone = self._clone()
        clone._offset = count
        return clone

    # === EXECUTION METHODS ===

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
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to retrieve object: {e}")

    def first(self):
        """Return first object or None."""
        try:
            clone = self.limit(1)
            raw = clone._fetch_raw()
            return self.model(**raw[0]) if raw else None
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to get first object: {e}")

    def last(self):
        """Return last object or None."""
        try:
            results = list(self)
            return results[-1] if results else None
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to get last object: {e}")

    def count(self):
        """Return total number of objects."""
        if self._cached_count is not None:
            return self._cached_count
        try:
            clone = self._clone()
            clone._limit = 0  # Convention to ask the backend for count
            clone._fetch_raw()
            self._cached_count = clone._cached_count
            return self._cached_count
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to count objects: {e}")

    def exists(self):
        """Return True if QuerySet contains any results."""
        try:
            return bool(self.limit(1)._fetch_raw())
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to check existence: {e}")

    # === WRITE OPERATIONS ===

    def create(self, **kwargs):
        """Create new object with given parameters."""
        try:
            return self._backend.create(self.model, data=kwargs)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to create object: {e}")

    def update(self, **kwargs):
        """Update all objects in QuerySet (WARNING: Executes N requests)."""
        if not kwargs:
            return 0
        try:
            rows_updated = 0
            pk_name = self.model._meta.pk.name

            for obj in self:
                remote_id = getattr(obj, pk_name)
                # Determine update method (PATCH preferred for partial updates)
                if hasattr(self._backend, 'patch'):
                    self._backend.patch(self.model, remote_id, data=kwargs)
                else:
                    self._backend.update(self.model, remote_id, data=kwargs)
                rows_updated += 1

            return rows_updated
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to update objects: {e}")

    def delete(self):
        """Delete all objects in QuerySet (WARNING: Executes N requests)."""
        try:
            rows_deleted = 0
            pk_name = self.model._meta.pk.name

            for obj in list(self):  # Materialize the queryset before deleting
                remote_id = getattr(obj, pk_name)
                self._backend.delete(self.model, remote_id)
                rows_deleted += 1

            return rows_deleted
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to delete objects: {e}")

    def bulk_create(self, objs, batch_size=None):
        """Create multiple objects in single operation (if supported)."""
        try:
            if not objs:
                return []

            # Prepare data for API
            objects_data = [
                obj._get_serializable_data() if hasattr(
                    obj, '_get_serializable_data') else obj.__dict__.copy()
                for obj in objs
            ]

            if hasattr(self._backend, 'bulk_create'):
                return self._backend.bulk_create(self.model, objects_data)
            else:
                # Fallback to individual creates
                return [self.create(**data) for data in objects_data]
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed in bulk_create: {e}")

    # === UTILITY METHODS ===

    def in_bulk(self, id_list=None, field_name='remote_id'):
        """Return dictionary mapping IDs to objects."""
        try:
            if id_list is None:
                queryset = self.all()
            else:
                # Uses a custom filter convention for 'in' lookup
                queryset = self.filter(**{f'{field_name}__in': id_list})
            return {getattr(obj, field_name): obj for obj in queryset}
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to get objects in bulk: {e}")

    # earliest() and latest() simplified as they rely on order_by and first()
    def earliest(self, field_name=None):
        """Return earliest object by given field."""
        field_name = field_name or self.model._meta.pk.name
        return self.order_by(field_name).first()

    def latest(self, field_name=None):
        """Return latest object by given field."""
        field_name = field_name or self.model._meta.pk.name
        return self.order_by(f'-{field_name}').first()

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
        """Return QuerySet that returns dictionaries instead of model instances.

        If no fields are specified, all fields from the raw data are returned.
        """
        clone = self._clone()
        clone._values_fields = fields  # () means all fields, None means not in values mode
        return clone

    def values_list(self, *fields, flat=False):
        """Return QuerySet that returns tuples of values.

        If flat=True as a single field, returns a flat list of values.
        """
        if flat and len(fields) != 1:
            raise TypeError(
                "'flat' is only valid when values_list is called with a single field."
            )
        clone = self._clone()
        clone._values_list_fields = fields
        clone._values_list_flat = flat
        return clone

    def raw(self):
        """Modifier that ensures evaluation returns raw data (list of dicts)."""
        clone = self._clone()
        clone._raw_mode = True
        return clone

    def iterator(self, chunk_size=None):
        """Return iterator over results."""
        return iter(self)

    # === INTERNAL METHODS ===

    def _clone(self):
        """Create exact copy of current queryset."""
        clone = self.__class__(self.model, self._backend)
        clone._filters = self._filters.copy()
        clone._excludes = self._excludes.copy()
        clone._limit = self._limit
        clone._offset = self._offset
        clone._ordering = self._ordering.copy()
        clone._values_fields = self._values_fields
        clone._values_list_fields = self._values_list_fields
        clone._values_list_flat = self._values_list_flat
        clone._raw_mode = self._raw_mode
        return clone

    def _fetch_raw(self):
        """Fetch and cache raw results from backend."""
        if self._cached_raw is not None:
            return self._cached_raw

        try:
            # Merge filters and exclusion filters
            merged_filters = self._filters.copy()
            for key, value in self._excludes.items():
                merged_filters[f'exclude__{key}'] = value

            data = self._backend.list(
                self.model,
                filters=merged_filters,
                limit=self._limit,
                offset=self._offset,
                ordering=self._ordering
            )

            self._cached_raw = data.get('results', [])
            self._cached_count = data.get('count', len(self._cached_raw))
            return self._cached_raw
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to execute query: {e}")

    # === PYTHON PROTOCOLS ===

    def _get_item_slicing(self, key):
        """Handles queryset slicing (e.g., qs[1:5])."""
        clone = self._clone()
        start = key.start or 0

        # Adjust start for existing offset
        if self._offset:
            start += self._offset
        clone._offset = start

        # Calculate new limit
        if key.stop is not None:
            clone._limit = key.stop - start

        if key.step is not None:
            raise NotImplementedError("Slicing step not supported")
        return clone

    def _get_item_index(self, key):
        """Handles single index access (e.g., qs[3])."""
        # Handle negative index by calculating absolute position relative to count
        if key < 0:
            if self._cached_count is None:
                self.count()
            if abs(key) > self._cached_count:
                raise IndexError("Index out of range")
            key = self._cached_count + key

        # Request single object from the API based on offset + index
        clone = self._clone()
        clone._offset = (clone._offset or 0) + key
        clone._limit = 1
        raw = clone._fetch_raw()

        if not raw:
            raise IndexError("Index out of range")
        return self.model(**raw[0])

    def __iter__(self):
        """Make QuerySet iterable. Supports values() and values_list() modes."""
        try:
            for item in self._fetch_raw():
                # Handle raw mode
                if self._raw_mode:
                    yield item
                    continue

                if self._values_fields is not None:
                    # values() mode: return dicts with selected fields
                    if self._values_fields:
                        yield {k: item.get(k) for k in self._values_fields}
                    else:
                        yield item  # All fields
                elif self._values_list_fields is not None:
                    # values_list() mode: return tuples
                    if self._values_list_flat:
                        yield item.get(self._values_list_fields[0])
                    else:
                        yield tuple(item.get(f) for f in self._values_list_fields)
                else:
                    yield self.model(**item)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Failed to iterate over queryset: {e}")

    def __getitem__(self, key):
        """Support slicing and index access."""
        try:
            if isinstance(key, slice):
                return self._get_item_slicing(key)
            else:
                return self._get_item_index(key)
        except REMOTE_EXCEPTIONS:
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

    # Repr is left as-is, it's clear and robust in its error handling
    def __repr__(self):
        try:
            data = list(self[: REPR_OUTPUT_SIZE + 1])
            if len(data) > REPR_OUTPUT_SIZE:
                data[-1] = "...(remaining elements truncated)..."
            return "<%s %r>" % (self.__class__.__name__, data)
        except REMOTE_EXCEPTIONS as e:
            return f"<RemoteQuerySet: {self.model.__name__} [Error: {type(e).__name__}]>"
        except Exception as e:
            return (f"<RemoteQuerySet: {self.model.__name__} "
                    f"[filters: {self._filters}, limit: {self._limit}, "
                    f"offset: {self._offset}, ordering: {self._ordering}] "
                    f"(Error: {type(e).__name__})>")
