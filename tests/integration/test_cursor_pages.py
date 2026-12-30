"""Pages by cursor: a list read while others write to it.

An offset counts records, so one deleted between two pages moves every other
one place back and the client skips the one that crossed. A cursor says after
which record the next page starts. Every store has to agree with its own
ORDER BY about what "after" means: ties, nulls, dates in another zone, texts
under a collation.
"""
import asyncio
import base64
import dataclasses
import datetime
import json
import uuid
from decimal import Decimal
from typing import Literal

import pytest

sa = pytest.importorskip('sqlalchemy')

from sqlalchemy.dialects import postgresql  # noqa: E402

from remote_framework import Field, Resource, contract_of  # noqa: E402
from remote_framework.binding.rest import (  # noqa: E402
    MAX_CURSOR,
    QueryRefused,
    cursor_after,
    parse_list,
)
from remote_framework.exceptions import ConfigurationError  # noqa: E402
from remote_framework.handler import MemoryStore, ResourceHandler, Store  # noqa: E402
from remote_framework.server import DjangoStore  # noqa: E402
from remote_framework.sqlalchemy_store import SQLAlchemyStore, table_for  # noqa: E402
from tests.databases import after_given_keys, async_engine_on, engine_on, seed_model  # noqa: E402
from tests.serverapp.models import Producto as ProductoModel  # noqa: E402

UTC = datetime.timezone.utc


class Producto(Resource, operations=['list', 'get', 'create', 'update', 'delete'],
               page_size=2, max_page_size=50):
    id: int = Field(pk=True, orderable=True)
    sku: str = Field(max_length=20, orderable=True)
    nombre: str = Field(max_length=100, searchable=True, orderable=True)
    precio: Decimal = Field(orderable=True, filterable=['gt'])
    stock: int | None = Field(orderable=True)
    activo: bool = Field(default=True, orderable=True)
    ratio: float = Field(default=0.0, orderable=True)
    alta: datetime.datetime = Field(orderable=True)
    caduca: datetime.date | None = Field(orderable=True)
    lote: uuid.UUID | None = Field(orderable=True)


RESOURCE = contract_of(Producto)


def rows():
    """Eleven records with ties and nulls in every column that can have them."""
    return [{'id': n, 'sku': f'S-{n * 7 % 12}', 'nombre': ['Ángulo', 'tuerca', 'Tuerca', 'á, "b"\\'][n % 4],
             'precio': Decimal(['1.10', '0.05', '12345.67'][n % 3]),
             'stock': None if n % 3 == 0 else n % 5, 'activo': n % 2 == 0,
             'ratio': [0.1, 0.3, 1 / 3][n % 3],
             'alta': datetime.datetime(2024, 1, 1 + n % 4, 10, 0, 0, 123456 * (n % 2), UTC),
             'caduca': None if n % 2 else datetime.date(2025, 1, 1 + n % 3),
             'lote': None if n % 4 == 0 else uuid.UUID(int=n % 3)} for n in range(1, 12)]


def sqlalchemy_store(dialect=None):
    metadata = sa.MetaData()
    engine = engine_on()
    store = SQLAlchemyStore(RESOURCE, table_for(RESOURCE, metadata, name='productos'), engine)
    metadata.create_all(engine)
    for row in rows():
        store.create(row)
    with engine.begin() as connection:
        after_given_keys(connection, store.table)
    if dialect:
        store._dialect = dialect
    return store


def django_store():
    seed_model(ProductoModel, rows())
    return DjangoStore(RESOURCE, ProductoModel.objects.all())


STORES = {'memory': lambda: MemoryStore(RESOURCE, rows()),
          'sqlalchemy': sqlalchemy_store,
          # A database this package knows nothing of is told where nulls go.
          'sqlalchemy, another database': lambda: sqlalchemy_store('duckdb'),
          'django': django_store}


@pytest.fixture(params=sorted(STORES))
def handler(request, db, settings):
    settings.USE_TZ = True
    return ResourceHandler(RESOURCE, STORES[request.param]())


