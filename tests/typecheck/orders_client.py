# Written by `remote export --client tests.typecheck.typed_contract:Orders`. Do not edit it: export it again.
# mypy: disable-error-code="assignment, override"
# ruff: noqa
# pyright: reportIncompatibleMethodOverride=false, reportIncompatibleVariableOverride=false
"""The typed client of orders v1: ``client(OrdersClient)``."""

from __future__ import annotations

import datetime
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from remote_framework.typed import TypedClient
from tests.typecheck.typed_contract import Orders

if TYPE_CHECKING:
    from typing_extensions import Self

    from remote_framework.typed import Query, Record, RelatedSource, TypedResource
    from tests.typecheck.typed_contract import Address, Line, Quote

    class OrderRecord(Orders.Order, Record):
        """A record of Order."""

        channel: Literal['web', 'store']

        @property
        def pk(self) -> int: ...

        def cancel(
            self,
            *,
            reason: str = ...,
            idempotency_key: str | None = ...,
        ) -> OrderRecord: ...

        async def acancel(
            self,
            *,
            reason: str = ...,
            idempotency_key: str | None = ...,
        ) -> OrderRecord: ...

        def quote(self, *, idempotency_key: str | None = ...) -> Quote: ...

        async def aquote(self, *, idempotency_key: str | None = ...) -> Quote: ...

    class OrderQuery(Query[OrderRecord]):
        """A query over Order."""

        def filter(
            self,
            *,
            channel: Literal['web', 'store'] = ...,
            channel__in: Collection[Literal['web', 'store']] = ...,
            placed__gte: datetime.datetime = ...,
            placed__lt: datetime.datetime = ...,
        ) -> Self: ...

        def exclude(
            self,
            *,
            channel: Literal['web', 'store'] = ...,
            channel__in: Collection[Literal['web', 'store']] = ...,
            placed__gte: datetime.datetime = ...,
            placed__lt: datetime.datetime = ...,
        ) -> Self: ...

        def get(
            self,
            *,
            pk: int = ...,
            id: int = ...,
            channel: Literal['web', 'store'] = ...,
            channel__in: Collection[Literal['web', 'store']] = ...,
            placed__gte: datetime.datetime = ...,
            placed__lt: datetime.datetime = ...,
        ) -> OrderRecord: ...

        async def aget(
            self,
            *,
            channel: Literal['web', 'store'] = ...,
            channel__in: Collection[Literal['web', 'store']] = ...,
            placed__gte: datetime.datetime = ...,
            placed__lt: datetime.datetime = ...,
        ) -> OrderRecord: ...

        def order_by(self, *fields: Literal['total', '-total']) -> Self: ...

        def with_related(self, *, lines__product: RelatedSource = ...) -> Self: ...

        def bulk_create(
            self,
            objs: Iterable[Orders.Order | Mapping[str, Any]],
            batch_size: int | None = ...,
            *,
            idempotency_key: str | None = ...,
        ) -> list[OrderRecord]: ...

        async def abulk_create(
            self,
            objs: Iterable[Orders.Order | Mapping[str, Any]],
            batch_size: int | None = ...,
            *,
            idempotency_key: str | None = ...,
        ) -> list[OrderRecord]: ...

    class OrderResource(TypedResource):
        """The operations of Order."""

        @property
        def objects(self) -> OrderQuery: ...

        def get(self, pk: int) -> OrderRecord: ...

        async def aget(self, pk: int) -> OrderRecord: ...

        def create(
            self,
            *,
            channel: Literal['web', 'store'],
            lines: Sequence[Line],
            shipping: Address | None = ...,
            tags: list[str] | tuple[str, ...] = ...,
            note: str | None = ...,
            idempotency_key: str | None = ...,
        ) -> OrderRecord: ...

        async def acreate(
            self,
            *,
            channel: Literal['web', 'store'],
            lines: Sequence[Line],
            shipping: Address | None = ...,
            tags: list[str] | tuple[str, ...] = ...,
            note: str | None = ...,
            idempotency_key: str | None = ...,
        ) -> OrderRecord: ...

        def cancel(
            self,
            pk: int,
            *,
            reason: str = ...,
            idempotency_key: str | None = ...,
        ) -> OrderRecord: ...

        async def acancel(
            self,
            pk: int,
            *,
            reason: str = ...,
            idempotency_key: str | None = ...,
        ) -> OrderRecord: ...

        def quote(self, pk: int, *, idempotency_key: str | None = ...) -> Quote: ...

        async def aquote(self, pk: int, *, idempotency_key: str | None = ...) -> Quote: ...

        def check(
            self,
            *,
            lines: Sequence[Line],
            idempotency_key: str | None = ...,
        ) -> Quote: ...

        async def acheck(
            self,
            *,
            lines: Sequence[Line],
            idempotency_key: str | None = ...,
        ) -> Quote: ...


class OrdersClient(TypedClient, service=Orders):
    """The client of orders v1, with its types."""

    if TYPE_CHECKING:
        Order: OrderResource
