"""A Django connection behind a door that is not Django's.

Django closes what died, and what outlived ``CONN_MAX_AGE``, when a request of
its own starts and ends. These doors serve no such request, so a thread that
stayed kept a dead connection for ever.
"""
import asyncio
import contextlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection, connections, transaction
from django.db.backends.sqlite3 import base

from remote_framework import Field, Resource, client, contract_of, service
from remote_framework.asgi import asgi_app
from remote_framework.handler import MemoryStore
from remote_framework.serving import ContractApp, Request
from remote_framework.testing import fake
from remote_framework.wsgi import wsgi_app
from tests.databases import POSTGRES_URL

pytestmark = pytest.mark.django_db(transaction=True)


@service(name='cajas', version='v1')
class Cajas:
    class Caja(Resource, operations=['get']):
        id: int = Field(pk=True)


class Orm(MemoryStore):
    """A store of one's own that uses Django's connection."""

    def __init__(self):
        super().__init__(contract_of(Cajas).resource('Caja'), [{'id': 1}])

    def get(self, pk):
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
        return super().get(pk)


class Database:
    """What the threads open, and a restart that kills all of it."""

    def __init__(self):
        self.opened, self.dead = [], set()

    def restart(self):
        self.dead = {id(one) for one in self.opened}


class PostgreSQL(Database):
    """The same, and nothing pretended: the server ends each connection."""

    def restart(self):
        import psycopg
        settings = connection.settings_dict
        pids = [one.info.backend_pid for one in self.opened if not one.closed]
        with psycopg.connect(host=settings['HOST'], port=settings['PORT'], user=settings['USER'],
                             password=settings['PASSWORD'], dbname='postgres') as other:
            other.execute('SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity '
                          'WHERE pid = ANY(%s)', [pids])


@pytest.fixture
def database(monkeypatch):
    if POSTGRES_URL:
        yield from on_postgresql(monkeypatch)
        return
    kept = Database()
    # The tables of the test database live in memory, and as long as somebody has it
    # open. These tests close connections, so this one stays for all of them.
    connection.ensure_connection()
    keeper = base.Database.connect(**{
        **connection.get_connection_params(), 'check_same_thread': False})
    open_, execute = base.DatabaseWrapper.get_new_connection, base.SQLiteCursorWrapper.execute

    def opened(self, params):
        kept.opened.append(open_(self, params))
        return kept.opened[-1]

    def executed(self, *args, **kwargs):
        if id(self.connection) in kept.dead:
            raise sqlite3.OperationalError('server closed the connection unexpectedly')
        return execute(self, *args, **kwargs)
    monkeypatch.setattr(base.DatabaseWrapper, 'get_new_connection', opened)
    monkeypatch.setattr(base.SQLiteCursorWrapper, 'execute', executed)
    monkeypatch.setattr(base.DatabaseWrapper, 'is_usable',
                        lambda self: id(self.connection) not in kept.dead)
    # Django keeps an in-memory database open whatever is asked.
    monkeypatch.setattr(base.DatabaseWrapper, 'is_in_memory_db', lambda self: False)
    yield kept
    connection.close()
    monkeypatch.undo()
    connection.ensure_connection()
    keeper.close()
    assert 'serverapp_producto' in connection.introspection.table_names()


def on_postgresql(monkeypatch):
    kept = PostgreSQL()
    wrapper = type(connections['default'])
    open_ = wrapper.get_new_connection

    def opened(self, params):
        kept.opened.append(open_(self, params))
        return kept.opened[-1]
    connection.ensure_connection()              # the test's own, which no restart is about
    monkeypatch.setattr(wrapper, 'get_new_connection', opened)
    yield kept
    connection.close()
    # A thread of the gRPC server may still hold one, and the test database could
    # not be dropped.
    kept.restart()


def through_wsgi(thread):
    app = wsgi_app(Cajas, {'Caja': Orm()}, anonymous=True)

    def call():
        said = []
        thread.submit(lambda: b''.join(app(
            {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/v1/cajas/1/'},
            lambda status, headers, *_: said.append(status)))).result(10)
        return said[0].startswith('200')
    return call


def through_asgi(thread):
    async def run_sync(function, *args):
        return await asyncio.get_running_loop().run_in_executor(thread, function, *args)
    app = asgi_app(Cajas, {'Caja': Orm()}, anonymous=True, run_sync=run_sync)

    def call():
        sent = []

        async def receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}

        async def send(message):
            sent.append(message)
        asyncio.run(app({'type': 'http', 'method': 'GET', 'path': '/v1/cajas/1/',
                         'headers': []}, receive, send))
        return sent[0]['status'] == 200
    return call


def through_flask(thread):
    from flask import Flask

    from remote_framework.flask import contract_blueprint
    app = Flask(__name__)
    app.register_blueprint(contract_blueprint(Cajas, {'Caja': Orm()}, anonymous=True))
    return lambda: thread.submit(
        lambda: app.test_client().get('/v1/cajas/1/').status_code).result(10) == 200


