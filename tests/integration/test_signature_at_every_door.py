"""One signed request, at each door that can check it.

The signature is checked in one place and handed its request by seven: each
door rebuilds the path from what its server gives it, and reads the headers its
own way. A request the library's own client signed has to pass at all of them,
and one changed on the way at none.
"""
import asyncio
import threading
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest
import requests
from django.core.handlers.wsgi import WSGIRequest
from django.http import HttpResponse
from django.test import override_settings

from remote_framework import Field, Resource, action, contract_of, service
from remote_framework.asgi import RemoteSignatureMiddleware as ASGISignature
from remote_framework.asgi import asgi_app
from remote_framework.binding.rest import item_url
from remote_framework.client import client
from remote_framework.conformance._wire import asgi_call, blocking, wsgi_call
from remote_framework.exceptions import RemoteAuthenticationError, RemoteNotFound
from remote_framework.handler import MemoryStore
from remote_framework.middleware import RemoteSignatureMiddleware as DjangoSignature
from remote_framework.serving import signed
from remote_framework.signing import (
    SIGNATURE_HEADER,
    SIGNATURE_V2_HEADER,
    TIMESTAMP_HEADER,
    RequestSigner,
    sign,
)
from remote_framework.testing import fake
from remote_framework.wire import UNCHANGED_HEADER
from remote_framework.wsgi import RemoteSignatureMiddleware as WSGISignature
from remote_framework.wsgi import wsgi_app

SECRET = 'a-long-random-secret-for-shop-to-catalog'
KEYS = {'shop': SECRET}
KEY = 'Idempotency-Key'
#: Record keys a URL cannot hold as they are, and some it can.
NAMES = ['DRILL', 'DRILL 8mm', 'CAFÉ', 'ana@example.com', 'a+b', '100%', 'a:b', 'a?b',
         'a#b', 'a%2Fb', 'a&b;c=1']


@service(name='catalog', version='v1')
class Catalog:
    class Product(Resource, operations=['list', 'get', 'create', 'update']):
        sku: str = Field(pk=True, read_only=False)
        name: str = Field(max_length=100)

        @action(idempotent=True)
        def charge(self, amount: int) -> 'Catalog.Product': ...


class Shop:
    """The stores and the action every contract door serves, and what ran."""

    def __init__(self):
        self.runs = []
        self.stores = {'Product': MemoryStore(contract_of(Catalog).resource('Product'), [
            {'sku': name, 'name': 'x'} for name in [*NAMES, 'a/b', '/DRILL']])}
        self.actions = {'Product': {'charge': self.charge}}

    def charge(self, record, amount):
        self.runs.append(amount)
        return {}

    def door(self, factory, **who):
        return factory(Catalog, self.stores, actions=self.actions, **who)


# --- the doors --------------------------------------------------------------------

def a_wsgi_door(shop):
    return wsgi_call(shop.door(wsgi_app, authenticate=signed(KEYS)))


def an_asgi_door(shop):
    return blocking(asgi_call(shop.door(asgi_app, authenticate=signed(KEYS))))


def the_wsgi_middleware(shop):
    return wsgi_call(WSGISignature(shop.door(wsgi_app, anonymous=True)))


def the_asgi_middleware(shop):
    return blocking(asgi_call(ASGISignature(shop.door(asgi_app, anonymous=True))))


def fastapis_dependency(shop):
    fastapi = pytest.importorskip('fastapi')
    from remote_framework import fastapi as adapter
    app = fastapi.FastAPI()
    app.include_router(shop.door(adapter.contract_router, dependencies=[
        fastapi.Depends(adapter.signed(KEYS))]))
    return blocking(asgi_call(app))


def flasks_before_request(shop):
    flask = pytest.importorskip('flask')
    from remote_framework import flask as adapter
    app = flask.Flask(__name__)
    app.register_blueprint(shop.door(adapter.contract_blueprint,
                                     before_request=[adapter.signed(KEYS)]))
    return wsgi_call(app)