def ask(handler, **params):
    return handler.list(parse_list(RESOURCE, [(k, [str(v)]) for k, v in params.items()]))


def ids(page):
    return [record['id'] for record in page.records]


def by_cursor(handler, between=lambda n: None, **params):
    """Every id, a page at a time, with ``between(n)`` run before each next page."""
    page = ask(handler, **params)
    found = ids(page)
    for turn in range(100):
        if not page.has_next:
            return found
        between(turn)
        page = ask(handler, cursor=page.next_cursor, **params)
        found += ids(page)
    raise AssertionError('it never ended')


ORDERINGS = ['', 'id', '-id', 'sku', '-sku', 'nombre', '-nombre', 'precio', '-precio', 'stock',
             '-stock', 'activo', '-activo', 'alta', '-alta', 'caduca', '-caduca', 'lote',
             '-lote', 'stock,-precio', '-caduca,stock,-nombre', 'activo,-stock,-id',
             '-stock,caduca']


class TestPagesByCursorAreTheListCutInPieces:
    @pytest.mark.parametrize('ordering', ORDERINGS)
    @pytest.mark.parametrize('limit', [1, 2, 3])
    def test_every_record_once_and_in_the_order_of_the_list(self, handler, ordering, limit):
        params = {'ordering': ordering} if ordering else {}
        whole = ids(ask(handler, limit=50, **params))

        assert sorted(whole) == list(range(1, 12))
        assert by_cursor(handler, limit=limit, **params) == whole

    def test_under_a_filter_and_a_search(self, handler):
        params = {'precio__gt': '0.05', 'search': 'tuerca', 'ordering': '-stock'}

        assert by_cursor(handler, limit=1, **params) == ids(ask(handler, limit=50, **params))


class TestAListReadWhileOthersWrite:
    def test_a_record_deleted_from_a_page_already_read_makes_no_other_be_skipped(self, handler):
        gone = iter([1, 2, 4])

        def delete_one_read(_):
            key = next(gone, None)
            if key is not None:
                handler.delete(str(key))

        assert by_cursor(handler, delete_one_read, limit=2) == list(range(1, 12))

    def test_the_record_the_cursor_was_made_from_may_be_the_one_deleted(self, handler):
        page = ask(handler, limit=2)
        handler.delete('2')

        assert ids(ask(handler, limit=2, cursor=page.next_cursor)) == [3, 4]

    def test_one_created_before_the_place_repeats_none(self, handler):
        def create_first(turn):
            handler.create({'sku': f'A-{turn}', 'nombre': 'x', 'precio': '1',
                            'alta': '2024-01-01T00:00:00Z'})

        found = by_cursor(handler, create_first, ordering='sku', limit=3)
        assert sorted(found) == list(range(1, 12))

    def test_offset_pages_still_skip_which_is_what_a_cursor_is_for(self, handler):
        ask(handler, limit=2)
        handler.delete('1')

        assert ids(ask(handler, limit=2, offset=2)) == [4, 5]


class TestWhatAPageSays:
    def test_the_total_comes_with_the_first_page_alone(self, handler):
        first = ask(handler, limit=2)
        second = ask(handler, limit=2, cursor=first.next_cursor)

        assert (first.count, second.count) == (11, None)
        # How many were read before travels in the cursor, for the links.
        assert (second.offset, second.has_previous) == (2, True)

    def test_the_last_page_says_so_without_a_count(self, handler):
        page = ask(handler, limit=9)
        page = ask(handler, limit=2, cursor=page.next_cursor)

        assert (ids(page), page.has_next, page.next_cursor) == ([10, 11], False, None)

    def test_the_most_a_page_holds_is_still_the_contracts(self, handler):
        small = dataclasses.replace(RESOURCE, max_page_size=3)
        page = ask(ResourceHandler(small, handler.store), limit=50)

        assert (len(page.records), page.limit, page.has_next) == (3, 3, True)

    def test_a_float_is_paged_by_offset(self, handler):
        # MySQL's FLOAT is not equal to the 0.1 it answers: a cursor would
        # start again at the same record for ever.
        page = ask(handler, ordering='ratio', limit=2)

        assert (page.has_next, page.next_cursor) == (True, None)
        body = page.body(lambda place: json.dumps(place))
        assert json.loads(body['next']) == {'limit': 2, 'offset': 2}


