"""Every server, store and fake of this package, through the public suite.

The conformance suite is :mod:`remote_framework.conformance`: the exam a third
party passes to certify its own store or adapter is the very one these pass.
Each class here is one row -- a store, or a door over a store -- and inherits
the whole battery; nothing is asked twice. The rows are pairs, not the
product of every door by every store: the stores are certified through the
contract's own server code, the doors over memory, and a door over a real
database only where the two meet in a way memory cannot show (a worker
thread, a connection).

Nothing new is done until it passes here: a server or a store that answers
one query differently is a server that lies about the contract.
"""
import threading
import types
from urllib.parse import urlsplit

import pytest
from django.conf import settings as django_settings
from django.db import connections
from django.test import Client
from django.urls import include, path

from remote_framework.asgi import asgi_app
from remote_framework.conformance import (
    ACTIONS,
    PRODUCT,
    AdapterConformance,
    Address,
    AsyncStoreConformance,
    Catalog,
    StoreConformance,
    Tally,
    close,
    destination,
    rows,
    tally,
)
from remote_framework.handler import AsyncMemoryStore, MemoryStore
from remote_framework.server import DjangoStore, serve
from remote_framework.testing import fake
from remote_framework.wsgi import wsgi_app
from tests.databases import (
    POSTGRES_URL,
    after_given_keys,
    async_engine_on,
    engine_on,
    seed_model,
)
from tests.serverapp.models import Listing
from tests.serverapp.models import Product as Tabla

# What other test modules import from here.
__all__ = ['ACTIONS', 'MOUNT', 'PRODUCT', 'Catalog', 'Tally', 'Address', 'close',
           'tally', 'destination', 'django_store', 'products_table', 'rows', 'sqlalchemy_store']

MOUNT = urlsplit(django_settings.REMOTE_MODEL_BASE_URL).path.rsplit('/v1', 1)[0]   # /api


# --- the stores -----------------------------------------------------------------

def sqlalchemy_store(seed=None, path=None, from_the_contract=False):
    """The rows in a SQLAlchemy table, on a database of its own.

    With a ``path``, one that threads can write to at once.
    ``from_the_contract`` declares the table with ``table_for``
    rather than by hand.
    """
    import sqlalchemy as sa

    from remote_framework.sqlalchemy_store import SQLAlchemyStore

    engine = engine_on(path)
    if from_the_contract:
        from remote_framework.sqlalchemy_store import table_for
        metadata = sa.MetaData()
        table = table_for(Catalog.Product, metadata, unique=['sku'])
    else:
        metadata, table = products_table()
    metadata.create_all(engine)
    store = SQLAlchemyStore(Catalog.Product, table, engine)
    for row in (rows() if seed is None else seed):
        store.create(row)
    with engine.begin() as connection:
        after_given_keys(connection, table)
    return store


def products_table():
    """The table both SQLAlchemy stores serve ``Product`` from."""
    import sqlalchemy as sa

    metadata = sa.MetaData()
    return metadata, sa.Table(
        'products', metadata,
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('sku', sa.String(20), unique=True, nullable=False),
        sa.Column('name', sa.String(100), nullable=False),
        # SQLite keeps a Numeric as a float: fine for these fifteen digits.
        sa.Column('price', sa.Numeric(20, 10, asdecimal=True), nullable=False),
        sa.Column('stock', sa.Integer, nullable=True),
        sa.Column('active', sa.Boolean, nullable=False),
        sa.Column('created', sa.DateTime, nullable=False),    # UTC, no time zone
        sa.Column('status', sa.String(10), nullable=False),
        sa.Column('tags', sa.JSON, nullable=False),
        sa.Column('address', sa.JSON, nullable=True))


async def async_sqlalchemy_store(path, seed=None):
    """The rows in a SQLAlchemy table, through an async driver.

    Built and filled on the running loop, by the async store's own create:
    the engine's pool belongs to this loop from here on. A file, not memory:
    thirty actions at once need connections of their own, and an in-memory
    database is one per connection.
    """
    from remote_framework.sqlalchemy_store import AsyncSQLAlchemyStore

    engine = async_engine_on(path)
    metadata, table = products_table()
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    store = AsyncSQLAlchemyStore(Catalog.Product, table, engine)
    for row in (rows() if seed is None else seed):
        await store.create(row)
    async with engine.begin() as connection:
        await connection.run_sync(after_given_keys, table)
    return store


