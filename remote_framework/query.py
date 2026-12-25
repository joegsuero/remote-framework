from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Iterator
from typing import Any, TypeVar, cast, overload

from remote_framework.backends.auth.exceptions import AuthError

from .deadlines import DeadlineExceeded
from .exceptions import (
    AsyncOnly,
    InvalidFilter,
    MultipleObjectsReturned,
    ObjectDoesNotExist,
    RealServiceCalled,
    RemoteAPIError,
    RemoteConnectionError,
)
from .resilience import CircuitOpen

REPR_OUTPUT_SIZE = 20
# InvalidFilter is here so that it is re-raised as it is: a mistake in the
# query must not be reported as a connection failure. RealServiceCalled too: a
# mistake of the test, which code ready for a service that is down would hide.
REMOTE_EXCEPTIONS = (RemoteConnectionError, RemoteAPIError, AuthError,
                     CircuitOpen, DeadlineExceeded, InvalidFilter, AsyncOnly,
                     RealServiceCalled)

_QS = TypeVar('_QS', bound='RemoteQuerySet')


def _add_conditions(conditions: dict[str, Any], new: dict[str, Any], method: str) -> None:
    """Add ``new`` to ``conditions``, refusing to replace one that is there.

    The ORM keeps both of ``.filter(x__gt=1).filter(x__gt=5)``. The wire
    carries one value per parameter, so the second used to replace the first
    in this dict, and the answer ignored a condition the caller had asked for.
    """
    for key, value in new.items():
        if key in conditions and conditions[key] != value:
            raise InvalidFilter(
                f"{method}({key}=...) is already on this queryset with another "
                f"value. The ORM would apply both; the wire carries one value "
                f"per filter, so the second would silently replace the first. "
                f"Combine them into one condition")
        conditions[key] = value


def _check_chunk(chunk_size: int | None) -> None:
    if chunk_size is not None and chunk_size < 1:
        raise ValueError(f'chunk_size={chunk_size}: at least one record at a time')


