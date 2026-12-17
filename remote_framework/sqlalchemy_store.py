"""A :class:`~remote_framework.handler.Store` over a SQLAlchemy table.

What lets a FastAPI or Flask service serve a contract from a real database
without Django (task 4.1 of the plan)::

    from remote_framework.asgi import asgi_app
    from remote_framework.sqlalchemy_store import SQLAlchemyStore

    store = SQLAlchemyStore(Catalogo.Producto, productos_table, engine)
    app.mount('/api', asgi_app(Catalogo, {'Producto': store}, authenticate=signed()))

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
built, all at once, as ``serve()`` does against a model. ADR-022 has the
reasoning. Needs the ``sqlalchemy`` extra.
"""

from __future__ import annotations

import builtins
import datetime
import decimal
import uuid
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, cast

try:
    import sqlalchemy as sa
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.sqlalchemy_store needs SQLAlchemy, which is not installed. "
        "Install the sqlalchemy extra: pip install 'remote-framework[sqlalchemy]'"
    ) from error

from .contract import _TYPE_NAMES, ResourceSpec, contract_of
from .exceptions import ConfigurationError
from .handler import Conflict, InvalidInput, Store, from_json, take_steps, to_wire

if TYPE_CHECKING:
    from .binding.rest import Condition, Query
    from .contract import MessageSpec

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


