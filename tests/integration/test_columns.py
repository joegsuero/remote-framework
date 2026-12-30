"""Values the contract lets through and a column cannot hold.

On PostgreSQL each of these was a 500, and SQLite stored it or compared it
without a word. Run on both: what a client is told does not depend on the
database, except where the column itself is another -- an integer of SQLite has
eight bytes whatever the model calls it, and it keeps U+0000 in a text.
"""
import asyncio
import datetime
import json
import re
import types
from decimal import Decimal

import pytest

sa = pytest.importorskip('sqlalchemy')

from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402

from remote_framework import Field, Resource, contract_of, service  # noqa: E402
from remote_framework.binding.rest import parse_list  # noqa: E402
from remote_framework.columns import too_many_digits  # noqa: E402
from remote_framework.handler import (  # noqa: E402
    Conflict,
    InvalidInput,
    MemoryStore,
    NotFound,
    ResourceHandler,
    StillReferenced,
)
from remote_framework.server import DjangoStore  # noqa: E402
from remote_framework.sqlalchemy_store import (  # noqa: E402
    AsyncSQLAlchemyStore,
    SQLAlchemyStore,
)
from tests.databases import (  # noqa: E402
    POSTGRES_URL,
    after_given_keys,
    async_engine_on,
    engine_on,
    seed_model,
)
from tests.serverapp import models  # noqa: E402

UTC = datetime.timezone.utc
ALL = ['list', 'get', 'create', 'update', 'delete']


@service(name='shop', version='v1')
class Shop:
    class Categoria(Resource, operations=ALL):
        id: int = Field(pk=True)
        nombre: str

    class Producto(Resource, operations=ALL, page_size=50):
        id: int = Field(pk=True, filterable=['in', 'gt'])
        sku: str = Field(filterable=['exact', 'in'], searchable=True)     # its column: 20
        nombre: str = Field(default='x', filterable=['icontains'])
        precio: Decimal = Field(default=Decimal(1), filterable=['gt'])
        stock: int | None = Field(filterable=['exact', 'in', 'gt', 'gte', 'lt', 'lte'])
        alta: datetime.datetime = Field(filterable=['gte', 'lt'])
        etiquetas: list[str] = Field(default=[])
        categoria: int | None = Field(ref='Categoria')


SPEC = contract_of(Shop)
PRODUCTO, CATEGORIA = SPEC.resource('Producto'), SPEC.resource('Categoria')


def at(day):
    return datetime.datetime(2024, 1, day, 10, tzinfo=UTC)


def rows():
    return [{'id': n, 'sku': f'S-{n}', 'nombre': 'x', 'precio': Decimal(n), 'stock': stock,
             'alta': at(n), 'etiquetas': [], 'categoria': None}
            for n, stock in ((1, 5), (2, None), (3, 0))]


def tables():
    metadata = sa.MetaData()
    categories = sa.Table('categorias', metadata,
                          sa.Column('id', sa.Integer, primary_key=True),
                          sa.Column('nombre', sa.String(50), nullable=False))
    documents = sa.JSON().with_variant(JSONB(), 'postgresql')
    return categories, sa.Table(
        'productos', metadata,
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('sku', sa.String(20), unique=True, nullable=False),
        sa.Column('nombre', sa.String(100), nullable=False),
        sa.Column('precio', sa.Numeric(20, 10), nullable=False),
        sa.Column('stock', sa.Integer),
        sa.Column('alta', sa.DateTime(timezone=True), nullable=False),
        sa.Column('etiquetas', documents, nullable=False),
        sa.Column('categoria', sa.ForeignKey('categorias.id')))


class Waited:
    """A handler of an asynchronous store, called as the blocking ones are: one
    event loop for the whole test."""

    def __init__(self, handler, run):
        self._handler, self._run = handler, run

    def __getattr__(self, name):
        def call(*args, **kwargs):
            return self._run(getattr(self._handler, f'a{name}')(*args, **kwargs))
        return call


