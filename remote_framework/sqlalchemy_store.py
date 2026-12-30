"""A :class:`~remote_framework.handler.Store` over a SQLAlchemy table.

What lets a FastAPI or Flask service serve a contract from a real database
without Django::

    from remote_framework.asgi import asgi_app
    from remote_framework.sqlalchemy_store import SQLAlchemyStore

    store = SQLAlchemyStore(Catalog.Product, products_table, engine)
    app.mount('/api', asgi_app(Catalog, {'Product': store}, authenticate=signed()))

It is built on SQLAlchemy Core -- a ``Table`` and an ``Engine`` -- not the ORM:
the contract already says what a record is, and a mapped class would be a
second declaration of the same thing.

Its answers have to be the ORM's, because the conformance suite compares them
with a Django table's and with memory's:

- **Excluding keeps NULLs.** ``exclude(stock__gt=2)`` keeps a row whose stock
  is NULL, as Django writes it: ``NOT (stock > 2 AND stock IS NOT NULL)``.
- **Text lookups escape their wildcards.** ``contains('50%')`` matches the
  text ``50%``, not anything starting with ``50``.
- **Date-times always carry an offset.** A column without time zone stores UTC
  and is read back as UTC; the contract's wire form requires the offset.
- **A list lives in a JSON column, in wire form**, as ``DjangoStore`` keeps it.

Everything that can be checked against the table is checked when the store is
built, all at once, as ``serve()`` does against a model. Needs the
``sqlalchemy`` extra.

:class:`AsyncSQLAlchemyStore` is the same store over an ``AsyncEngine``, for a
service served on an event loop::

    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine('postgresql+asyncpg://...')
    store = AsyncSQLAlchemyStore(Catalog.Product, products_table, engine)

Both are one set of rules -- the checks, the conversions, every statement --
written once in :class:`_OnATable`; only how a statement reaches the database
differs, so the two cannot answer one query differently. The async one also
needs ``sqlalchemy[asyncio]`` (greenlet) and an async driver.
"""

from __future__ import annotations

import builtins
import datetime
import decimal
import uuid
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, cast

try:
    import sqlalchemy as sa
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.sqlalchemy_store needs SQLAlchemy, which is not installed. "
        "Install the sqlalchemy extra: pip install 'remote-framework[sqlalchemy]'"
    ) from error

