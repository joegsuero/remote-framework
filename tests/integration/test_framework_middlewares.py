"""The ASGI and WSGI middlewares in real apps: FastAPI, Starlette and Flask.

The same three middlewares, written once, give an app's own routes in each of
them what Django's give a Django view: the signature check, the request
context and the deadline. Each framework is skipped where it is not installed.
"""
import json
from decimal import Decimal

import pytest
from django.test import override_settings

from remote_framework import Field, Resource, contract_of, service
from remote_framework import asgi as asgi_middleware
from remote_framework import wsgi as wsgi_middleware
from remote_framework.context import current_caller, current_context
from remote_framework.deadlines import current_deadline
from remote_framework.handler import MemoryStore
from remote_framework.signing import RequestSigner

KEYS = {'pedidos': 's3cret'}


def signed(method, full_path, body=b''):
    return RequestSigner('s3cret', key_id='pedidos').headers_for(method, full_path, body)


def ambient():
    """What a route sees: who called, the correlation id, and the budget left."""
    budget = current_deadline()
    return {'caller': current_caller(), 'correlation_id': current_context().correlation_id,
            'deadline': None if budget is None else round(budget.remaining())}


def asgi_stack(app):
    """The three middlewares, signature outermost: it has to read the body first."""
    app = asgi_middleware.RemoteDeadlineMiddleware(app)
    app = asgi_middleware.RemoteContextMiddleware(app)
    return asgi_middleware.RemoteSignatureMiddleware(app)


def check_an_app_route(client):
    body = json.dumps({'nombre': 'eje'}).encode()
    headers = {**signed('POST', '/eco', body), 'Content-Type': 'application/json',
               'X-Correlation-Id': 'abc', 'X-Request-Deadline-Ms': '5000'}

    response = client.post('/eco', content=body, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {'received': {'nombre': 'eje'}, 'caller': 'pedidos',
                               'correlation_id': 'abc', 'deadline': 5}
    assert response.headers['X-Correlation-Id'] == 'abc'

    unsigned = client.post('/eco', content=body, headers={'Content-Type': 'application/json'})
    assert unsigned.status_code == 401 and 'not signed' in unsigned.json()['detail']


# Starlette is what FastAPI is built on, and moves with it: the FastAPI job
# runs this against the Starlette each FastAPI it tests brings (ADR-035).
@pytest.mark.fastapi
class TestStarlette:
    @pytest.fixture(autouse=True)
    def signing_keys(self):
        with override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS):
            yield

    def test_a_route_runs_signed_in_context_and_under_the_callers_budget(self):
        pytest.importorskip('httpx')
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route
        from starlette.testclient import TestClient

        async def eco(request):
            return JSONResponse({'received': await request.json(), **ambient()})

        app = asgi_stack(Starlette(routes=[Route('/eco', eco, methods=['POST'])]))
        check_an_app_route(TestClient(app))