class RemoteQuerySet:
    """QuerySet for remote models mimicking Django ORM over HTTP APIs."""

    def __init__(self, model: Any, backend: Any = None) -> None:
        self.model = model
        self._cached_raw: list[dict[str, Any]] | None = None
        self._cached_count: int | None = None
        # Built lazily: a queryset created without a backend still works.
        # Any: the queryset asks a backend for optional methods (patch,
        # bulk_create, alist, acreate) by name.
        self._backend_obj: Any = backend

        # Query parameters
        self._filters: dict[str, Any] = {}
        self._excludes: dict[str, Any] = {}
        self._limit: int | None = None
        self._offset: int | None = None
        self._ordering: list[str] = []
        self._values_fields: tuple[str, ...] | None = None   # For values()
        self._values_list_fields: tuple[str, ...] | None = None  # For values_list()
        self._values_list_flat = False
        self._raw_mode = False

    @property
    def _backend(self) -> Any:
        """The backend for this queryset, built on first use if not injected."""
        if self._backend_obj is None:
            self._backend_obj = self._initialize_backend()
        return self._backend_obj

    def _initialize_backend(self, backend: Any = None) -> Any:
        """Return ``backend``, or build one from the model configuration."""
        if backend is not None:
            return backend

        # Fallback for querysets built without going through RemoteManager.
        from .manager import build_backend_for_model
        try:
            return build_backend_for_model(self.model)
        except Exception as e:
            raise RemoteConnectionError(
                f"Failed to initialize backend for {self.model.__name__}: {e}"
            ) from e

    # === CHAINABLE METHODS ===

    def all(self: _QS) -> _QS:
        """Return a new QuerySet copy."""
        return self._clone()

    def filter(self: _QS, **kwargs: Any) -> _QS:
        """Return new QuerySet with matching objects."""
        clone = self._clone()
        _add_conditions(clone._filters, kwargs, 'filter')
        return clone

    def exclude(self: _QS, **kwargs: Any) -> _QS:
        """Return new QuerySet with non-matching objects.

        Exclusion filters are sent to the backend prefixed with 'exclude__',
        one parameter per condition, and each leaves out the records matching
        it: chained ``.exclude(a=...).exclude(b=...)``, as in the ORM.

        ``exclude(a=..., b=...)`` in one call means something else in the ORM
        -- leave out the records matching both at once -- and the wire has no
        way to say "not all of these", so it is refused rather than sent with
        the other meaning.
        """
        if len(kwargs) > 1:
            raise InvalidFilter(
                f"exclude({', '.join(f'{key}=...' for key in kwargs)}) leaves "
                f"out only the records matching all of them at once, and the "
                f"wire cannot say that: each exclude__ parameter is excluded "
                f"on its own. To leave out records matching any of them, chain "
                f"the calls: exclude({next(iter(kwargs))}=...).exclude(...)")
        clone = self._clone()
        _add_conditions(clone._excludes, kwargs, 'exclude')
        return clone

    def order_by(self: _QS, *fields: str) -> _QS:
        """Return new QuerySet with specified ordering."""
        clone = self._clone()
        clone._ordering = list(fields)
        return clone

    def limit(self: _QS, count: int | None) -> _QS:
        """Limit number of results."""
        clone = self._clone()
        clone._limit = count
        return clone

    def offset(self: _QS, count: int | None) -> _QS:
        """Skip number of results."""
        clone = self._clone()
        clone._offset = count
        return clone

    # === EXECUTION METHODS ===

    def get(self, **kwargs: Any) -> Any:
        """Get exactly one matching object."""
        queryset = self.filter(**kwargs) if kwargs else self
        try:
            results = list(queryset[:2])
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to retrieve object: {e}") from e

        # Raised outside the try block: a lookup that legitimately matched
        # nothing is not a connection failure, and must not be reported as one.
        if not results:
            raise ObjectDoesNotExist(
                f"{self.model._meta.object_name} matching query does not exist.")
        if len(results) > 1:
            raise MultipleObjectsReturned(
                f"get() returned more than one {self.model._meta.object_name}")
        return results[0]

    def first(self) -> Any:
        """Return first object or None."""
        try:
            clone = self.limit(1)
            raw = clone._fetch_raw()
            return clone._record(raw[0]) if raw else None
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to get first object: {e}")

    def last(self) -> Any:
        """Return last object or None."""
        try:
            results = list(self)
            return results[-1] if results else None
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to get last object: {e}")

    def count(self) -> int:
        """Return total number of objects."""
        if self._cached_count is not None:
            return self._cached_count
        try:
            clone = self._clone()
            clone._limit = 0  # Convention to ask the backend for count
            clone._fetch_raw()
            self._cached_count = clone._cached_count
            # Set by _fetch_raw from the backend's answer.
            return cast(int, self._cached_count)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to count objects: {e}")

    def exists(self) -> bool:
        """Return True if QuerySet contains any results."""
        try:
            return bool(self.limit(1)._fetch_raw())
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to check existence: {e}")

    # === WRITE OPERATIONS ===

    def create(self, **kwargs: Any) -> Any:
        """Create new object with given parameters."""
        try:
            return self._backend.create(self.model, data=kwargs)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to create object: {e}")

    def update(self, **kwargs: Any) -> int:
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

    def delete(self) -> int:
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

    def bulk_create(self, objs: Iterable[Any], batch_size: int | None = None) -> Any:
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

    def in_bulk(self, id_list: Iterable[Any] | None = None,
                field_name: str = 'remote_id') -> dict[Any, Any]:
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
    def earliest(self, field_name: str | None = None) -> Any:
        """Return earliest object by given field."""
        field_name = field_name or self.model._meta.pk.name
        return self.order_by(field_name).first()

    def latest(self, field_name: str | None = None) -> Any:
        """Return latest object by given field."""
        field_name = field_name or self.model._meta.pk.name
        return self.order_by(f'-{field_name}').first()

    def none(self: _QS) -> _QS:
        """Return empty QuerySet."""
        clone = self._clone()
        clone._cached_raw = []
        clone._cached_count = 0
        return clone

    def json(self) -> list[dict[str, Any]]:
        """Return raw serialized data as list of dicts."""
        return list(self._fetch_raw())

        # === UNIMPLEMENTED METHODS (FOR FUTURE) ===

    def values(self: _QS, *fields: str) -> _QS:
        """Return QuerySet that returns dictionaries instead of model instances.

        If no fields are specified, all fields from the raw data are returned.
        """
        clone = self._clone()
        clone._values_fields = fields  # () means all fields, None means not in values mode
        return clone

    def values_list(self: _QS, *fields: str, flat: bool = False) -> _QS:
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

    def raw(self: _QS) -> _QS:
        """Modifier that ensures evaluation returns raw data (list of dicts)."""
        clone = self._clone()
        clone._raw_mode = True
        return clone

    def iterator(self, chunk_size: int | None = None) -> Iterator[Any]:
        """The results, read a page at a time as they are reached.

        For a list too long to hold: iterating the queryset itself fetches and
        keeps every record first. Nothing is cached here, so a second call asks
        again. ``chunk_size`` is how many records to ask for at a time, up to
        the most the service answers; its own page size if not given.
        """
        _check_chunk(chunk_size)
        if self._cached_raw is not None or not hasattr(self._backend, 'pages'):
            return iter(self)
        self._refuse_async_only()
        return self._stream(chunk_size)

    def _stream(self, chunk_size: int | None) -> Iterator[Any]:
        try:
            for page in self._backend.pages(
                    self.model, filters=self._conditions(), limit=self._limit,
                    offset=self._offset, ordering=self._ordering, size=chunk_size):
                yield from self._answered(page)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to iterate over queryset: {e}")

    # === INTERNAL METHODS ===

    def _clone(self: _QS) -> _QS:
        """Create exact copy of current queryset."""
        # Pass the stored backend, not the property, so cloning an unevaluated
        # queryset does not force a backend to be built.
        clone = self.__class__(self.model, self._backend_obj)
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

    def _conditions(self) -> dict[str, Any]:
        """The filters and the exclusions, as a backend takes them."""
        return {**self._filters,
                **{f'exclude__{key}': value for key, value in self._excludes.items()}}

    def _asking(self) -> dict[str, Any]:
        """What else a read is asked with; a subclass's."""
        return {}

    def _refuse_async_only(self) -> None:
        if getattr(self._backend, 'async_only', False):
            # Said here, before a catch-all would report a programming error
            # as a connection failure.
            raise AsyncOnly(
                f'{type(self._backend).__name__} is asynchronous: iterate this '
                f'queryset with `async for`, or await acount()/aget()/aexists(); '
                f'or use an HttpBackend')

    def _fetch_raw(self) -> list[dict[str, Any]]:
        """Fetch and cache raw results from backend."""
        if self._cached_raw is not None:
            return self._cached_raw
        self._refuse_async_only()

        try:
            data = self._backend.list(
                self.model,
                filters=self._conditions(),
                limit=self._limit,
                offset=self._offset,
                ordering=self._ordering,
                **self._asking()
            )

            self._cached_raw = data.get('results', [])
            self._cached_count = data.get('count', len(self._cached_raw))
            return self._cached_raw
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to execute query: {e}")

    # === PYTHON PROTOCOLS ===

    def _get_item_slicing(self: _QS, key: slice) -> _QS:
        """Handles queryset slicing (e.g., qs[1:5])."""
        clone = self._clone()
        start = key.start or 0
        clone._offset = start + (self._offset or 0)

        # Counted from this queryset's own start, and never past its end.
        ends = [end for end in (key.stop, self._limit) if end is not None]
        if ends:
            clone._limit = max(min(ends) - start, 0)
        if key.step is not None:
            raise NotImplementedError("Slicing step not supported")
        return clone

    def _get_item_index(self, key: int) -> Any:
        """Handles single index access (e.g., qs[3])."""
        # Handle negative index by calculating absolute position relative to count
        if key < 0:
            if self._cached_count is None:
                self.count()
            # Set by count() just above, if it was not already.
            total = cast(int, self._cached_count)
            if abs(key) > total:
                raise IndexError("Index out of range")
            key = total + key

        # Request single object from the API based on offset + index
        clone = self._clone()
        clone._offset = (clone._offset or 0) + key
        clone._limit = 1
        raw = clone._fetch_raw()

        if not raw:
            raise IndexError("Index out of range")
        return self._record(raw[0])

    def _materialise(self, item: dict[str, Any]) -> Any:
        """One raw record as this queryset answers it: raw, values, values_list or model."""
        if self._raw_mode:
            return item
        if self._values_fields is not None:
            return ({k: item.get(k) for k in self._values_fields}
                    if self._values_fields else item)
        if self._values_list_fields is not None:
            if self._values_list_flat:
                return item.get(self._values_list_fields[0])
            return tuple(item.get(f) for f in self._values_list_fields)
        return self.model(**item)

    # What a queryset that loads more beside its records overrides.

    def _record(self, item: dict[str, Any]) -> Any:
        """One raw record as a model."""
        return self.model(**item)

    def _answered(self, items: list[dict[str, Any]]) -> Iterator[Any]:
        """Raw records of one read, as this queryset answers them."""
        return map(self._materialise, items)

    async def _aanswered(self, items: list[dict[str, Any]]) -> AsyncIterator[Any]:
        """:meth:`_answered`, awaited."""
        for item in items:
            yield self._materialise(item)

    def __iter__(self) -> Iterator[Any]:
        """Make QuerySet iterable. Supports values() and values_list() modes."""
        try:
            yield from self._answered(self._fetch_raw())
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Failed to iterate over queryset: {e}")

    # === ASYNC: THE NAMES OF DJANGO'S ASYNC ORM ===
    #
    # Over a backend with an awaitable ``alist`` (AsyncHttpBackend). The query
    # is built the same way; only the fetch is awaited.

    async def _afetch_raw(self) -> list[dict[str, Any]]:
        if self._cached_raw is not None:
            return self._cached_raw
        alist = getattr(self._backend, 'alist', None)
        if alist is None:
            raise TypeError(
                f'{type(self._backend).__name__} is synchronous: iterate this '
                f'queryset without async, or use AsyncHttpBackend')
        data = await alist(self.model, filters=self._conditions(), limit=self._limit,
                           offset=self._offset, ordering=self._ordering,
                           **self._asking())
        self._cached_raw = data.get('results', [])
        self._cached_count = data.get('count', len(self._cached_raw))
        return self._cached_raw

    async def __aiter__(self) -> AsyncIterator[Any]:
        async for item in self._aanswered(await self._afetch_raw()):
            yield item

    async def aiterator(self, chunk_size: int | None = None) -> AsyncIterator[Any]:
        """:meth:`iterator`, awaited: ``async for x in qs.aiterator()``."""
        _check_chunk(chunk_size)
        apages = getattr(self._backend, 'apages', None)
        if self._cached_raw is not None or apages is None:
            async for item in self:
                yield item
            return
        async for page in apages(self.model, filters=self._conditions(), limit=self._limit,
                                 offset=self._offset, ordering=self._ordering,
                                 size=chunk_size):
            async for item in self._aanswered(page):
                yield item

    async def acount(self) -> int:
        if self._cached_count is not None:
            return self._cached_count
        clone = self._clone()
        clone._limit = 0
        await clone._afetch_raw()
        self._cached_count = clone._cached_count
        # Set by _afetch_raw from the backend's answer.
        return cast(int, self._cached_count)

    async def aget(self, **kwargs: Any) -> Any:
        queryset = self.filter(**kwargs) if kwargs else self
        results = [item async for item in queryset[:2]]
        if not results:
            raise ObjectDoesNotExist(
                f"{self.model._meta.object_name} matching query does not exist.")
        if len(results) > 1:
            raise MultipleObjectsReturned(
                f"get() returned more than one {self.model._meta.object_name}")
        return results[0]

    async def afirst(self) -> Any:
        raw = await self.limit(1)._afetch_raw()
        return await anext(self._aanswered(raw)) if raw else None

    async def aexists(self) -> bool:
        return bool(await self.limit(1)._afetch_raw())

    async def acreate(self, **kwargs: Any) -> Any:
        return await self._backend.acreate(self.model, data=kwargs)

    @overload
    def __getitem__(self: _QS, key: slice) -> _QS: ...

    @overload
    def __getitem__(self, key: int) -> Any: ...

    def __getitem__(self, key: int | slice) -> Any:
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

    def __len__(self) -> int:
        """Return the number of *fetched* elements, evaluating and caching once.

        Matches Django: ``len(qs)`` evaluates the queryset. It is deliberately
        not ``count()`` -- that would fire a second request every time, and
        would disagree with ``len(list(qs))`` whenever a limit is in play.
        Use ``.count()`` for the total reported by the remote service.
        """
        return len(self._fetch_raw())

    def __bool__(self) -> bool:
        """Return True if the QuerySet has results, evaluating and caching once.

        Use ``.exists()`` when you want the cheap limit-1 probe instead.
        """
        return bool(self._fetch_raw())

    # Repr is left as-is, it's clear and robust in its error handling
    def __repr__(self) -> str:
        try:
            data = list(self[: REPR_OUTPUT_SIZE + 1])
            if len(data) > REPR_OUTPUT_SIZE:
                data[-1] = "...(remaining elements truncated)..."
            return f"<{self.__class__.__name__} {data!r}>"
        except REMOTE_EXCEPTIONS as e:
            return f"<RemoteQuerySet: {self.model.__name__} [Error: {type(e).__name__}]>"
        except Exception as e:
            return (f"<RemoteQuerySet: {self.model.__name__} "
                    f"[filters: {self._filters}, limit: {self._limit}, "
                    f"offset: {self._offset}, ordering: {self._ordering}] "
                    f"(Error: {type(e).__name__})>")