from .columns import INTEGERS, answered, held, in_utc, not_held, too_many_digits
from .contract import _TYPE_NAMES, ResourceSpec, contract_of
from .effects import is_async
from .exceptions import ConfigurationError
from .handler import (
    AsyncStore,
    Conflict,
    InvalidInput,
    StillReferenced,
    Store,
    Write,
    from_json,
    take_steps,
    to_wire,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

    from .binding.rest import Condition, Query
    from .contract import FieldSpec, MessageSpec

#: The SQLAlchemy type classes that hold each contract type. Checked with
#: isinstance, so a dialect's subclass (postgresql.UUID) counts.
_COLUMN_TYPES: dict[type, tuple[type, ...]] = {
    bool: (sa.Boolean,),
    int: (sa.Integer,),
    float: (sa.Float,),
    decimal.Decimal: (sa.Numeric,),
    str: (sa.String,),
    datetime.date: (sa.Date,),
    datetime.datetime: (sa.DateTime,),
    uuid.UUID: (sa.Uuid,),
}

_UTC = datetime.timezone.utc

#: Where each database puts a null, ascending. Another one is told where.
_NULLS_LAST = frozenset({'postgresql', 'oracle'})
_NULLS_FIRST = frozenset({'sqlite', 'mysql', 'mariadb', 'mssql'})


class _OnATable:
    """What both stores are: the table's checks, the conversions and every statement.

    No method here touches a connection. Each store sends these statements
    its own way, blocking or awaited; keeping them here is what keeps the
    two stores' answers the same.
    """

    resource: ResourceSpec
    table: sa.Table
    _pk: sa.Column[Any]
    _dialect: str
    engine: Any

    def _on(self, resource: Any, table: sa.Table) -> None:
        if not isinstance(resource, ResourceSpec):
            resource = contract_of(resource)
        self.resource = resource
        self.table = table
        problems = _problems(resource, table)
        if problems:
            raise ConfigurationError(
                f'{resource.name} cannot be served from {table.name}: ' + '; '.join(problems))
        self._pk = table.c[resource.pk.name]

    # --- values in and out -------------------------------------------------

    def _out(self, row: sa.Row[Any]) -> dict[str, Any]:
        record: dict[str, Any] = {}
        held = row._mapping
        for spec in self.resource.fields:
            value = held[spec.name]
            if value is not None:
                if spec.stored_as_json:
                    value = from_json(spec, value)
                elif spec.type is datetime.datetime and value.tzinfo is None:
                    value = value.replace(tzinfo=_UTC)
                elif spec.type is decimal.Decimal and not isinstance(value, decimal.Decimal):
                    value = decimal.Decimal(str(value))
            record[spec.name] = value
        return record

    def _in(self, values: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, value in values.items():
            spec = self.resource.field(name)
            column = self.table.c[name]
            if value is not None and spec.stored_as_json:
                value = to_wire(spec, value)
            elif value is not None and spec.type is datetime.datetime:
                value = self._moment(column, value)
            out[name] = value
        return out

    @staticmethod
    def _moment(column: sa.Column[Any], value: datetime.datetime) -> datetime.datetime:
        """``value`` as ``column`` keeps it: in UTC, with its offset or without.

        A column without time zone holds UTC, by convention and here by rule:
        the offset is not stored, so it has to be known. One with a time zone
        gets it in UTC too, because SQLite and MySQL have no such column and
        drop the offset without a word: 12:00+02:00 was read back as 12:00Z.
        """
        value = in_utc(value)
        return value if getattr(column.type, 'timezone', False) else value.replace(tzinfo=None)

    # --- what a column holds ---------------------------------------------------

    def _type(self, column: sa.Column[Any]) -> Any:
        """The column's type in this database: of a ``with_variant``, the variant."""
        return column.type.dialect_impl(self.engine.dialect)

    def _between(self, column: sa.Column[Any]) -> tuple[int, int] | None:
        """The first and last integer ``column`` holds, or ``None`` when it is not known."""
        kind = self._type(column)
        if not isinstance(kind, sa.Integer):
            return None
        if self._dialect == 'sqlite':
            return INTEGERS[8]          # whatever the column is called
        if self._dialect != 'postgresql':
            return None
        return INTEGERS[8 if isinstance(kind, sa.BigInteger) else
                        2 if isinstance(kind, sa.SmallInteger) else 4]

    @property
    def _nul(self) -> bool:
        """Whether this database keeps U+0000 in a text."""
        return self._dialect != 'postgresql'

    def _is(self, column: sa.Column[Any], value: Any) -> sa.ColumnElement[bool]:
        """``column == value``, or false when no record can hold ``value``: the
        database would refuse the question."""
        if answered('exact', value, self._between(column), self._nul) is False:
            return sa.false()
        return column == value

    def _not_held(self, values: Mapping[str, Any]) -> dict[str, builtins.list[str]]:
        """What the columns could not hold of what a client sent, by field.

        Only what a client may write: a value the service sets is not the
        client's to correct, and a 400 would blame it.
        """
        refused: dict[str, builtins.list[str]] = {}
        for spec in self.resource.fields:
            value = values.get(spec.name)
            if value is not None and not spec.read_only:
                problems = self._problems_of(spec, value)
                if problems:
                    refused[spec.name] = problems
        return refused

    def _problems_of(self, spec: FieldSpec, value: Any) -> builtins.list[str]:
        kind = self._type(self.table.c[spec.name])
        if spec.stored_as_json:
            # JSON keeps U+0000 as an escape; JSONB, PostgreSQL's alone, does not.
            return not_held(to_wire(spec, value),
                            nul=self._nul or type(kind).__visit_name__ != 'JSONB')
        if isinstance(value, decimal.Decimal):
            precision = getattr(kind, 'precision', None)
            return ([] if precision is None else
                    too_many_digits(value, precision, getattr(kind, 'scale', None) or 0))
        return not_held(value, between=self._between(self.table.c[spec.name]),
                        longest=getattr(kind, 'length', None), nul=self._nul)

    # --- the query -------------------------------------------------------------

    def _condition(self, condition: Condition) -> sa.ColumnElement[bool]:
        column = self.table.c[condition.field]
        value = condition.value
        lookup = condition.lookup
        if lookup == 'isnull':
            null = column.is_(None) if value else column.is_not(None)
            return sa.not_(null) if condition.negated else null
        if self.resource.field(condition.field).type is datetime.datetime and value is not None:
            value = (tuple(self._moment(column, v) for v in value)
                     if lookup == 'in' else self._moment(column, value))
        between = self._between(column)
        if lookup == 'in':
            value = held(value, between, self._nul)
        every = answered(lookup, value, between, self._nul)
        clause: sa.ColumnElement[bool]
        if every is not None:
            clause = column.is_not(None) if every else sa.false()
        else:
            clause = {
                'exact': lambda: column == value,
                'in': lambda: column.in_(value),
                'gt': lambda: column > value,
                'gte': lambda: column >= value,
                'lt': lambda: column < value,
                'lte': lambda: column <= value,
                'contains': lambda: column.contains(value, autoescape=True),
                'icontains': lambda: column.icontains(value, autoescape=True),
                'startswith': lambda: column.startswith(value, autoescape=True),
                'endswith': lambda: column.endswith(value, autoescape=True),
            }[lookup]()
        if not condition.negated:
            return clause
        # The ORM's meaning of exclude, not SQL's three-valued NOT: a NULL
        # matches no comparison, so excluding one keeps the row.
        if column.nullable:
            return sa.not_(sa.and_(clause, column.is_not(None)))
        return sa.not_(clause)

    def _where(self, query: Query) -> builtins.list[sa.ColumnElement[bool]]:
        clauses = [self._condition(c) for c in query.conditions]
        for term in query.search:
            clauses.append(sa.false() if answered('icontains', term, None, self._nul) is False
                           else sa.or_(*[self.table.c[name].icontains(term, autoescape=True)
                                         for name in query.searched_fields]))
        return clauses

    # --- the statements ---------------------------------------------------------

    pages_by_cursor = True

    def _counted(self, query: Query) -> tuple[sa.Select[Any] | None, sa.Select[Any]]:
        """The count of ``query``, and its rows, unpaged; no count past a cursor."""
        where = self._where(query)
        order: list[sa.ColumnElement[Any]] = []
        for name in query.ordering:
            column = self.table.c[name.lstrip('-')]
            keys: list[sa.ColumnElement[Any]] = [column]
            if column.nullable and self._dialect not in _NULLS_LAST | _NULLS_FIRST:
                # Said rather than assumed: a page past a cursor has to know.
                keys.insert(0, sa.case((column.is_(None), 0), else_=1))
            order += [key.desc() if name.startswith('-') else key.asc() for key in keys]
        rows = sa.select(self.table).where(*where).order_by(*order)
        if query.after is not None:
            return None, rows.where(self._past(query))
        return sa.select(sa.func.count()).select_from(self.table).where(*where), rows

    def _past(self, query: Query) -> sa.ColumnElement[bool]:
        """The rows past ``query.after``: after it in the first column of the
        ordering, or level there and after it in the next, and so on."""
        past: sa.ColumnElement[bool] = sa.false()
        for name, value in reversed(list(zip(query.ordering, query.after or (), strict=True))):
            field, backwards = name.lstrip('-'), name.startswith('-')
            column = self.table.c[field]
            nulls_ahead = (self._dialect in _NULLS_LAST) is not backwards
            if value is None:
                past = sa.and_(column.is_(None), past)
                if not nulls_ahead:
                    past = sa.or_(column.is_not(None), past)
                continue
            # A parameter even for a boolean, which SQLAlchemy would write into
            # the SQL and refuse to compare with > there.
            value = sa.literal(self._in({field: value})[field], column.type)
            # Not `beyond or (level and past)`, which is the same rows: a range
            # on the first column is what lets an index start at the place.
            past = (sa.and_(column <= value, sa.or_(column < value, past)) if backwards
                    else sa.and_(column >= value, sa.or_(column > value, past)))
            if nulls_ahead and column.nullable:
                past = sa.or_(column.is_(None), past)
        return past

    def _one(self, pk: Any) -> sa.Select[Any]:
        return sa.select(self.table).where(self._is(self._pk, pk))

    def _inserted(self, values: Mapping[str, Any], result: sa.CursorResult[Any]) -> Any:
        # An INSERT always has an inserted_primary_key; SQLAlchemy types it Optional.
        return (values.get(self.resource.pk.name)
                or cast(Any, result.inserted_primary_key)[0])

    def _conditional(self, pk: Any, values: Mapping[str, Any],
                     expected: Mapping[str, Any] | None) -> sa.Update | sa.Select[Any]:
        """The write, and with ``expected`` only where the row still holds it.

        One ``UPDATE ... WHERE pk = ? AND col = ?``: atomic in every database,
        with no lock held between reading and writing. Lists and
        messages live in a JSON column, whose equality no portable SQL offers,
        so they are left out of the condition; the scalar fields around them
        are not.

        With no ``values`` it only asks whether the row is there and holds
        ``expected``. An update that named nothing but read-only fields has
        none left, and ``UPDATE ... SET WHERE`` is no SQL.
        """
        condition = [self._is(self._pk, pk)]
        if expected:
            scalars = {name: value for name, value in expected.items()
                       if not self.resource.field(name).stored_as_json}
            # `== None` is rendered as IS NULL by SQLAlchemy, which is what
            # a null read back has to match (`= NULL` is never true).
            condition += [self.table.c[name] == value
                          for name, value in self._in(scalars).items()]
        if not values:
            return sa.select(self._pk).where(*condition)
        return sa.update(self.table).where(*condition).values(**self._in(values))

    @staticmethod
    def _held(values: Mapping[str, Any], result: sa.CursorResult[Any]) -> bool:
        """Whether :meth:`_conditional` found its row: a SELECT has no portable rowcount."""
        return result.rowcount > 0 if values else result.first() is not None

    def _unique_together(self) -> builtins.list[tuple[str, ...]]:
        """The columns of each key, unique constraint and unique index of the table.

        Not those whose rule no query here can ask: an index over an expression
        or over some of the rows, and a column of JSON, which has no portable
        equality. Nor a constraint checked at the commit, which the writes of
        a batch may break on their way to it. What the database refuses for one
        of these goes on as its own error.
        """
        found: set[tuple[str, ...]] = {(self.resource.pk.name,)}
        for constraint in self.table.constraints:
            if (isinstance(constraint, (sa.PrimaryKeyConstraint, sa.UniqueConstraint))
                    and (constraint.initially or '').upper() != 'DEFERRED'):
                found.add(tuple(column.key for column in constraint.columns))
        for index in self.table.indexes:
            columns = [each for each in index.expressions if isinstance(each, sa.Column)]
            if (index.unique and len(columns) == len(index.expressions)
                    and index.dialect_kwargs.get(f'{self._dialect}_where') is None):
                found.add(tuple(column.key for column in columns))
        place = {column.key: at for at, column in enumerate(self.table.columns)}
        return sorted((names for names in found if names and not any(
            isinstance(self.table.c[name].type, sa.JSON) for name in names)),
            key=lambda names: [place[name] for name in names])

    def _uniques(self, values: Mapping[str, Any], pk: Any, besides: Iterable[Any] = (),
                 refused: Iterable[str] = ()
                 ) -> builtins.list[tuple[tuple[str, ...], sa.Select[Any]]]:
        """For each key or unique value ``values`` sets: a query that finds it taken.

        ``besides`` are keys whose records do not count, and ``refused`` the fields
        whose value is at fault already: what they are unique with is not asked.
        """
        asked: builtins.list[tuple[tuple[str, ...], sa.Select[Any]]] = []
        besides = held(builtins.list(besides), self._between(self._pk), self._nul)
        refused, before = frozenset(refused), self.table.alias()
        for names in self._unique_together():
            given = [name for name in names if name in values]
            # A null equals no other. Nor is there anything to compare on a
            # create that leaves a column out: it is null, or the database's
            # default, which only the database knows.
            if (not given or not refused.isdisjoint(names)
                    or any(values[name] is None for name in given)
                    or (pk is None and len(given) < len(names))):
                continue
            sent = self._in({name: values[name] for name in given})
            taken = sa.select(sa.literal(1)).select_from(self.table).where(*(
                self._is(self.table.c[name], sent[name]) if name in sent else
                # What the update leaves as it was, read from the record itself.
                self.table.c[name] == sa.select(before.c[name]).where(
                    self._is(before.c[self._pk.key], pk)).scalar_subquery()
                for name in names))
            if pk is not None:
                taken = taken.where(self._pk != pk)
            if besides:
                taken = taken.where(self._pk.not_in(besides))
            asked.append((names, taken))
        return asked

    def _say_taken(self, names: tuple[str, ...],
                   refused: dict[str, builtins.list[str]]) -> None:
        """Add to ``refused`` that another record holds the values of ``names``."""
        # By the contract's names: the caller knows no other column.
        known = [spec.name for spec in self.resource.fields if spec.name in names]
        refused.setdefault(names[0] if len(names) == 1 else 'non_field_errors', []).append(
            f'a record with this {" and ".join(known)} already exists')

    @staticmethod
    def _failed(writes: builtins.list[Write], done: builtins.list[Any]
                ) -> tuple[Write, builtins.list[Any]] | None:
        """The write of a batch the database refused, and the keys the batch had
        updated or deleted by then; ``None`` if it was refused at the commit.

        Those records are as they were once it is rolled back, and may hold again
        what the batch had made them let go of. Whether one of them was in the
        way was asked inside the transaction.
        """
        if len(done) == len(writes):
            return None
        return writes[len(done)], [write.pk for write in writes[:len(done)]
                                   if write.kind != 'create']

    def _targets(self, values: Mapping[str, Any]
                 ) -> builtins.list[tuple[str, sa.Select[Any], builtins.list[str]]]:
        """For each foreign key a client sets: a query that finds the record it names,
        and what to say when there is none.

        PostgreSQL refuses the write, and SQLite, unless it is told to look,
        stores a key that leads nowhere.
        """
        asked = []
        for spec in self.resource.fields:
            value = values.get(spec.name)
            if value is None or spec.read_only or spec.stored_as_json:
                continue
            for key in self.table.c[spec.name].foreign_keys:
                if key.constraint is not None and len(key.constraint.elements) > 1:
                    continue            # one of several columns names nothing by itself
                try:
                    target = key.column
                except sa.exc.InvalidRequestError:
                    continue            # its table is not in this MetaData: not known here
                asked.append((spec.name, sa.select(sa.literal(1)).select_from(
                    target.table).where(self._is(target, value)),
                    [f"no {spec.ref or target.table.name} has the key {value}"]))
        return asked

    def _of(self, pks: builtins.list[Any]) -> sa.Select[Any]:
        return sa.select(self.table).where(
            self._pk.in_(held(pks, self._between(self._pk), self._nul)))

    def _in_order(self, writes: builtins.list[Write], done: builtins.list[Any],
                  rows: Iterable[sa.Row[Any]]) -> builtins.list[Any]:
        """The answer of ``write_many``: the record of each key written, as it is now."""
        name = self.resource.pk.name
        records = {record[name]: record for record in map(self._out, rows)}
        return [records.get(pk) if write.kind != 'delete' and pk is not None else pk
                for write, pk in zip(writes, done, strict=True)]

    def _gone(self, write: Write) -> Conflict:
        return Conflict(f'{self.resource.name} {write.pk} was deleted or changed since it '
                        f'was read')

    def _removal(self, pk: Any) -> sa.Delete:
        return sa.delete(self.table).where(self._is(self._pk, pk))

    def _referenced(self, pk: Any) -> StillReferenced:
        return StillReferenced(f'{self.resource.name} {pk} was not deleted: other records '
                               f'point at it')

    def _changed(self, pk: Any) -> Conflict:
        return Conflict(f'{self.resource.name} {pk} changed since it was read')

    def _not_awaited(self, step: Any, outcome: Any) -> None:
        """A step that handed back something to await, where nothing awaits it."""
        if hasattr(outcome, '__await__'):
            close = getattr(outcome, 'close', None)
            if close is not None:
                close()     # never awaited: no "coroutine was never awaited" later
            raise ConfigurationError(
                f'{self.resource.name}: a step given to with_the_write() returned something '
                f'to await, and {type(self).__name__} runs it on a plain connection, so it '
                f'would never run and the record would be stored without it. Make it a plain '
                f'function, or an `async def` served by AsyncSQLAlchemyStore')


class SQLAlchemyStore(_OnATable, Store):
    """Records of ``resource`` in ``table``, through ``engine``.

    ``resource`` is a :class:`~remote_framework.contract.Resource` or its
    spec. Each contract field is the column of the same name.
    """

    def __init__(self, resource: Any, table: sa.Table, engine: sa.Engine) -> None:
        if not isinstance(engine, sa.Engine):
            # An AsyncEngine has no execute that returns rows: refused here,
            # not as an AttributeError on the first request.
            hint = (' Over an AsyncEngine, use AsyncSQLAlchemyStore.'
                    if hasattr(engine, 'sync_engine') else '')
            raise ConfigurationError(
                f'SQLAlchemyStore needs an Engine (sqlalchemy.create_engine), and was given '
                f'{type(engine).__name__}.{hint}')
        self._on(resource, table)
        self.engine = engine
        self._dialect = engine.dialect.name

    def ready(self) -> bool:
        """Whether the database answers, and has the table: ``GET /_ready``."""
        with self.engine.connect() as connection:
            connection.execute(sa.select(sa.literal(1)).select_from(self.table).limit(1))
        return True

    def list(self, query: Query, limit: int,
             offset: int) -> tuple[builtins.list[dict[str, Any]], int | None]:
        count_of, rows_of = self._counted(query)
        with self.engine.connect() as connection:
            count = (None if count_of is None
                     else connection.execute(count_of).scalar_one())
            if limit == 0:
                return [], count
            rows = connection.execute(rows_of.limit(limit).offset(offset)).all()
        return [self._out(row) for row in rows], count

    # --- one record ----------------------------------------------------------------

    def get(self, pk: Any) -> dict[str, Any] | None:
        with self.engine.connect() as connection:
            return self._read(connection, pk)

    def _read(self, connection: sa.Connection, pk: Any) -> dict[str, Any] | None:
        row = connection.execute(self._one(pk)).first()
        return None if row is None else self._out(row)

    #: What :func:`~remote_framework.handler.with_the_write` asks is run in
    #: the same transaction as the row: an outbox's event is written with
    #: the record or not at all.
    runs_steps_with_the_write = True

    def _run_steps(self, steps: builtins.list[Callable[[Any, Any], Any]],
                   connection: sa.Connection, record: dict[str, Any] | None) -> None:
        for step in steps:
            self._not_awaited(step, step(record, connection))

    def create(self, values: dict[str, Any]) -> dict[str, Any]:
        try:
            with self.engine.begin() as connection:
                pk = self._insert(connection, values, take_steps())
        except sa.exc.IntegrityError as error:
            self._refuse_taken(error, values)
            raise
        # The row was inserted just above.
        return cast('dict[str, Any]', self.get(pk))

    def _insert(self, connection: sa.Connection, values: dict[str, Any],
                steps: builtins.list[Callable[[Any, Any], Any]]) -> Any:
        result = connection.execute(sa.insert(self.table).values(**self._in(values)))
        pk = self._inserted(values, result)
        if steps:
            self._run_steps(steps, connection, self._read(connection, pk))
        return pk

    def update(self, pk: Any, values: dict[str, Any],
               expected: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """The write, and with ``expected`` only where the row still holds it."""
        try:
            with self.engine.begin() as connection:
                written = self._set(connection, pk, values, expected, take_steps())
        except sa.exc.IntegrityError as error:
            self._refuse_taken(error, values, pk)
            raise
        if not written:
            if expected and self.get(pk) is not None:
                raise self._changed(pk)
            return None
        return self.get(pk)

    def _set(self, connection: sa.Connection, pk: Any, values: dict[str, Any],
             expected: dict[str, Any] | None,
             steps: builtins.list[Callable[[Any, Any], Any]]) -> bool:
        written = self._held(values, connection.execute(
            self._conditional(pk, values, expected)))
        if steps and written:
            self._run_steps(steps, connection, self._read(connection, pk))
        return written

    def delete(self, pk: Any) -> bool:
        with self.engine.begin() as connection:
            return self._remove(connection, pk, take_steps())

    def _remove(self, connection: sa.Connection, pk: Any,
                steps: builtins.list[Callable[[Any, Any], Any]]) -> bool:
        # As it was, for the steps: after the DELETE there is no row to read.
        record = self._read(connection, pk) if steps else None
        try:
            deleted = connection.execute(self._removal(pk)).rowcount > 0
        except sa.exc.IntegrityError as error:
            raise self._referenced(pk) from error
        if steps and deleted:
            self._run_steps(steps, connection, record)
        return deleted

    # --- several records -----------------------------------------------------------

    def get_many(self, pks: builtins.list[Any]) -> builtins.list[dict[str, Any]]:
        with self.engine.connect() as connection:
            return [self._out(row) for row in connection.execute(self._of(pks))]

    def write_many(self, writes: builtins.list[Write]) -> builtins.list[Any]:
        done: builtins.list[Any] = []
        try:
            with self.engine.begin() as connection:
                for write in writes:
                    with write.named():
                        done.append(self._write(connection, write))
                keys = [pk for pk, write in zip(done, writes, strict=True)
                        if pk is not None and write.kind != 'delete']
                return self._in_order(writes, done,
                                      connection.execute(self._of(keys)).all() if keys else ())
        except sa.exc.IntegrityError as error:
            failed = self._failed(writes, done)
            if failed is not None:
                write, besides = failed
                with write.named():
                    self._refuse_taken(error, write.values, write.pk, besides)
            raise

    def _write(self, connection: sa.Connection, write: Write) -> Any:
        """The key written, ``True`` for a delete, or ``None`` when no row has it."""
        if write.kind != 'delete':
            taken = self._taken(connection, write.values, write.pk)
            if taken:
                raise InvalidInput(taken)
        if write.kind == 'create':
            return self._insert(connection, write.values, write.steps)
        done = (self._remove(connection, write.pk, write.steps) if write.kind == 'delete' else
                self._set(connection, write.pk, write.values, write.expected, write.steps))
        if not done:
            if write.expected is not None:
                raise self._gone(write)
            return None
        return True if write.kind == 'delete' else write.pk

    def check(self, values: dict[str, Any],
              pk: Any = None) -> dict[str, builtins.list[str]]:
        """A value its column cannot hold, a key or a unique value already taken, a
        foreign key to no record: a 400, asked first."""
        with self.engine.connect() as connection:
            return self._taken(connection, values, pk)

    def _taken(self, connection: sa.Connection, values: Mapping[str, Any],
               pk: Any) -> dict[str, builtins.list[str]]:
        refused = self._not_held(values)
        asked = {name: value for name, value in values.items() if name not in refused}
        for names, taken in self._uniques(asked, pk, refused=refused):
            if connection.execute(taken).first() is not None:
                self._say_taken(names, refused)
        for name, target, message in self._targets(asked):
            if connection.execute(target).first() is None:
                refused.setdefault(name, message)
        return refused

    def _refuse_taken(self, error: sa.exc.IntegrityError, values: Mapping[str, Any],
                      pk: Any = None, besides: Iterable[Any] = ()) -> None:
        """:class:`InvalidInput` if ``error`` is of a value another record took meanwhile.

        Two requests at once both pass :meth:`check`, and the database refuses the
        second. Which rule it broke is asked again and not read from the error,
        which each driver words its own way. If nothing is taken, this returns:
        the error is of another rule, and not the client's to correct.

        Asked once the write is rolled back, on a connection of its own:
        PostgreSQL answers nothing more in a transaction where a statement
        failed, and under REPEATABLE READ one does not see the record that won.
        """
        refused: dict[str, builtins.list[str]] = {}
        with self.engine.connect() as connection:
            for names, taken in self._uniques(values, pk, besides):
                if connection.execute(taken).first() is not None:
                    self._say_taken(names, refused)
        if refused:
            raise InvalidInput(refused) from error


class AsyncSQLAlchemyStore(_OnATable, AsyncStore):
    """Records of ``resource`` in ``table``, through an ``AsyncEngine``.

    The :class:`SQLAlchemyStore`, awaited: the same checks when it is built,
    the same statements, the same answers. Each method is a coroutine, so
    ``asgi_app()`` and ``contract_router()`` await it on the loop instead of
    sending the request to a thread; a door without a loop refuses
    to start with it.

    A step given to :func:`~remote_framework.handler.with_the_write` runs
    inside the write's transaction, as with the blocking store: an ``async
    def`` step gets the ``AsyncConnection`` and is awaited; a plain one gets
    a plain ``Connection`` on the same transaction, through ``run_sync``, so
    a step written for :class:`SQLAlchemyStore` runs here unchanged.

    The engine's pool is bound to the event loop that first used it, as any
    async driver's is: build the engine and the store on the loop that
    serves them (in the app's lifespan, or at import if the server starts
    the loop after it), not on one loop and serve from another.
    """

    #: As :attr:`SQLAlchemyStore.runs_steps_with_the_write`.
    runs_steps_with_the_write = True

    def __init__(self, resource: Any, table: sa.Table, engine: AsyncEngine) -> None:
        try:
            from sqlalchemy.ext.asyncio import AsyncEngine
        except ImportError as error:  # pragma: no cover - depends on the extras
            raise ImportError(
                'AsyncSQLAlchemyStore needs SQLAlchemy\'s asyncio support, which needs '
                'greenlet, and it is not installed. Install it with your async driver: '
                "pip install 'sqlalchemy[asyncio]' asyncpg (or aiosqlite, aiomysql...)"
            ) from error
        if not isinstance(engine, AsyncEngine):
            hint = (' Over an Engine, use SQLAlchemyStore.'
                    if isinstance(engine, sa.Engine) else '')
            raise ConfigurationError(
                f'AsyncSQLAlchemyStore needs an AsyncEngine '
                f'(sqlalchemy.ext.asyncio.create_async_engine), and was given '
                f'{type(engine).__name__}.{hint}')
        self._on(resource, table)
        self.engine = engine
        self._dialect = engine.dialect.name

    async def ready(self) -> bool:
        """As :meth:`SQLAlchemyStore.ready`, awaited."""
        async with self.engine.connect() as connection:
            await connection.execute(
                sa.select(sa.literal(1)).select_from(self.table).limit(1))
        return True

    async def list(self, query: Query, limit: int,  # type: ignore[override]  # the async form
                   offset: int) -> tuple[builtins.list[dict[str, Any]], int | None]:
        count_of, rows_of = self._counted(query)
        async with self.engine.connect() as connection:
            count = (None if count_of is None
                     else (await connection.execute(count_of)).scalar_one())
            if limit == 0:
                return [], count
            rows = (await connection.execute(rows_of.limit(limit).offset(offset))).all()
        return [self._out(row) for row in rows], count

    # --- one record ----------------------------------------------------------------

    async def get(self, pk: Any) -> dict[str, Any] | None:  # type: ignore[override]  # async form
        async with self.engine.connect() as connection:
            return await self._read(connection, pk)

    async def _read(self, connection: AsyncConnection, pk: Any) -> dict[str, Any] | None:
        row = (await connection.execute(self._one(pk))).first()
        return None if row is None else self._out(row)

    async def _run_steps(self, steps: builtins.list[Callable[[Any, Any], Any]],
                         connection: AsyncConnection, record: dict[str, Any] | None) -> None:
        for step in steps:
            if is_async(step):
                await step(record, connection)
            else:
                def plain(sync: sa.Connection, step: Callable[[Any, Any], Any] = step) -> None:
                    self._not_awaited(step, step(record, sync))
                await connection.run_sync(plain)

    async def create(self, values: dict[str, Any]  # type: ignore[override]  # the async form
                     ) -> dict[str, Any]:
        try:
            async with self.engine.begin() as connection:
                pk = await self._insert(connection, values, take_steps())
        except sa.exc.IntegrityError as error:
            await self._refuse_taken(error, values)
            raise
        # The row was inserted just above.
        return cast('dict[str, Any]', await self.get(pk))

    async def _insert(self, connection: AsyncConnection, values: dict[str, Any],
                      steps: builtins.list[Callable[[Any, Any], Any]]) -> Any:
        result = await connection.execute(sa.insert(self.table).values(**self._in(values)))
        pk = self._inserted(values, result)
        if steps:
            await self._run_steps(steps, connection, await self._read(connection, pk))
        return pk

    async def update(self, pk: Any, values: dict[str, Any],  # type: ignore[override]  # async
                     expected: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """As :meth:`SQLAlchemyStore.update`: one conditional ``UPDATE``."""
        try:
            async with self.engine.begin() as connection:
                written = await self._set(connection, pk, values, expected, take_steps())
        except sa.exc.IntegrityError as error:
            await self._refuse_taken(error, values, pk)
            raise
        if not written:
            if expected and await self.get(pk) is not None:
                raise self._changed(pk)
            return None
        return await self.get(pk)

    async def _set(self, connection: AsyncConnection, pk: Any, values: dict[str, Any],
                   expected: dict[str, Any] | None,
                   steps: builtins.list[Callable[[Any, Any], Any]]) -> bool:
        written = self._held(values, await connection.execute(
            self._conditional(pk, values, expected)))
        if steps and written:
            await self._run_steps(steps, connection, await self._read(connection, pk))
        return written

    async def delete(self, pk: Any) -> bool:  # type: ignore[override]  # the async form
        async with self.engine.begin() as connection:
            return await self._remove(connection, pk, take_steps())

    async def _remove(self, connection: AsyncConnection, pk: Any,
                      steps: builtins.list[Callable[[Any, Any], Any]]) -> bool:
        # As it was, for the steps: after the DELETE there is no row to read.
        record = await self._read(connection, pk) if steps else None
        try:
            deleted = (await connection.execute(self._removal(pk))).rowcount > 0
        except sa.exc.IntegrityError as error:
            raise self._referenced(pk) from error
        if steps and deleted:
            await self._run_steps(steps, connection, record)
        return deleted

    # --- several records -----------------------------------------------------------

    async def get_many(self, pks: builtins.list[Any]  # type: ignore[override]  # async form
                       ) -> builtins.list[dict[str, Any]]:
        async with self.engine.connect() as connection:
            return [self._out(row) for row in await connection.execute(self._of(pks))]

    async def write_many(self, writes: builtins.list[Write]  # type: ignore[override]  # async
                         ) -> builtins.list[Any]:
        done: builtins.list[Any] = []
        try:
            async with self.engine.begin() as connection:
                for write in writes:
                    with write.named():
                        done.append(await self._write(connection, write))
                keys = [pk for pk, write in zip(done, writes, strict=True)
                        if pk is not None and write.kind != 'delete']
                return self._in_order(
                    writes, done,
                    (await connection.execute(self._of(keys))).all() if keys else ())
        except sa.exc.IntegrityError as error:
            failed = self._failed(writes, done)
            if failed is not None:
                write, besides = failed
                with write.named():
                    await self._refuse_taken(error, write.values, write.pk, besides)
            raise

    async def _write(self, connection: AsyncConnection, write: Write) -> Any:
        """As :meth:`SQLAlchemyStore._write`."""
        if write.kind != 'delete':
            taken = await self._taken(connection, write.values, write.pk)
            if taken:
                raise InvalidInput(taken)
        if write.kind == 'create':
            return await self._insert(connection, write.values, write.steps)
        done = (await self._remove(connection, write.pk, write.steps)
                if write.kind == 'delete' else
                await self._set(connection, write.pk, write.values, write.expected,
                                write.steps))
        if not done:
            if write.expected is not None:
                raise self._gone(write)
            return None
        return True if write.kind == 'delete' else write.pk

    async def check(self, values: dict[str, Any],  # type: ignore[override]  # the async form
                    pk: Any = None) -> dict[str, builtins.list[str]]:
        """As :meth:`SQLAlchemyStore.check`, awaited."""
        async with self.engine.connect() as connection:
            return await self._taken(connection, values, pk)

    async def _taken(self, connection: AsyncConnection, values: Mapping[str, Any],
                     pk: Any) -> dict[str, builtins.list[str]]:
        refused = self._not_held(values)
        asked = {name: value for name, value in values.items() if name not in refused}
        for names, taken in self._uniques(asked, pk, refused=refused):
            if (await connection.execute(taken)).first() is not None:
                self._say_taken(names, refused)
        for name, target, message in self._targets(asked):
            if (await connection.execute(target)).first() is None:
                refused.setdefault(name, message)
        return refused

    async def _refuse_taken(self, error: sa.exc.IntegrityError, values: Mapping[str, Any],
                            pk: Any = None, besides: Iterable[Any] = ()) -> None:
        """As :meth:`SQLAlchemyStore._refuse_taken`, awaited."""
        refused: dict[str, builtins.list[str]] = {}
        async with self.engine.connect() as connection:
            for names, taken in self._uniques(values, pk, besides):
                if (await connection.execute(taken)).first() is not None:
                    self._say_taken(names, refused)
        if refused:
            raise InvalidInput(refused) from error


def table_for(resource: Any, metadata: sa.MetaData, name: str | None = None, *,
              types: Mapping[str, Any] | None = None,
              unique: Iterable[str] = (), index: bool = True) -> sa.Table:
    """The table a contract's resource is served from, declared from the contract.

    ::

        metadata = sa.MetaData()
        products = table_for(Catalog.Product, metadata)
        metadata.create_all(engine)       # or Alembic, from the same metadata

    One column per field, of the type the store checks for: text with the
    field's ``max_length`` (unbounded without one), ``Numeric`` for a decimal,
    a time-zone-aware ``DateTime``, ``Uuid``, and ``JSON`` for a list or a
    message. NULL only where the contract allows it. The key is the primary
    key; an integer one the server assigns autoincrements, and a UUID one
    gets ``uuid4``.

    What the contract does not say is said here: ``types`` sets a column's
    type (``{'total': sa.Numeric(12, 2)}``: a decimal's digits, which MySQL
    needs and the contract does not state); ``unique`` names the columns that
    take one value each; ``index`` indexes every field a client may filter or
    order by. The name defaults to the resource's, in lower case, plural, as
    its URL. The table is checked as any table given to a store is, so a type
    in ``types`` that cannot hold the field fails here.
    """
    if not isinstance(resource, ResourceSpec):
        resource = contract_of(resource)
    types = dict(types or {})
    unique = set(unique)
    unknown = sorted((set(types) | unique) - {spec.name for spec in resource.fields})
    if unknown:
        raise ConfigurationError(f'{resource.name} has no field {", ".join(unknown)}')
    columns = []
    for spec in resource.fields:
        options: dict[str, Any] = {'nullable': spec.nullable and not spec.pk}
        if spec.pk:
            options['primary_key'] = True
            server_assigns = spec.read_only is not False
            if spec.type is int:
                options['autoincrement'] = server_assigns
            elif spec.type is uuid.UUID and server_assigns:
                options['default'] = uuid.uuid4
        elif spec.name in unique:
            options['unique'] = True
        elif index and not spec.stored_as_json and (spec.lookups or spec.orderable):
            options['index'] = True
        columns.append(sa.Column(spec.name, types.get(spec.name) or _column_type(spec),
                                 **options))
    table = sa.Table(name or _table_name(resource), metadata, *columns)
    problems = _problems(resource, table)
    if problems:
        metadata.remove(table)
        raise ConfigurationError(f'{resource.name}: ' + '; '.join(problems))
    return table


def _column_type(spec: Any) -> Any:
    if spec.stored_as_json:
        return sa.JSON()
    if spec.type is str:
        longest = spec.max_length or max((len(str(c)) for c in spec.choices), default=0)
        return sa.String(longest) if longest else sa.Text()
    if spec.type is datetime.datetime:
        # Aware, so the offset the wire form needs is the database's to keep.
        return sa.DateTime(timezone=True)
    return {bool: sa.Boolean, int: sa.Integer, float: sa.Float, decimal.Decimal: sa.Numeric,
            datetime.date: sa.Date, uuid.UUID: sa.Uuid}[spec.type]()


def _table_name(resource: ResourceSpec) -> str:
    # What the URL already calls the collection (openapi.collection_path).
    return resource.path.replace('-', '_')


def _problems(resource: ResourceSpec, table: sa.Table) -> list[str]:
    """What the table could not honour of the contract, as sentences."""
    problems: list[str] = []
    for spec in resource.fields:
        where = f'{resource.name}.{spec.name}'
        if spec.name not in table.c:
            problems.append(f'{where}: {table.name} has no column {spec.name}')
            continue
        column = table.c[spec.name]
        if spec.stored_as_json:
            if not isinstance(column.type, sa.JSON):
                # Stored as JSON and not a list: it holds a message.
                held = 'list' if spec.many else cast('MessageSpec', spec.message).name
                problems.append(f'{where}: a {held} '
                                f'is stored in a JSON column, and {spec.name} is '
                                f'{column.type!r}')
            elif column.nullable and not spec.nullable and not column.primary_key:
                problems.append(f'{where}: the column admits NULL and the contract says it '
                                f'is never null, so a row holding one could never be sent')
            continue
        if not isinstance(column.type, _COLUMN_TYPES[spec.type]):
            problems.append(f'{where}: the contract says {_TYPE_NAMES[spec.type]}, and the '
                            f'column is {column.type!r}')
            continue
        if column.nullable and not spec.nullable and not column.primary_key:
            problems.append(f'{where}: the column admits NULL and the contract says it is '
                            f'never null, so a row holding one could never be sent')
        length = getattr(column.type, 'length', None)
        if spec.max_length is not None and spec.type is str and (
                length is None or length > spec.max_length):
            problems.append(f'{where}: the column holds {length or "any number of"} '
                            f'characters and the contract says at most {spec.max_length}')
        if spec.pk and not column.primary_key and not column.unique:
            problems.append(f'{where}: it identifies records, and the column is not unique')
        if spec.pk and spec.read_only and not (
                column.autoincrement in (True, 'auto') and spec.type is int
                or column.default is not None or column.server_default is not None):
            problems.append(f'{where}: the contract says the server assigns it, and the '
                            f'column neither autoincrements nor has a default')
    return problems


__all__ = ['AsyncSQLAlchemyStore', 'InvalidInput', 'SQLAlchemyStore', 'table_for']