def flasks_blueprint(shop):
    flask = pytest.importorskip('flask')
    from remote_framework import flask as adapter
    app = flask.Flask(__name__)
    app.register_blueprint(shop.door(adapter.contract_blueprint, authenticate=signed(KEYS)))
    return wsgi_call(app)


DOORS = [a_wsgi_door, an_asgi_door, the_wsgi_middleware, the_asgi_middleware,
         pytest.param(fastapis_dependency, marks=pytest.mark.fastapi),
         pytest.param(flasks_before_request, marks=pytest.mark.flask),
         pytest.param(flasks_blueprint, marks=pytest.mark.flask)]


def djangos_middleware(shop):
    """In front of a view that answers any path: what is asked is what gets through."""
    middleware = DjangoSignature(lambda request: HttpResponse('ok'))

    def app(environ, start_response):
        response = middleware(WSGIRequest(environ))
        start_response(f'{response.status_code} {response.reason_phrase}',
                       list(response.items()))
        return [response.content]
    return wsgi_call(app)


@pytest.fixture(autouse=True)
def signing_keys():
    with override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS):
        yield


@pytest.fixture
def shop():
    return Shop()


@pytest.fixture
def door(request, shop):
    return request.param(shop)


every_door = pytest.mark.parametrize('door', [*DOORS, djangos_middleware], indirect=True)
every_contract_door = pytest.mark.parametrize('door', DOORS, indirect=True)


# --- the caller -------------------------------------------------------------------

def prepared(method, path, json=None, headers=None):
    """A request as the synchronous client puts it on the wire: ``requests`` spells
    the URL, and the signer signs what it made of it."""
    request = requests.Request(method, f'http://catalog.test{path}', json=json,
                               headers=headers or {}).prepare()
    return RequestSigner(SECRET, key_id='shop')(request)


def status(door, request, target=None, **changed):
    """The status of ``request``, with ``changed`` headers changed on the way
    (``None``: removed), and sent to ``target`` instead of where it was going."""
    path, _, query = (target or request.path_url).partition('?')
    headers = {**request.headers, **{name.replace('_', '-'): value
                                     for name, value in changed.items()}}
    headers = {name: value for name, value in headers.items() if value is not None}
    return door(request.method, path, query, headers, request.body or b'')[0]


def on_the_first_version(request, timestamp=None):
    """The same request from a caller that has not been upgraded."""
    timestamp = timestamp or request.headers[TIMESTAMP_HEADER]
    del request.headers[SIGNATURE_V2_HEADER]
    request.headers.update({
        TIMESTAMP_HEADER: timestamp, 'X-Signature-Nonce': 'bm9uY2U',
        SIGNATURE_HEADER: 'v1=' + sign(SECRET, request.method, request.path_url, timestamp,
                                       'bm9uY2U', request.body)})
    return request


class TestTheKeyOfARecord:
    @every_door
    @pytest.mark.parametrize('name', NAMES)
    @pytest.mark.parametrize('version', ['upgraded', 'not upgraded'])
    def test_any_key_the_client_can_send_is_served(self, door, name, version):
        request = prepared('GET', item_url('', 'v1/products/', name))
        if version == 'not upgraded':
            on_the_first_version(request)

        assert status(door, request) == 200

    @every_door
    @pytest.mark.parametrize('version', ['upgraded', 'not upgraded'])
    def test_a_caller_that_encodes_more_than_it_has_to_is_served(self, door, version):
        request = prepared('GET', '/v1/products/a%3Ab/')
        if version == 'not upgraded':
            on_the_first_version(request)

        assert status(door, request) == 200

    # A server hands "%2F" over as "/", so no door can tell it from the end of
    # the key. The record is not found, and no other one is served for it.
    @every_contract_door
    @pytest.mark.parametrize('name', ['a/b', '/DRILL', 'x/../DRILL', 'DRILL/charge'])
    def test_a_key_with_a_slash_reaches_no_other_record(self, door, name):
        request = prepared('GET', item_url('', 'v1/products/', name))

        assert status(door, request) in (404, 405)

    @every_door
    def test_a_path_that_swallows_the_query_string_is_refused(self, door):
        request = prepared('GET', '/v1/products/?limit=1')

        # 307: FastAPI's router asks for the slash the path lacks, before any
        # dependency runs, and nothing is served.
        assert status(door, request, target='/v1/products/%3Flimit=1') in (401, 307)

    @every_door
    @pytest.mark.parametrize('target', ['/v1/products/?limit=2', '/v1/products/',
                                        '/v1/products/?limit=1&limit=2',
                                        '/v1/products/?limit=1#&limit=2'])
    def test_a_query_string_changed_on_the_way_is_refused(self, door, target):
        assert status(door, prepared('GET', '/v1/products/?limit=1'), target=target) == 401