class SQLAlchemyStore(Store):
    """Records of ``resource`` in ``table``, through ``engine``.

    ``resource`` is a :class:`~remote_framework.contract.Resource` or its
    spec. Each contract field is the column of the same name.
    """

    def __init__(self, resource: Any, table: sa.Table, engine: sa.Engine) -> None:
        if not isinstance(resource, ResourceSpec):
            resource = contract_of(resource)
        self.resource = resource
        self.table = table
        self.engine = engine
        problems = _problems(resource, table)
        if problems:
            raise ConfigurationError(
                f'{resource.name} cannot be served from {table.name}: ' + '; '.join(problems))
        self._pk = table.c[resource.pk.name]

    # --- values in and out -------------------------------------------------

    def _out(self, row: sa.Row[Any]) -> dict[str, Any]:
        record: dict[str, Any] = {}
        for spec in self.resource.fields:
            value = row._mapping[spec.name]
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
            elif (value is not None and spec.type is datetime.datetime
                  and not getattr(column.type, 'timezone', False)):
                # A column without time zone holds UTC, by convention and here
                # by rule: the offset is not stored, so it has to be known.
                value = value.astimezone(_UTC).replace(tzinfo=None)
            out[name] = value
        return out

    # --- the query -------------------------------------------------------------

    def _condition(self, condition: Condition) -> sa.ColumnElement[bool]:
        column = self.table.c[condition.field]
        value = condition.value
        lookup = condition.lookup
        if lookup == 'isnull':
            clause = column.is_(None) if value else column.is_not(None)
            return sa.not_(clause) if condition.negated else clause
        if (self.resource.field(condition.field).type is datetime.datetime and value
                is not None and not getattr(column.type, 'timezone', False)):
            value = (tuple(v.astimezone(_UTC).replace(tzinfo=None) for v in value)
                     if lookup == 'in' else value.astimezone(_UTC).replace(tzinfo=None))
        clause = {
            'exact': lambda: column == value,
            'in': lambda: column.in_(list(value)),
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
            clauses.append(sa.or_(*[self.table.c[name].icontains(term, autoescape=True)
                                    for name in query.searched_fields]))
        return clauses

    def list(self, query: Query, limit: int,
             offset: int) -> tuple[builtins.list[dict[str, Any]], int]:
        where = self._where(query)
        order = [self.table.c[name.lstrip('-')].desc() if name.startswith('-')
                 else self.table.c[name].asc() for name in query.ordering]
        with self.engine.connect() as connection:
            count = connection.execute(
                sa.select(sa.func.count()).select_from(self.table).where(*where)).scalar_one()
            if limit == 0:
                return [], count
            rows = connection.execute(
                sa.select(self.table).where(*where).order_by(*order)
                .limit(limit).offset(offset)).all()
        return [self._out(row) for row in rows], count

    # --- one record ----------------------------------------------------------------

    def get(self, pk: Any) -> dict[str, Any] | None:
        with self.engine.connect() as connection:
            return self._read(connection, pk)

    def _read(self, connection: sa.Connection, pk: Any) -> dict[str, Any] | None:
        row = connection.execute(sa.select(self.table).where(self._pk == pk)).first()
        return None if row is None else self._out(row)

    #: What :func:`~remote_framework.handler.with_the_write` asks is run in
    #: the same transaction as the row: an outbox's event is written with
    #: the record or not at all (P-09, ADR-044).
    runs_steps_with_the_write = True

    def _run_steps(self, steps: builtins.list[Callable[[Any, Any], Any]],
                   connection: sa.Connection, record: dict[str, Any] | None) -> None:
        for step in steps:
            step(record, connection)

    def create(self, values: dict[str, Any]) -> dict[str, Any]:
        with self.engine.begin() as connection:
            steps = take_steps()
            result = connection.execute(sa.insert(self.table).values(**self._in(values)))
            # An INSERT always has an inserted_primary_key; SQLAlchemy types it Optional.
            pk = (values.get(self.resource.pk.name)
                  or cast(Any, result.inserted_primary_key)[0])
            if steps:
                self._run_steps(steps, connection, self._read(connection, pk))
        # The row was inserted just above.
        return cast('dict[str, Any]', self.get(pk))

    def update(self, pk: Any, values: dict[str, Any],
               expected: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """The write, and with ``expected`` only where the row still holds it.

        One ``UPDATE ... WHERE pk = ? AND col = ?``: atomic in every database,
        with no lock held between reading and writing (ADR-024). Lists and
        messages live in a JSON column, whose equality no portable SQL offers,
        so they are left out of the condition; the scalar fields around them
        are not.
        """
        condition = [self._pk == pk]
        if expected:
            scalars = {name: value for name, value in expected.items()
                       if not self.resource.field(name).stored_as_json}
            # `== None` is rendered as IS NULL by SQLAlchemy, which is what
            # a null read back has to match (`= NULL` is never true).
            condition += [self.table.c[name] == value
                          for name, value in self._in(scalars).items()]
        with self.engine.begin() as connection:
            steps = take_steps()
            result = connection.execute(
                sa.update(self.table).where(*condition).values(**self._in(values)))
            if steps and result.rowcount:
                self._run_steps(steps, connection, self._read(connection, pk))
        if result.rowcount == 0:
            if expected and self.get(pk) is not None:
                raise Conflict(f'{self.resource.name} {pk} changed since it was read')
            return None
        return self.get(pk)

    def delete(self, pk: Any) -> bool:
        with self.engine.begin() as connection:
            steps = take_steps()
            # As it was, for the steps: after the DELETE there is no row to read.
            record = self._read(connection, pk) if steps else None
            deleted = connection.execute(
                sa.delete(self.table).where(self._pk == pk)).rowcount > 0
            if steps and deleted:
                self._run_steps(steps, connection, record)
            return deleted

    def check(self, values: dict[str, Any],
              pk: Any = None) -> dict[str, builtins.list[str]]:
        """A key or a unique column already holding the value: a 400, asked first."""
        errors: dict[str, builtins.list[str]] = {}
        unique = [column for column in self.table.columns
                  if column.primary_key or column.unique]
        with self.engine.connect() as connection:
            for column in unique:
                if column.name not in values or values[column.name] is None:
                    continue
                taken = sa.select(sa.literal(1)).select_from(self.table).where(
                    column == self._in({column.name: values[column.name]})[column.name])
                if pk is not None:
                    taken = taken.where(self._pk != pk)
                if connection.execute(taken).first() is not None:
                    errors[column.name] = [f'a record with this {column.name} already exists']
        return errors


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


__all__ = ['SQLAlchemyStore', 'InvalidInput']