def unpooled_async_sqlalchemy_store(path, seed=None):
    """The async store over a file a blocking store filled, for a door's test.

    Without a pool: a door's test runs each request on a loop of its own, and
    a pooled connection outlives the loop that opened it -- what the store's
    docstring warns a real server against.
    """
    from remote_framework.sqlalchemy_store import AsyncSQLAlchemyStore

    filled = sqlalchemy_store(seed, path)
    filled.engine.dispose()
    return AsyncSQLAlchemyStore(Catalog.Product, filled.table,
                                async_engine_on(path, pooled=False))


def django_store(seed):
    seed_model(Tabla, seed)
    return DjangoStore(PRODUCT, Tabla.objects.all())


class OnTheTestDatabase:
    """A row whose store is the test database's Django table.

    Without the asynchronous test: Django refuses its ORM inside an event
    loop, and in a worker thread the store would get a connection of its own,
    which cannot see the test's uncommitted rows on an in-memory SQLite. The
    asynchronous client is certified against the other stores.
    """

    @pytest.fixture(autouse=True)
    def _database(self, db, settings):
        settings.USE_TZ = True
        self.settings = settings

    def connect_async(self, rows):
        return None


class TestTheFake(StoreConformance):
    """``fake(Catalog)``: a MemoryStore behind the contract's server, in
    process. Its store passes the store tests; the battery reaches it through
    ``fake()`` itself."""
    durable_messages = False

    def make_store(self, resource, rows):
        return MemoryStore(resource, rows)

    def make_concurrent_store(self, resource, rows):
        return MemoryStore(resource, rows)

    def connect(self, rows):
        return fake(Catalog, seed={'Product': rows}, actions=ACTIONS).client()

    def connect_async(self, rows):
        pytest.importorskip('httpcore')
        return fake(Catalog, seed={'Product': rows}, actions=ACTIONS).async_client()


class TestDjangoStore(OnTheTestDatabase, StoreConformance):
    def make_store(self, resource, rows):
        return django_store(rows)


class WithItsOwnConnections(DjangoStore):
    """Leaves no connection open behind the thread that made it, as the end of
    a request does; the test database could not be dropped."""

    def get(self, pk):
        try:
            return super().get(pk)
        finally:
            self._let_go()

    def update(self, pk, values, expected=None):
        try:
            return super().update(pk, values, expected)
        finally:
            self._let_go()

    @staticmethod
    def _let_go():
        if threading.current_thread() is not threading.main_thread():
            connections.close_all()


@pytest.mark.skipif(not POSTGRES_URL, reason='threads of the ORM need a real server: '
                                             'REMOTE_TEST_POSTGRES_URL names no PostgreSQL')
def test_thirty_simultaneous_actions_over_the_orm_confirm_ten(transactional_db, settings):
    # What TestDjangoStore has to skip on an in-memory SQLite.
    settings.USE_TZ = True

    class Row(StoreConformance):
        def make_concurrent_store(self, resource, rows):
            django_store(rows)
            return WithItsOwnConnections(PRODUCT, Tabla.objects.all())
    Row().test_thirty_simultaneous_actions_on_ten_units_confirm_ten()


class TestDjangoStoreOnATableWithOtherNames(OnTheTestDatabase, StoreConformance):
    """The whole suite with ``sources=``: every column has another name, and the
    model has a ``sku`` that is not the contract's."""
    NAMES = {'id': 'number', 'sku': 'code', 'name': 'title', 'price': 'cost', 'stock': 'units',
             'active': 'on_sale', 'created': 'since', 'status': 'state', 'tags': 'labels',
             'address': 'place'}

    def make_store(self, resource, rows):
        seed_model(Listing, [{self.NAMES[name]: value for name, value in row.items()}
                             for row in rows])
        return DjangoStore(PRODUCT, Listing.objects, sources=self.NAMES)


