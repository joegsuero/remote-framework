"""Every server, store and fake of this package, through the public suite.

The conformance suite of the plan (``docs/PLAN_FRAMEWORK_MICROSERVICIOS.md``
§3.5) is :mod:`remote_framework.conformance` since ADR-036: the exam a third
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
import types
from urllib.parse import urlsplit

import pytest
from django.conf import settings as django_settings
from django.test import Client
from django.urls import include, path

from remote_framework.asgi import asgi_app
from remote_framework.conformance import (
    ACTIONS,
    PRODUCTO,
    AdapterConformance,
    Catalogo,
    Direccion,
    StoreConformance,
    cerrar,
    destino,
    rows,
)
from remote_framework.handler import MemoryStore
from remote_framework.server import DjangoStore, serve
from remote_framework.testing import fake
from remote_framework.wsgi import wsgi_app
from tests.serverapp.models import Producto as Tabla

# What other test modules import from here.
__all__ = ['ACTIONS', 'MOUNT', 'PRODUCTO', 'Catalogo', 'Direccion', 'cerrar', 'destino',
           'django_store', 'rows', 'sqlalchemy_store']

MOUNT = urlsplit(django_settings.REMOTE_MODEL_BASE_URL).path.rsplit('/v1', 1)[0]   # /api


# --- the stores -----------------------------------------------------------------

def sqlalchemy_store(seed=None, url='sqlite://'):
    """The rows in a SQLAlchemy table, on its own SQLite database."""
    import sqlalchemy as sa
    from sqlalchemy.pool import StaticPool

    from remote_framework.sqlalchemy_store import SQLAlchemyStore

    if url == 'sqlite://':
        # One connection shared by every thread: the ASGI door runs the store
        # in a worker thread, and an in-memory database is per connection.
        engine = sa.create_engine(url, poolclass=StaticPool,
                                  connect_args={'check_same_thread': False})
    else:
        # Real threads at once need real connections, which SQLite allows
        # only on a file.
        engine = sa.create_engine(url, connect_args={'check_same_thread': False,
                                                     'timeout': 30})
    metadata = sa.MetaData()
    table = sa.Table(
        'productos', metadata,
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('sku', sa.String(20), unique=True, nullable=False),
        sa.Column('nombre', sa.String(100), nullable=False),
        # SQLite keeps a Numeric as a float: fine for these fifteen digits.
        sa.Column('precio', sa.Numeric(20, 10, asdecimal=True), nullable=False),
        sa.Column('stock', sa.Integer, nullable=True),
        sa.Column('activo', sa.Boolean, nullable=False),
        sa.Column('alta', sa.DateTime, nullable=False),    # UTC, no time zone
        sa.Column('estado', sa.String(10), nullable=False),
        sa.Column('etiquetas', sa.JSON, nullable=False),
        sa.Column('envio', sa.JSON, nullable=True))
    metadata.create_all(engine)
    store = SQLAlchemyStore(Catalogo.Producto, table, engine)
    for row in (rows() if seed is None else seed):
        store.create(row)
    return store


def django_store(seed):
    for row in seed:
        Tabla.objects.create(**row)
    return DjangoStore(PRODUCTO, Tabla.objects.all())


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
    """``fake(Catalogo)``: a MemoryStore behind the contract's server, in
    process. Its store passes the store tests; the battery reaches it through
    ``fake()`` itself, the plan's acceptance test for task 2.5."""
    durable_messages = False

    def make_store(self, resource, rows):
        return MemoryStore(resource, rows)

    def make_concurrent_store(self, resource, rows):
        return MemoryStore(resource, rows)

    def connect(self, rows):
        return fake(Catalogo, seed={'Producto': rows}, actions=ACTIONS).client()

    def connect_async(self, rows):
        pytest.importorskip('httpcore')
        return fake(Catalogo, seed={'Producto': rows}, actions=ACTIONS).async_client()


class TestDjangoStore(OnTheTestDatabase, StoreConformance):
    def make_store(self, resource, rows):
        return django_store(rows)


class TestSQLAlchemyStore(StoreConformance):
    @pytest.fixture(autouse=True)
    def _file(self, tmp_path):
        self.tmp_path = tmp_path

    def make_store(self, resource, rows):
        return sqlalchemy_store(rows)

    def make_concurrent_store(self, resource, rows):
        return sqlalchemy_store(rows, url=f'sqlite:///{self.tmp_path}/contention.sqlite3')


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
            serve(service, actions=actions, Producto=Tabla.objects.all())))]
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