@pytest.fixture(params=['django', 'sqlalchemy', 'async sqlalchemy'])
def shop(request, db, settings, tmp_path):
    """``.products`` and ``.categories``, handlers over a real database, and
    ``.stored(keys)``, what the store of the first says of several."""
    settings.USE_TZ = True
    if request.param == 'django':
        seed_model(models.Categoria, [{'id': 1, 'nombre': 'c'}])
        seed_model(models.Producto, rows())
        yield types.SimpleNamespace(
            products=ResourceHandler(PRODUCTO, DjangoStore(PRODUCTO, models.Producto.objects)),
            stored=DjangoStore(PRODUCTO, models.Producto.objects).get_many,
            categories=ResourceHandler(CATEGORIA,
                                       DjangoStore(CATEGORIA, models.Categoria.objects)),
            hold=lambda: models.Label.objects.create(category_id=1))
        return
    categories, products = tables()
    engine = engine_on(tmp_path / 'shop.db')

    def look(connection, _):
        # SQLite looks at a foreign key only when it is told to.
        if engine.dialect.name == 'sqlite':
            connection.execute('PRAGMA foreign_keys = ON')
    sa.event.listen(engine, 'connect', look)
    products.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(sa.insert(categories), [{'id': 1, 'nombre': 'c'}])
        connection.execute(sa.insert(products), rows())
        after_given_keys(connection, categories)
        after_given_keys(connection, products)

    def hold():
        with engine.begin() as connection:
            connection.execute(sa.update(products).values(categoria=1))
    if request.param == 'sqlalchemy':
        yield types.SimpleNamespace(
            products=ResourceHandler(PRODUCTO, SQLAlchemyStore(PRODUCTO, products, engine)),
            stored=SQLAlchemyStore(PRODUCTO, products, engine).get_many,
            categories=ResourceHandler(CATEGORIA, SQLAlchemyStore(CATEGORIA, categories, engine)),
            hold=hold)
        engine.dispose()
        return
    pytest.importorskip('aiosqlite')
    again = async_engine_on(tmp_path / 'shop.db', pooled=False)
    sa.event.listen(again.sync_engine, 'connect', look)
    loop = asyncio.new_event_loop()
    try:
        yield types.SimpleNamespace(
            products=Waited(ResourceHandler(
                PRODUCTO, AsyncSQLAlchemyStore(PRODUCTO, products, again)),
                loop.run_until_complete),
            categories=Waited(ResourceHandler(
                CATEGORIA, AsyncSQLAlchemyStore(CATEGORIA, categories, again)),
                loop.run_until_complete),
            stored=lambda keys: loop.run_until_complete(
                AsyncSQLAlchemyStore(PRODUCTO, products, again).get_many(keys)),
            hold=hold)
        loop.run_until_complete(again.dispose())
    finally:
        loop.close()
    engine.dispose()


NEW = {'sku': 'N-1', 'alta': '2024-01-01T00:00:00Z'}

#: What no column of these holds, in either database, and what is said of it.
NEVER_HELD = [
    ({'stock': 2 ** 70}, 'outside what its column holds'),
    ({'stock': -2 ** 70}, 'outside what its column holds'),
    ({'sku': 'x' * 21}, 'longer than the 20 characters its column holds'),
    ({'precio': '12345678901.5'}, 'before the decimal point'),
    ({'alta': '0001-01-01T00:00:00+05:00'}, 'outside the years 1 to 9999'),
    ({'alta': '9999-12-31T23:00:00-05:00'}, 'outside the years 1 to 9999'),
    ({'categoria': 77}, 'no Categoria has the key 77'),
]

#: And what PostgreSQL alone does not.
NOT_ON_POSTGRESQL = [
    ({'stock': 2 ** 31}, '-2147483648 to 2147483647'),
    ({'sku': 'a\0b'}, r'U\+0000'),
    ({'etiquetas': ['steel', '\0']}, r'U\+0000'),
]


def refused(call, *args, **kwargs):
    with pytest.raises(InvalidInput) as caught:
        call(*args, **kwargs)
    return caught.value.errors