@contextlib.contextmanager
def through_fastapi():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from remote_framework.fastapi import contract_router
    app = FastAPI()
    app.include_router(contract_router(Cajas, {'Caja': Orm()}, anonymous=True))
    app.get('/forget')(connections.close_all)       # in the thread the calls ran in
    # One loop for all the calls, so that Starlette reuses its thread.
    with TestClient(app) as http:
        yield lambda: http.get('/v1/cajas/1/').status_code == 200
        http.get('/forget')


@pytest.fixture(params=['grpc', 'wsgi', 'asgi', pytest.param('flask', marks=pytest.mark.flask),
                        pytest.param('fastapi', marks=pytest.mark.fastapi)])
def call(request, database):
    """Ask for the record through a door whose calls all run in one thread."""
    if request.param == 'fastapi':
        with through_fastapi() as ask:
            yield ask
        return
    if request.param != 'grpc':
        with ThreadPoolExecutor(1) as thread:
            yield {'wsgi': through_wsgi, 'asgi': through_asgi,
                   'flask': through_flask}[request.param](thread)
            thread.submit(connections.close_all).result(10)
        return
    pytest.importorskip('grpc')
    from remote_framework.backends.grpc_backend import GrpcBackend
    from remote_framework.binding.protobuf import make_lock
    from remote_framework.exceptions import RemoteServerError
    from remote_framework.grpc_server import grpc_server
    lock = make_lock(Cajas)
    server = grpc_server(Cajas, {'Caja': Orm()}, '127.0.0.1:0', anonymous=True, lock=lock,
                         max_workers=1)
    remote = client(Cajas, backend=GrpcBackend(
        Cajas, f'grpc://127.0.0.1:{server.port}', lock=lock, auth_method='none', max_retries=0))

    def ask():
        try:
            return remote.Caja.objects.get(id=1).id == 1
        except RemoteServerError:
            return False
    yield ask
    server.stop(0).wait(10)


def test_the_calls_after_a_restart_of_the_database_are_served(call, database):
    assert call()
    database.restart()
    assert [call(), call()] == [True, True]


def test_a_connection_kept_open_costs_one_call_and_not_every_one(call, database, monkeypatch):
    # CONN_MAX_AGE = None, without CONN_HEALTH_CHECKS: Django's own bargain.
    monkeypatch.setitem(connections.settings['default'], 'CONN_MAX_AGE', None)
    assert [call(), call(), call()] == [True] * 3
    assert len(database.opened) == 1
    database.restart()
    assert [call(), call(), call()] == [False, True, True]


def test_a_connection_kept_open_is_asked_before_it_is_used(call, database, monkeypatch):
    monkeypatch.setitem(connections.settings['default'], 'CONN_MAX_AGE', None)
    monkeypatch.setitem(connections.settings['default'], 'CONN_HEALTH_CHECKS', True)
    assert [call(), call()] == [True] * 2
    assert len(database.opened) == 1
    database.restart()
    assert [call(), call()] == [True, True]


@pytest.mark.parametrize('path', ['/v1/cajas/1/', '/_ready'])
def test_a_transaction_that_is_open_keeps_its_connection(path, database):
    # What a TestCase is in for the whole of a test: closed here, the rest of
    # the test would find its transaction gone.
    from remote_framework.server import DjangoStore
    from tests.serverapp.models import Producto

    @service(name='tienda', version='v1')
    class Tienda:
        class Producto(Resource, operations=['get']):
            id: int = Field(pk=True)
    app = (ContractApp(Cajas, {'Caja': Orm()}, anonymous=True) if path != '/_ready' else
           ContractApp(Tienda, {'Producto': DjangoStore(Tienda.Producto, Producto.objects)},
                       anonymous=True))
    with transaction.atomic():
        held = connection.connection
        assert app.serve(Request('GET', path)).status == 200
        assert connection.connection is held and not connection.needs_rollback


@pytest.mark.parametrize('max_age', [0, 60, None])
def test_a_door_that_uses_no_database_asks_for_none(max_age, database, monkeypatch):
    # pytest-django refuses the database to a test that did not ask for it, and
    # the connection of an earlier test may still be open.
    connection.close()
    monkeypatch.setitem(connections.settings['default'], 'CONN_MAX_AGE', max_age)
    connection.ensure_connection()

    def refused(self):
        raise RuntimeError('Database access not allowed')
    monkeypatch.setattr(type(connections['default']), 'ensure_connection', refused)
    app = ContractApp(Cajas, {'Caja': MemoryStore(contract_of(Cajas).resource('Caja'),
                                                  [{'id': 1}])}, anonymous=True)
    assert app.serve(Request('GET', '/v1/cajas/1/')).status == 200


def test_a_fake_leaves_the_connection_of_the_code_it_is_called_from(database):
    connection.close()
    connection.ensure_connection()
    held = connection.connection
    with fake(Cajas, {'Caja': [{'id': 1}]}) as served:
        assert served.client().Caja.objects.get(id=1).id == 1
    assert connection.connection is held