@pytest.mark.fastapi
class TestFastAPI:
    @pytest.fixture(autouse=True)
    def signing_keys(self):
        with override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS):
            yield

    def fastapi(self):
        pytest.importorskip('fastapi')
        pytest.importorskip('httpx')
        from fastapi import FastAPI, Request
        from fastapi.testclient import TestClient
        return FastAPI, Request, TestClient

    def test_a_route_runs_signed_in_context_and_under_the_callers_budget(self):
        FastAPI, Request, TestClient = self.fastapi()
        app = FastAPI()

        @app.post('/eco')
        async def eco(request: Request):
            # request.state.remote_caller: what FastAPI's own signed() leaves.
            assert request.state.remote_caller == 'pedidos'
            return {'received': await request.json(), **ambient()}

        app.add_middleware(asgi_middleware.RemoteDeadlineMiddleware)
        app.add_middleware(asgi_middleware.RemoteContextMiddleware)
        app.add_middleware(asgi_middleware.RemoteSignatureMiddleware)   # outermost
        check_an_app_route(TestClient(app))

    def test_a_contract_router_behind_it_serves_the_caller_the_middleware_verified(self):
        FastAPI, _, TestClient = self.fastapi()
        from remote_framework.fastapi import contract_router

        @service(name='taller', version='v1')
        class Taller:
            class Pieza(Resource, operations=['list'], callers=['pedidos']):
                id: int = Field(pk=True)
                precio: Decimal = Field()

        store = MemoryStore(contract_of(Taller).resource('Pieza'), [{'id': 1, 'precio': Decimal('2.5')}])
        app = FastAPI()
        # anonymous=True for the router: the middleware in front authenticates.
        app.include_router(contract_router(Taller, {'Pieza': store}, anonymous=True),
                           prefix='/api')
        app.add_middleware(asgi_middleware.RemoteSignatureMiddleware)
        client = TestClient(app)

        response = client.get('/api/v1/piezas/', headers=signed('GET', '/api/v1/piezas/'))
        assert response.status_code == 200 and response.json()['count'] == 1
        assert client.get('/api/v1/piezas/').status_code == 401

    def test_a_signed_dependency_behind_it_takes_the_caller_it_verified(self):
        # contract_router(..., dependencies=[Depends(signed())]) is what the
        # FastAPI guide writes; with the middleware in front and a nonce store
        # both share, checking the signature again found the nonce spent and
        # refused every good request as a replay.
        FastAPI, Request, TestClient = self.fastapi()
        from fastapi import Depends

        from remote_framework.fastapi import signed as signed_dependency

        SharedNonces.seen.clear()
        with override_settings(REMOTE_MODEL_SIGNATURE_NONCE_STORE=(
                'tests.integration.test_framework_middlewares.SharedNonces')):
            app = FastAPI()

            @app.get('/eco', dependencies=[Depends(signed_dependency())])
            async def eco(request: Request):
                return {'caller': request.state.remote_caller}

            app.add_middleware(asgi_middleware.RemoteSignatureMiddleware)
            client = TestClient(app)
            headers = signed('GET', '/eco')
            response = client.get('/eco', headers=headers)
            assert response.status_code == 200, response.text
            assert response.json() == {'caller': 'pedidos'}
            # The same request again is still a replay, refused in front.
            assert client.get('/eco', headers=headers).status_code == 401


class SharedNonces:
    """A nonce store every instance of which remembers the same nonces, as Redis does.

    The middleware and a route's own check each build their store from
    REMOTE_MODEL_SIGNATURE_NONCE_STORE; with the default, per-instance store,
    checking a request twice passes unnoticed.
    """

    seen: set[str] = set()

    def add_if_new(self, nonce, ttl):
        if nonce in self.seen:
            return False
        self.seen.add(nonce)
        return True


@pytest.mark.flask
class TestFlask:
    @pytest.fixture(autouse=True)
    def signing_keys(self):
        with override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS):
            yield

    def test_a_view_runs_signed_in_context_and_under_the_callers_budget(self):
        flask = pytest.importorskip('flask')
        app = flask.Flask(__name__)

        @app.post('/eco')
        def eco():
            assert flask.request.environ['remote.signed_by'] == 'pedidos'
            return {'received': flask.request.get_json(), **ambient()}

        wrapped = wsgi_middleware.RemoteDeadlineMiddleware(app.wsgi_app)
        wrapped = wsgi_middleware.RemoteContextMiddleware(wrapped)
        app.wsgi_app = wsgi_middleware.RemoteSignatureMiddleware(wrapped)
        client = app.test_client()

        body = json.dumps({'nombre': 'eje'}).encode()
        headers = {**signed('POST', '/eco', body), 'Content-Type': 'application/json',
                   'X-Correlation-Id': 'abc', 'X-Request-Deadline-Ms': '5000'}
        response = client.post('/eco', data=body, headers=headers)
        assert response.status_code == 200, response.text
        assert response.get_json() == {'received': {'nombre': 'eje'}, 'caller': 'pedidos',
                                       'correlation_id': 'abc', 'deadline': 5}
        assert response.headers['X-Correlation-Id'] == 'abc'

        unsigned = client.post('/eco', data=body, headers={'Content-Type': 'application/json'})
        assert unsigned.status_code == 401 and 'not signed' in unsigned.get_json()['detail']