class TestAWrite:
    @pytest.mark.parametrize('values, said',
                             NEVER_HELD + (NOT_ON_POSTGRESQL if POSTGRES_URL else []))
    def test_is_a_400_that_names_the_field_and_writes_nothing(self, shop, values, said):
        [name] = values
        for errors in (refused(shop.products.create, {**NEW, **values}),
                       refused(shop.products.update, '1', values, partial=True)):
            assert list(errors) == [name]
            assert re.search(said, errors[name][0]), errors
        # Read in full: what was half stored could not be.
        assert shop.products.get('1')['sku'] == 'S-1'
        assert len(shop.products.list(parse_list(PRODUCTO, [])).records) == 3

    @pytest.mark.skipif(bool(POSTGRES_URL), reason='what SQLite holds and PostgreSQL does not')
    @pytest.mark.parametrize('values', [values for values, _ in NOT_ON_POSTGRESQL])
    def test_what_sqlite_does_hold_is_still_stored(self, shop, values):
        [(name, value)] = values.items()
        assert shop.products.create({**NEW, **values})[name] == value

    def test_every_field_at_fault_is_named_at_once(self, shop):
        errors = refused(shop.products.create, {
            **NEW, 'sku': 'S-1', 'nombre': 'x' * 101, 'stock': 2 ** 70, 'categoria': 9})

        assert sorted(errors) == ['categoria', 'nombre', 'sku', 'stock']

    def test_the_largest_that_fit_do(self, shop):
        made = shop.products.create({
            **NEW, 'sku': 'x' * 20, 'stock': 2 ** 31 - 1, 'precio': '9999999999.5',
            'alta': '0001-01-01T00:00:00Z', 'categoria': 1})

        assert (made['stock'], made['categoria']) == (2 ** 31 - 1, 1)
        assert Decimal(shop.products.get(str(made['id']))['precio']) == Decimal('9999999999.5')

    def test_a_date_is_the_same_moment_when_it_is_read_back(self, shop):
        # SQLite drops the offset of a DateTime(timezone=True): 12:00+02:00
        # came back as 12:00Z.
        made = shop.products.create({**NEW, 'alta': '2024-05-01T12:00:00+02:00'})
        seen = shop.products.get(str(made['id']))['alta']

        assert datetime.datetime.fromisoformat(seen.replace('Z', '+00:00')) \
            == datetime.datetime(2024, 5, 1, 10, tzinfo=UTC)
        for moment, found in (('2024-05-01T09:30:00Z', 1), ('2024-05-01T12:30:00+02:00', 0)):
            page = shop.products.list(parse_list(PRODUCTO, [('alta__gte', [moment])]))
            assert len(page.records) == found


BIG, HUGE = str(2 ** 40), str(2 ** 70)

QUERIES = [
    {'id__in': f'1,{BIG}'}, {'exclude__id__in': f'1,{BIG}'}, {'id__gt': BIG}, {'id__gt': f'-{BIG}'},
    {'stock': BIG}, {'stock': f'-{BIG}'}, {'exclude__stock': BIG}, {'stock__in': f'5,{BIG}'},
    {'stock__in': BIG}, {'exclude__stock__in': BIG},
    *({f'{negated}stock__{lookup}': f'{sign}{BIG}'} for negated in ('', 'exclude__')
      for lookup in ('gt', 'gte', 'lt', 'lte') for sign in ('', '-')),
    {'stock': HUGE}, {'exclude__stock': HUGE}, {'stock__gt': f'-{HUGE}'},
    {'exclude__stock__lt': HUGE},
    {'sku': '\0'}, {'exclude__sku': '\0'}, {'sku__in': 'S-1,\0'}, {'exclude__sku__in': 'S-1,\0'},
    {'precio__gt': '-1e30'}, {'precio__gt': '1e30'},
]


class TestARead:
    @pytest.mark.parametrize('params', QUERIES, ids=str)
    def test_a_filter_past_the_column_answers_what_memory_does(self, shop, params):
        query = parse_list(PRODUCTO, [(name, [value]) for name, value in params.items()])
        memory = ResourceHandler(PRODUCTO, MemoryStore(PRODUCTO, rows()))
        page = shop.products.list(query)

        assert [record['id'] for record in page.records] \
            == [record['id'] for record in memory.list(query).records]
        assert page.count == len(page.records)

    @pytest.mark.skipif(not POSTGRES_URL, reason='SQLite ends the text at U+0000 and finds all')
    @pytest.mark.parametrize('params, found', [
        ({'search': '\0'}, []), ({'nombre__icontains': 'x\0'}, []),
        ({'exclude__nombre__icontains': '\0'}, [1, 2, 3])], ids=str)
    def test_a_text_with_u0000_is_in_no_record(self, shop, params, found):
        page = shop.products.list(parse_list(PRODUCTO, [(k, [v]) for k, v in params.items()]))

        assert [record['id'] for record in page.records] == found

    @pytest.mark.parametrize('key', [BIG, HUGE, f'-{HUGE}'])
    def test_a_key_past_the_column_is_a_404(self, shop, key):
        for call in (lambda: shop.products.get(key), lambda: shop.products.delete(key),
                     lambda: shop.products.update(key, {'stock': 1}, partial=True)):
            with pytest.raises(NotFound):
                call()

    def test_many_keys_with_one_past_the_column_are_the_others(self, shop):
        records = shop.stored([1, 2 ** 40, 3, 2 ** 70])

        assert sorted(record['id'] for record in records) == [1, 3]

    def test_an_update_decided_on_a_value_no_record_holds_is_a_conflict(self, shop):
        for held in ({'stock': 2 ** 40}, {'stock': 2 ** 70}, {'sku': '\0'}):
            with pytest.raises(Conflict):
                shop.products.update('1', {'stock': 1}, partial=True,
                                     if_unchanged=json.dumps(held))
        assert shop.products.get('1')['stock'] == 5


