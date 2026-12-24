"""What a typed client is made of.

``client(Catalog)`` answers any resource, action and filter by name, so a type
checker sees nothing: a mistyped field, action or filter is found when it runs.
``remote export --client`` writes a module that says it all, with one class per
resource built on the ones here, and ``client(CatalogClient)`` is the same client
with those types::

    from remote_framework.client import client
    from shop_client import CatalogClient

    catalog = client(CatalogClient)
    catalog.Product.reserve(7, quantity="two")     # refused by the type checker

Only :class:`TypedClient` exists when the program runs. The rest is read by type
checkers alone, and does not say how anything works: that is
:mod:`remote_framework.client`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Iterator
    from typing import Generic, TypeAlias, TypeVar, overload

    from typing_extensions import Self

    from .client import ContractQuerySet, ResourceClient
    from .contract import ResourceSpec, ServiceSpec
    from .remote_model import RemoteModel

    R = TypeVar('R', covariant=True)

    class TypedClient:
        """A service's client whose resources a generated subclass declares."""

        spec: ServiceSpec
        backend: Any

        def __init_subclass__(cls, *, service: type) -> None: ...

        def ping(self) -> Any: ...

        async def aping(self) -> Any: ...

    class Record:
        """What a record read through the client can do besides holding its fields."""

        #: What ``with_related()`` read with it, by the name it was asked under.
        related: dict[str, Any]

        @property
        def changed_fields(self) -> tuple[str, ...]: ...

        def save(self, idempotency_key: str | None = None,
                 if_unchanged: bool | Iterable[str] = False) -> None: ...

        async def asave(self, idempotency_key: str | None = None,
                        if_unchanged: bool | Iterable[str] = False) -> None: ...

        def refresh(self) -> None: ...

        async def arefresh(self) -> None: ...

    class DeletableRecord(Record):
        """A :class:`Record` of a resource that allows ``delete``."""

        def delete(self) -> None: ...

        async def adelete(self) -> None: ...

    class Query(Generic[R]):
        """A queryset of ``R``, without what depends on the contract: the filters,
        the orderings and the search, which a generated subclass adds."""

        def all(self) -> Self: ...

        def none(self) -> Self: ...

        def fresh(self) -> Self: ...

        def limit(self, count: int | None) -> Self: ...

        def offset(self, count: int | None) -> Self: ...

        def first(self) -> R | None: ...

        def last(self) -> R | None: ...

        def count(self) -> int: ...

        def exists(self) -> bool: ...

        def iterator(self, chunk_size: int | None = None) -> Iterator[R]: ...

        def aiterator(self, chunk_size: int | None = None) -> AsyncIterator[R]: ...

        def json(self) -> list[dict[str, Any]]: ...

        # What they hold depends on the names given: dicts, tuples or values.
        def values(self, *fields: str) -> Any: ...

        def values_list(self, *fields: str, flat: bool = False) -> Any: ...

        async def afirst(self) -> R | None: ...

        async def acount(self) -> int: ...

        async def aexists(self) -> bool: ...

        def __iter__(self) -> Iterator[R]: ...

        def __aiter__(self) -> AsyncIterator[R]: ...

        def __len__(self) -> int: ...

        def __bool__(self) -> bool: ...

        @overload
        def __getitem__(self, key: slice) -> Self: ...

        @overload
        def __getitem__(self, key: int) -> R: ...

        def __getitem__(self, key: int | slice) -> Any: ...

    class TypedResource:
        """One resource of a typed client; its operations are the subclass's."""

        resource: ResourceSpec

    #: What ``with_related()`` takes for a reference: a resource of a client,
    #: typed or not, a queryset of it, or a ``RemoteModel``.
    RelatedSource: TypeAlias = (TypedResource | Query[Any] | ResourceClient | ContractQuerySet
                                | type[RemoteModel])

else:
    from .client import ServiceClient
    from .contract import ServiceSpec, contract_of

    class TypedClient(ServiceClient):
        """A service's client with its types, as ``remote export --client`` writes it.

        Pass the class wherever the service's own is taken to make a client:
        ``client(CatalogClient)``, ``fake(Catalog).client(CatalogClient)``, and
        ``remote_client(CatalogClient)`` in FastAPI and Flask.
        """

        def __init_subclass__(cls, *, service: type, **kwargs: Any) -> None:
            super().__init_subclass__(**kwargs)
            spec = contract_of(service)
            if not isinstance(spec, ServiceSpec):
                raise TypeError(f'{cls.__name__}: service= takes the class decorated with '
                                f'@service, not {service!r}')
            # Read by contract_of(), so the class stands for its service.
            cls.__remote_contract__ = spec
            cls.__remote_declaration__ = service


__all__ = ['TypedClient']