class TestAWriteThatRunsOnce:
    def charge(self, **kwargs):
        return prepared('POST', '/v1/products/DRILL/charge/', json={'amount': 5},
                        headers={KEY: 'order-41'}, **kwargs)

    @every_contract_door
    def test_the_retry_of_a_charge_whose_key_was_changed_charges_once(self, door, shop):
        assert status(door, self.charge(), Idempotency_Key='another') == 401
        assert status(door, self.charge()) == 200
        assert status(door, self.charge()) == 200

        assert shop.runs == [5]

    @every_door
    @pytest.mark.parametrize('changed', [
        {'Idempotency_Key': 'another'}, {'Idempotency_Key': None},
        {'Idempotency_Key': 'another', 'X_Signature_V2': None},
    ], ids=['changed', 'removed', 'changed without the signature that covers it'])
    def test_it_is_refused_with_another_key(self, door, changed):
        assert status(door, self.charge(), **changed) == 401

    @every_door
    def test_a_caller_not_yet_upgraded_is_served(self, door):
        assert status(door, on_the_first_version(self.charge())) == 200


class TestAnUpdateOnACondition:
    @every_door
    def test_the_condition_cannot_be_dropped_on_the_way(self, door):
        def update():
            return prepared('PATCH', '/v1/products/DRILL/', json={'name': 'y'},
                            headers={UNCHANGED_HEADER: '{"name": "x"}'})

        assert status(door, update(), X_Remote_If_Unchanged=None) == 401
        assert status(door, update()) == 200


class TestWhatIsNotASignature:
    @every_door
    @pytest.mark.parametrize('version', ['upgraded', 'not upgraded'])
    def test_one_that_is_not_ascii_is_a_401(self, door, version):
        request = prepared('GET', '/v1/products/DRILL/')
        if version == 'not upgraded':
            on_the_first_version(request)

        assert status(door, request, X_Signature='v1=é', **(
            {'X_Signature_V2': 'v2=é'} if version == 'upgraded' else {})) == 401

    @every_door
    def test_a_timestamp_that_is_no_moment_in_time_is_a_401(self, door):
        request = on_the_first_version(prepared('GET', '/v1/products/DRILL/'),
                                       timestamp='nan')

        assert status(door, request) == 401


class TestTheFake:
    """What a test reads from the fake is what the service would answer."""

    @pytest.mark.parametrize('name', NAMES)
    def test_it_reads_any_key(self, name):
        with fake(Catalog, seed={'Product': [{'sku': name, 'name': 'x'}]},
                  actions={'Product': {'charge': lambda record, amount: {}}}) as served:
            assert served.client().Product.get(name).sku == name
            assert served.calls[-1].path == f'/v1/products/{name}/'


class _Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        """Silence."""