def test_a_record_others_point_at_is_a_409_and_stays(shop):
    # PostgreSQL refuses the DELETE; the ORM, for an on_delete=PROTECT.
    shop.hold()
    with pytest.raises(StillReferenced, match='Categoria 1 was not deleted'):
        shop.categories.delete('1')

    assert shop.categories.get('1')['nombre'] == 'c'


def test_a_text_key_with_u0000_is_a_404(db, settings):
    settings.USE_TZ = True

    class Producto(Resource, operations=ALL):
        sku: str = Field(pk=True, read_only=False, max_length=20)
        alta: datetime.datetime
        nombre: str = Field(max_length=100)
        precio: Decimal

    seed_model(models.Producto, rows())
    handler = ResourceHandler(contract_of(Producto), DjangoStore(Producto, models.Producto.objects))
    with pytest.raises(NotFound):
        handler.get('a\0b')
    assert handler.get('S-1')['nombre'] == 'x'


def test_a_foreign_key_to_a_table_nobody_described_is_left_to_the_database():
    # Reflected apart, or another team's: there is nothing to ask it with.
    table = sa.Table('productos', sa.MetaData(), *(
        sa.Column(c.name, sa.ForeignKey('elsewhere.id') if c.name == 'categoria' else c.type,
                  primary_key=c.primary_key, nullable=c.nullable) for c in tables()[1].columns))
    table.c.categoria.type = sa.Integer()

    store = SQLAlchemyStore(PRODUCTO, table, sa.create_engine('sqlite://'))
    assert store._targets({'categoria': 1}) == []


@pytest.mark.parametrize('value, precision, scale, fits', [
    ('9999.99', 6, 2, True), ('9999.994', 6, 2, True), ('9999.995', 6, 2, False),
    ('10000', 6, 2, False), ('-10000', 6, 2, False), ('0', 6, 2, True), ('1E+4', 6, 2, False),
    ('1E-9', 6, 2, True), ('0.99', 2, 2, True), ('1', 2, 2, False),
    # More digits than decimal's own context keeps.
    ('9' * 28 + '.' + '9' * 10, 38, 10, True), ('9' * 28 + '.' + '9' * 11, 38, 10, False)])
def test_a_number_that_rounds_past_its_column_does_not_fit(value, precision, scale, fits):
    assert (too_many_digits(Decimal(value), precision, scale) == []) is fits


@pytest.mark.parametrize('params, found', [
    ({'spare_number__lt': BIG}, ['a']), ({'spare_number__gt': BIG}, []),
    ({'spare_number': HUGE}, []), ({'exclude__spare_number': BIG}, ['a', 'b']),
    ({'spare_sku__in': 'S-1,\0'}, ['a']), ({'exclude__spare_sku': '\0'}, ['a', 'b']),
    pytest.param({'search': '\0'}, [], marks=pytest.mark.skipif(
        not POSTGRES_URL, reason='SQLite ends the text at U+0000 and finds all'))], ids=str)
def test_a_field_of_another_table_is_asked_by_its_own_column(db, params, found):
    class Stock(Resource, operations=['list']):
        shelf: str = Field(pk=True, max_length=10)
        spare_number: int | None = Field(filterable=['exact', 'lt', 'gt'])
        spare_sku: str | None = Field(max_length=20, filterable=['exact', 'in'], searchable=True)

    item = models.Item.objects.create(sku='S-1')
    models.Stock.objects.create(item=item, spare=item, shelf='a')
    models.Stock.objects.create(item=item, shelf='b')
    handler = ResourceHandler(contract_of(Stock), DjangoStore(
        Stock, models.Stock.objects,
        sources={'spare_number': 'spare__id', 'spare_sku': 'spare__sku'}))
    query = parse_list(contract_of(Stock), [(name, [value]) for name, value in params.items()])

    assert [record['shelf'] for record in handler.list(query).records] == found


def test_what_a_renamed_column_cannot_hold_is_said_with_the_contracts_name(db):
    class Stock(Resource, operations=['create']):
        id: int = Field(pk=True)
        item: int = Field(ref='Item')
        place: str                      # `shelf`: unique, and ten characters
        units: int

    item = models.Item.objects.create(sku='S-1')
    handler = ResourceHandler(contract_of(Stock), DjangoStore(
        Stock, models.Stock.objects, sources={'place': 'shelf', 'units': 'quantity'}))
    places = ['x' * 11] + (['a\0b'] if POSTGRES_URL else [])
    for place in places:
        errors = refused(handler.create, {'item': item.pk, 'place': place, 'units': 2 ** 70})
        assert sorted(errors) == ['place', 'units']