def cursor_of(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')


class TestACursorIsWhatTheServiceWrote:
    @pytest.mark.parametrize('cursor', [
        '', 'x', '****', 'ñ', cursor_of(None), cursor_of(5), cursor_of([]), cursor_of([2]),
        cursor_of([2, None]), cursor_of([2, ['id']]), cursor_of([2, [['id', 5]]]),
        cursor_of([-1, [['id', '5']]]), cursor_of(['2', [['id', '5']]]),
        cursor_of([True, [['id', '5']]]), cursor_of([2, [['id', {'a': 1}]]]),
        cursor_of([2, [[['id'], '5']]]), '[' * 5000,
        base64.urlsafe_b64encode(b'[' * 100_000).decode(),
    ])
    def test_anything_else_is_refused(self, cursor):
        with pytest.raises(QueryRefused) as refused:
            parse_list(RESOURCE, [('cursor', [cursor])])
        assert list(refused.value.errors) == ['cursor']

    def test_a_value_that_is_not_of_the_field_is_refused(self):
        with pytest.raises(QueryRefused, match='not a valid'):
            parse_list(RESOURCE, [('cursor', [cursor_of([2, [['id', 'x']]])])])

    def test_it_is_for_the_ordering_it_was_written_for(self, handler):
        cursor = ask(handler, ordering='sku', limit=2).next_cursor

        with pytest.raises(QueryRefused, match='written for the ordering sku,id'):
            ask(handler, ordering='-sku', cursor=cursor)
        with pytest.raises(QueryRefused, match='written for the ordering sku,id'):
            ask(handler, cursor=cursor)
        by_both = ask(handler, ordering='sku,id', limit=2).next_cursor
        with pytest.raises(QueryRefused, match='asks for id,sku'):
            ask(handler, ordering='id,sku', cursor=by_both)

    def test_it_does_not_go_with_an_offset(self, handler):
        cursor = ask(handler, limit=2).next_cursor

        with pytest.raises(QueryRefused, match='already says where'):
            ask(handler, cursor=cursor, offset=0)

    def test_a_value_no_longer_among_the_choices_still_marks_a_place(self):
        class Orden(Resource, operations=['list']):
            id: int = Field(pk=True)
            estado: Literal['open'] = Field(orderable=True)

        resource = contract_of(Orden)
        cursor = cursor_after(resource, ('estado', 'id'), {'estado': 'lost', 'id': 1}, 1)
        assert parse_list(resource, [('cursor', [cursor]), ('ordering', ['estado'])]
                          ).after == ('lost', 1)

    def test_one_too_long_for_a_url_is_not_written(self):
        fits = {'nombre': 'x' * 1000, 'id': 1}
        long = {'nombre': 'x' * MAX_CURSOR, 'id': 1}

        assert len(cursor_after(RESOURCE, ('nombre', 'id'), fits, 1)) <= MAX_CURSOR
        assert cursor_after(RESOURCE, ('nombre', 'id'), long, 1) is None


class TestAStoreOfYourOwn:
    def test_one_that_says_nothing_is_asked_by_offset(self):
        asked = []

        class Rows(Store):
            def list(self, query, limit, offset):
                asked.append((limit, offset))
                return rows()[offset:offset + limit], 11

        handler = ResourceHandler(RESOURCE, Rows())
        page = ask(handler, limit=4)

        assert (page.has_next, page.next_cursor, page.count) == (True, None, 11)
        assert asked == [(4, 0)]
        # A cursor from the store it replaced: its position is still a place.
        old = ask(ResourceHandler(RESOURCE, MemoryStore(RESOURCE, rows())), limit=4)
        assert ids(ask(handler, limit=4, cursor=old.next_cursor)) == [5, 6, 7, 8]

    def test_one_that_says_it_pages_by_cursor_and_ignores_it_is_told(self):
        class Forgetful(MemoryStore):
            def list(self, query, limit, offset):
                return rows()[:limit], 11

        handler = ResourceHandler(RESOURCE, Forgetful(RESOURCE))
        cursor = ask(handler, limit=2).next_cursor

        with pytest.raises(ConfigurationError, match='its list\\(\\) ignores query.after'):
            ask(handler, limit=2, cursor=cursor)


def test_the_asynchronous_store_answers_the_same_pages(tmp_path):
    pytest.importorskip('aiosqlite')
    pytest.importorskip('greenlet')
    from remote_framework.sqlalchemy_store import AsyncSQLAlchemyStore

    async def scenario():
        metadata = sa.MetaData()
        engine = async_engine_on(tmp_path / 'p.db')
        store = AsyncSQLAlchemyStore(RESOURCE, table_for(RESOURCE, metadata, name='productos'),
                                     engine)
        async with engine.begin() as connection:
            await connection.run_sync(metadata.create_all)
        for row in rows():
            await store.create(row)
        handler, found, cursor = ResourceHandler(RESOURCE, store), [], ()
        while True:
            page = await handler.alist(parse_list(
                RESOURCE, [('ordering', ['-stock']), ('limit', ['3']), *cursor]))
            found.append((ids(page), page.count))
            if not page.has_next:
                await engine.dispose()
                return found
            cursor = [('cursor', [page.next_cursor])]

    found = asyncio.run(scenario())
    whole = ids(ask(ResourceHandler(RESOURCE, sqlalchemy_store()), ordering='-stock', limit=50))
    assert [key for page, _ in found for key in page] == whole
    assert [count for _, count in found] == [11, None, None, None]


@pytest.mark.parametrize('ordering, ahead', [('stock', True), ('-stock', False)])
def test_postgresql_puts_nulls_last_and_the_cursor_knows(ordering, ahead):
    store = sqlalchemy_store('postgresql')
    query = parse_list(RESOURCE, [('ordering', [ordering]), ('cursor', [
        cursor_of([1, [[ordering, '3'], ['id', '1']]])])])

    count, statement = store._counted(query)
    sql = str(statement.compile(dialect=postgresql.dialect()))

    assert count is None
    # Ascending, the nulls are still to come; descending, they came first.
    assert ('productos.stock IS NULL' in sql) is ahead
    # In the ORDER BY it would keep the database from using an index.
    assert 'CASE' not in sql


def test_a_database_nobody_said_where_it_puts_nulls_is_told():
    _, statement = sqlalchemy_store('duckdb')._counted(
        parse_list(RESOURCE, [('ordering', ['-stock,sku'])]))

    order = str(statement).split('ORDER BY')[1]
    assert 'CASE WHEN (productos.stock IS NULL)' in order and 'sku IS NULL' not in order


def test_a_date_of_the_cursor_is_compared_as_the_column_keeps_it():
    # A column without time zone holds UTC and no offset; PostgreSQL would
    # convert an aware value to the session's zone before comparing.
    table = sa.Table('p', sa.MetaData(), *[
        sa.Column(c.name, sa.DateTime() if c.name == 'alta' else c.type,
                  primary_key=c.primary_key, nullable=c.nullable)
        for c in table_for(RESOURCE, sa.MetaData()).columns])
    store = SQLAlchemyStore(RESOURCE, table, sa.create_engine('sqlite://'))
    query = parse_list(RESOURCE, [('ordering', ['alta']), ('cursor', [
        cursor_of([1, [['alta', '2024-01-01T10:00:00+02:00'], ['id', '1']]])])])

    _, statement = store._counted(query)
    assert datetime.datetime(2024, 1, 1, 8) in statement.compile().params.values()