class TestSQLAlchemyStore(StoreConformance):
    @pytest.fixture(autouse=True)
    def _file(self, tmp_path):
        self.tmp_path = tmp_path

    def make_store(self, resource, rows):
        return sqlalchemy_store(rows)

    def make_concurrent_store(self, resource, rows):
        return sqlalchemy_store(rows, path=self.tmp_path / 'contention.sqlite3')


class TestSQLAlchemyStoreOnATableFromTheContract(StoreConformance):
    """The whole suite on the table ``table_for`` declares: what it
    builds is a table the store serves exactly as a hand-written one."""

    @pytest.fixture(autouse=True)
    def _file(self, tmp_path):
        self.tmp_path = tmp_path

    def make_store(self, resource, rows):
        return sqlalchemy_store(rows, from_the_contract=True)

    def make_concurrent_store(self, resource, rows):
        return sqlalchemy_store(rows, path=self.tmp_path / 'contention.sqlite3',
                                from_the_contract=True)


# --- the doors, over memory --------------------------------------------------------

class TestASGI(AdapterConformance):
    """``asgi_app()``, mounted below a path as uvicorn's ``--root-path`` does.

    The default ``run_sync``: each handler call in a thread, as in production.
    """
    interface = 'asgi'
    mount = MOUNT

    def make_app(self, service, stores, actions):
        return asgi_app(service, stores, anonymous=True, actions=actions)


class TestWSGI(AdapterConformance):
    interface = 'wsgi'
    mount = MOUNT

    def make_app(self, service, stores, actions):
        return wsgi_app(service, stores, anonymous=True, actions=actions)


@pytest.mark.fastapi       # CI's FastAPI job runs it, from its floor up
class TestFastAPI(AdapterConformance):
    """The router, mounted by ``include_router``'s prefix, not by a root path."""
    interface = 'asgi'
    prefix = MOUNT

    def make_app(self, service, stores, actions):
        from fastapi import FastAPI

        from remote_framework.fastapi import contract_router
        app = FastAPI()
        app.include_router(contract_router(service, stores, anonymous=True, actions=actions),
                           prefix=self.prefix)
        return app


@pytest.mark.flask
class TestFlask(AdapterConformance):
    """The blueprint, under a ``url_prefix``, in an app a WSGI server runs."""
    interface = 'wsgi'
    prefix = MOUNT

    def make_app(self, service, stores, actions):
        from flask import Flask

        from remote_framework.flask import contract_blueprint
        app = Flask(__name__)
        app.register_blueprint(contract_blueprint(service, stores, anonymous=True,
                                                  actions=actions), url_prefix=self.prefix)
        return app


class TestDRF(OnTheTestDatabase, AdapterConformance):
    """``serve()``: DRF views over a Django table, reached through Django's
    test client -- Django's own WSGI handler would close the test's
    connection after each request."""
    prefix = MOUNT

    def make_store(self, resource, rows):
        return django_store(rows)

    def make_app(self, service, stores, actions):
        urls = types.ModuleType('conformance_urls')
        urls.urlpatterns = [path(self.prefix.lstrip('/') + '/', include(
            serve(service, actions=actions, Product=Tabla.objects.all())))]
        self.settings.ROOT_URLCONF = urls
        return Client()

    def calls(self, app):
        def call(method, target, query, headers, body):
            send = getattr(app, method.lower())
            url = target + (f'?{query}' if query else '')
            # The client's own headers, as a real server would see them.
            extra = {name: value for name, value in headers.items()
                     if name.lower() not in ('content-type', 'content-length', 'host')}
            response = (send(url, headers=extra) if method in ('GET', 'DELETE')
                        else send(url, body, content_type='application/json', headers=extra))
            return response.status_code, dict(response.headers), response.content
        return call, None


# --- the doors, over a database ------------------------------------------------------

class TestWSGIOverDjango(OnTheTestDatabase, TestWSGI):
    def make_store(self, resource, rows):
        return django_store(rows)