class TestOverASocket:
    """The generated client and a server, both real, with the keys above."""

    @pytest.fixture
    def catalog(self, shop):
        server = make_server('127.0.0.1', 0, shop.door(wsgi_app, authenticate=signed(KEYS)),
                             handler_class=_Quiet)
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        section = {'url': f'http://127.0.0.1:{server.server_port}', 'signing_key': SECRET,
                   'signing_key_id': 'shop', 'max_retries': 0}
        with override_settings(REMOTE_MODEL_SECURITY_PROFILE='dev',
                               REMOTE_SERVICES={'catalog': section}):
            yield client(Catalog)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    @pytest.mark.parametrize('name', NAMES)
    def test_the_synchronous_client_reads_any_key(self, catalog, name):
        assert catalog.Product.get(name).sku == name

    @pytest.mark.parametrize('name', NAMES)
    def test_the_asynchronous_client_reads_any_key(self, catalog, name):
        pytest.importorskip('httpcore')

        async def read():
            remote = client(Catalog, asynchronous=True)
            try:
                return await remote.Product.aget(name)
            finally:
                await remote.backend.aclose()

        assert asyncio.run(read()).sku == name

    @pytest.mark.parametrize('name', NAMES)
    def test_it_writes_and_acts_on_any_key(self, catalog, shop, name):
        assert catalog.Product.update(name, name='y').sku == name
        assert catalog.Product.charge(name, amount=5).sku == name
        written = [row['sku'] for row in shop.stores['Product'].records() if row['name'] == 'y']
        assert written == [name]

    @pytest.mark.parametrize('name', ['x/../DRILL', '/DRILL', '//127.0.0.1:1/x',
                                      'http://127.0.0.1:1/x', '..', '.', '', None])
    def test_a_key_never_says_where_the_request_goes(self, catalog, shop, name):
        # Of another record or of another host, it would carry this caller's
        # credentials there. Not found, by the service that was asked.
        with pytest.raises(RemoteNotFound):
            catalog.Product.get(name)
        with pytest.raises(RemoteNotFound):
            catalog.Product.update(name, name='y')
        assert all(row['name'] == 'x' for row in shop.stores['Product'].records())

    def test_a_keyed_write_and_a_conditional_one_go_through(self, catalog, shop):
        catalog.Product.charge('DRILL', amount=5, idempotency_key='order-41')
        catalog.Product.charge('DRILL', amount=5, idempotency_key='order-41')
        catalog.Product.update('DRILL', name='y', if_unchanged={'name': 'x'})

        assert shop.runs == [5] and catalog.Product.get('DRILL').name == 'y'


class TestGRPC:
    @pytest.fixture
    def served(self, shop):
        pytest.importorskip('grpc')
        from remote_framework.binding.protobuf import make_lock
        from remote_framework.grpc_server import grpc_server
        lock = make_lock(Catalog)
        with override_settings(REMOTE_MODEL_SECURITY_PROFILE='dev'):
            server = shop.door(grpc_server, address='127.0.0.1:0', authenticate=signed(KEYS),
                               lock=lock)
            section = {'url': f'grpc://127.0.0.1:{server.port}', 'signing_key': SECRET,
                       'signing_key_id': 'shop', 'max_retries': 0, 'protobuf_lock': lock}
            with override_settings(REMOTE_SERVICES={'catalog': section}):
                yield client(Catalog)
            server.stop(None).wait()

    @pytest.mark.parametrize('name', ['a/b', 'a?b', 'DRILL 8mm'])
    def test_it_reads_any_key_a_slash_included(self, served, name):
        # The key travels in the message, not in a URL.
        assert served.Product.get(name).sku == name

    def test_a_key_changed_on_the_way_is_refused_and_the_retry_charges_once(
            self, served, shop, monkeypatch):
        from remote_framework.backends.grpc_backend import GrpcTransport
        honest = GrpcTransport.metadata

        def on_the_way(transport, *args):
            return tuple((name, 'another' if name == KEY.lower() else value)
                         for name, value in honest(transport, *args))

        def charge():
            served.Product.charge('DRILL 8mm', amount=5, idempotency_key='order-41')

        monkeypatch.setattr(GrpcTransport, 'metadata', on_the_way)
        with pytest.raises(RemoteAuthenticationError):
            charge()
        monkeypatch.setattr(GrpcTransport, 'metadata', honest)
        charge()
        charge()

        assert shop.runs == [5]