class TestWSGIOverSQLAlchemy(TestWSGI):
    def make_store(self, resource, rows):
        return sqlalchemy_store(rows)


class TestASGIOverSQLAlchemy(TestASGI):
    # Not ASGI over Django: the door runs a store in a worker thread, whose
    # connection cannot see the test transaction's rows on an in-memory
    # SQLite. The door is the same code over any store: memory above, and
    # SQLAlchemy here, where the thread is real.
    def make_store(self, resource, rows):
        return sqlalchemy_store(rows)


class TestFastAPIOverSQLAlchemy(TestFastAPI):
    def make_store(self, resource, rows):
        return sqlalchemy_store(rows)


# --- an asynchronous store, on its own and behind each door that awaits -----------------

class TestAsyncMemoryStore(AsyncStoreConformance):
    durable_messages = False

    def make_store(self, resource, rows):
        return AsyncMemoryStore(resource, rows)


class TestASGIOverAnAsyncStore(TestASGI):
    def make_store(self, resource, rows):
        return AsyncMemoryStore(resource, rows)


class TestFastAPIOverAnAsyncStore(TestFastAPI):
    def make_store(self, resource, rows):
        return AsyncMemoryStore(resource, rows)


class TestAsyncSQLAlchemyStore(AsyncStoreConformance):
    @pytest.fixture(autouse=True)
    def _engines(self, _loop, tmp_path):
        self.tmp_path = tmp_path
        self.stores = []
        yield
        # On the loop that opened them, before it stops: a pool closed from
        # another loop, or not at all, leaves aiosqlite's threads running.
        for store in self.stores:
            self.run(store.engine.dispose())

    async def make_store(self, resource, rows):
        store = await async_sqlalchemy_store(self.tmp_path / f'{len(self.stores)}.sqlite3',
                                             rows)
        self.stores.append(store)
        return store


class TestASGIOverAsyncSQLAlchemy(TestASGI):
    @pytest.fixture(autouse=True)
    def _file(self, tmp_path):
        self.tmp_path = tmp_path

    def make_store(self, resource, rows):
        return unpooled_async_sqlalchemy_store(self.tmp_path / 'door.sqlite3', rows)


class TestFastAPIOverAsyncSQLAlchemy(TestFastAPI):
    @pytest.fixture(autouse=True)
    def _file(self, tmp_path):
        self.tmp_path = tmp_path

    def make_store(self, resource, rows):
        return unpooled_async_sqlalchemy_store(self.tmp_path / 'door.sqlite3', rows)


# --- a key still in use, at every door -------------------------------------------------

class AlwaysRunning:
    """An idempotency store in which every key is held by a request still running."""

    def begin(self, key, fingerprint):
        return 'running', None

    def finish(self, key, fingerprint, result):
        pass

    def abandon(self, key):
        pass


DOORS = [TestASGI, TestWSGI, pytest.param(TestFastAPI, marks=pytest.mark.fastapi),
         pytest.param(TestFlask, marks=pytest.mark.flask), TestDRF]


@pytest.mark.parametrize('door', DOORS, ids=lambda door: door.__name__)
def test_every_door_says_when_to_ask_again_for_a_key_still_in_use(door, db, settings):
    # The 409 of a key whose first request is still
    # running carries Retry-After, which is what the client's retry policy
    # reads to tell it from a Conflict, whichever door served it. The public
    # battery cannot ask this: the idempotency store is a setting.
    settings.USE_TZ = True
    settings.REMOTE_MODEL_IDEMPOTENCY_STORE = f'{__name__}.AlwaysRunning'
    settings.REMOTE_MODEL_IDEMPOTENCY_WAIT = 0
    row = door()
    row.settings = settings
    call = row._calls(rows())[0]
    target = urlsplit(f'{row.base_url}/{Catalog.__remote_contract__.version}/products/').path
    status, headers, _ = call('POST', target, '', {
        'Content-Type': 'application/json', 'Idempotency-Key': 'created-g-1'}, b'{"sku": "G-1"}')
    assert status == 409
    assert {k.lower(): v for k, v in headers.items()}['retry-after'] == '1'
