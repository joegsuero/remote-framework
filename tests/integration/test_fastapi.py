"""The FastAPI adapter: a native router over the contract, and Depends for a client."""
import asyncio
from decimal import Decimal

import pytest

pytest.importorskip('fastapi')
pytest.importorskip('httpx')

# Run by the FastAPI job of CI, against each FastAPI it tests.
pytestmark = pytest.mark.fastapi

from fastapi import Depends, FastAPI, Header, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from openapi_spec_validator import validate  # noqa: E402

from remote_framework import Field, Resource, contract_of, service  # noqa: E402
from remote_framework.exceptions import ConfigurationError, RealServiceCalled  # noqa: E402
from remote_framework.fastapi import close_clients, contract_router, remote_client  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.openapi import to_openapi  # noqa: E402
from remote_framework.testing import fake  # noqa: E402


@service(name='taller', version='v1')
class Taller:
    class Pieza(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True)
        nombre: str = Field(max_length=50, filterable=['icontains'])
        precio: Decimal = Field(default=Decimal('0'))


PIEZA = contract_of(Taller).resource('Pieza')


def store():
    return MemoryStore(PIEZA, [{'id': 1, 'nombre': 'eje', 'precio': Decimal('2.50')}])


def api_key(x_api_key: str = Header(default=None)):
    if x_api_key != 'k':
        raise HTTPException(status_code=401, detail='no key')


def app_with(**options):
    application = FastAPI()
    application.include_router(contract_router(Taller, {'Pieza': store()}, **options),
                               prefix='/api')
    return application


class TestTheRouter:
    def test_it_refuses_to_be_built_without_an_authentication_decision(self):
        with pytest.raises(ConfigurationError, match='anonymous=True'):
            contract_router(Taller, {'Pieza': store()})

    def test_its_dependencies_authenticate_every_route(self):
        client = TestClient(app_with(dependencies=[Depends(api_key)]))

        assert client.get('/api/v1/piezas/').status_code == 401
        response = client.get('/api/v1/piezas/', headers={'X-Api-Key': 'k'})
        assert response.status_code == 200 and response.json()['count'] == 1

    @pytest.mark.parametrize('prefix', ['', '/api', '/v1/legacy'])
    def test_its_links_hold_whatever_it_is_mounted_under(self, prefix):
        # A prefix that itself holds '/v1/' is the case a search for the
        # version in the URL gets wrong; a mounted sub-app adds a root_path.
        rows = MemoryStore(PIEZA, [{'id': 1, 'nombre': 'eje', 'precio': Decimal('1')},
                                   {'id': 2, 'nombre': 'tuerca', 'precio': Decimal('1')}])
        inner = FastAPI()
        inner.include_router(contract_router(Taller, {'Pieza': rows}, anonymous=True),
                             prefix=prefix)
        outer = FastAPI()
        outer.mount('/edge', inner)
        client = TestClient(outer)

        page = client.get(f'/edge{prefix}/v1/piezas/?limit=1').json()
        assert page['next'] == (f'http://testserver/edge{prefix}/v1/piezas/?limit=1&cursor='
                                + page['next_cursor'])
        assert client.get(page['next']).json()['results'][0]['nombre'] == 'tuerca'
        assert client.get(f'/edge{prefix}/v1/piezas/2/').json()['nombre'] == 'tuerca'

    def test_a_resource_is_served_at_its_own_path(self):
        @service(name='tienda', version='v1')
        class Tienda:
            class Category(Resource, path='categories'):
                id: int = Field(pk=True)

        stores = {'Category': MemoryStore(Tienda.Category, [{'id': 1}])}
        application = FastAPI()
        application.include_router(contract_router(Tienda, stores, anonymous=True))
        client = TestClient(application)

        assert client.get('/v1/categories/1/').status_code == 200
        assert client.get('/v1/categorys/').status_code == 404

    @pytest.mark.parametrize('nombre, status', [('eje', 200), ('otra', 404)])
    def test_a_scope_hides_a_record(self, nombre, status):
        scopes = {'Pieza': {'nombre': lambda: nombre}}
        application = FastAPI()
        application.include_router(contract_router(
            Taller, {'Pieza': store()}, anonymous=True, scopes=scopes))
        client = TestClient(application)

        assert client.get('/v1/piezas/1/').status_code == status

    def test_it_answers_as_every_other_server(self):
        client = TestClient(app_with(anonymous=True))

        assert client.get('/api/v1/piezas/1/').json()['precio'] == '2.50'
        assert client.get('/api/v1/piezas/?precio__lt=3').status_code == 400   # undeclared
        assert client.delete('/api/v1/piezas/1/').status_code == 405
        created = client.post('/api/v1/piezas/', json={'nombre': 'tuerca'})
        assert created.status_code == 201 and created.json()['precio'] == '0'

    def test_docs_describe_each_operation_as_remote_export_does(self):
        published = app_with(anonymous=True).openapi()
        validate(published)
        exported = to_openapi(contract_of(Taller))

        get = published['paths']['/api/v1/piezas/{id}/']['get']
        assert get['operationId'] == exported['paths']['/v1/piezas/{id}/']['get']['operationId']
        # The response schema is the contract's, inlined.
        assert get['responses']['200']['content']['application/json']['schema'] == \
            exported['components']['schemas']['Pieza']
        names = [p['name'] for p in published['paths']['/api/v1/piezas/']['get']['parameters']]
        assert 'nombre__icontains' in names and 'exclude__nombre__icontains' in names

    def test_a_deprecated_version_says_so_in_its_headers(self):
        # The handler's headers have to reach FastAPI's response: a client
        # warns of the sunset only from them.
        @service(name='taller', version='v1', deprecated='use v2', sunset='2027-06-30')
        class Viejo:
            class Pieza(Resource):
                id: int = Field(pk=True)

        application = FastAPI()
        application.include_router(contract_router(
            Viejo, {'Pieza': MemoryStore(contract_of(Viejo).resource('Pieza'))},
            anonymous=True))
        response = TestClient(application).get('/v1/piezas/')

        assert response.headers['Deprecation'] == 'true'
        assert response.headers['Sunset'] == 'Wed, 30 Jun 2027 00:00:00 GMT'


class TestTheClientDependency:
    def test_a_dependency_gives_the_typed_client_it_was_asked_for(self):
        pytest.importorskip('httpcore')
        from remote_framework.typed import TypedClient

        class TallerClient(TypedClient, service=Taller):
            pass
        taller = fake(Taller).async_backend(versioned=False)
        remote_client(TallerClient, backend=taller)()
        try:
            assert type(remote_client(TallerClient, backend=taller)()) is TallerClient
        finally:
            import asyncio
            asyncio.run(close_clients())

    def test_a_route_calls_another_service_through_depends(self):
        import asyncio
        pytest.importorskip('httpcore')
        taller = fake(Taller, seed={'Pieza': [{'id': 1, 'nombre': 'eje',
                                               'precio': Decimal('2.50')}]})
        application = FastAPI()

        catalogo = Depends(remote_client(Taller, backend=taller.async_backend(versioned=False)))

        @application.get('/escaparate')
        async def escaparate(remote=catalogo):
            return [p.nombre async for p in remote.Pieza.objects.filter(nombre__icontains='e')]

        try:
            assert TestClient(application).get('/escaparate').json() == ['eje']
        finally:
            asyncio.run(close_clients())


class TestSigned:
    """The framework's own signature as a FastAPI dependency."""

    def signed_app(self, nonce_store=None):
        from remote_framework.fastapi import signed
        application = FastAPI()
        application.include_router(contract_router(
            Taller, {'Pieza': store()},
            dependencies=[Depends(signed({'pedidos': 's3cret'}, nonce_store=nonce_store))]),
            prefix='/api')
        return application

    def test_the_key_id_it_verified_is_who_callers_is_checked_against(self):
        from remote_framework.fastapi import signed
        from remote_framework.signing import RequestSigner

        @service(name='despacho', version='v1')
        class Despacho:
            class Envio(Resource, operations=['list', 'get'], callers=['pedidos']):
                id: int = Field(pk=True)
        application = FastAPI()
        application.include_router(contract_router(
            Despacho, {'Envio': MemoryStore(contract_of(Despacho).resource('Envio'),
                                            [{'id': 1}])},
            dependencies=[Depends(signed({'pedidos': 's3cret', 'otro': 'other'}))]))
        client = TestClient(application)

        def get(key_id, secret):
            headers = RequestSigner(secret, key_id=key_id).headers_for('GET', '/v1/envios/1/',
                                                                       b'')
            return client.get('/v1/envios/1/', headers=headers).status_code
        assert get('pedidos', 's3cret') == 200
        assert get('otro', 'other') == 403

    def test_a_nonce_store_that_cannot_answer_is_a_503_not_a_pass(self):
        from remote_framework.redis import SharedStoreUnavailable
        from remote_framework.signing import RequestSigner

        class Down:
            def add_if_new(self, nonce, ttl):
                raise SharedStoreUnavailable('Redis did not answer (ConnectionError)')
        client = TestClient(self.signed_app(nonce_store=Down()))
        headers = RequestSigner('s3cret', key_id='pedidos').headers_for(
            'GET', '/api/v1/piezas/', b'')
        answer = client.get('/api/v1/piezas/', headers=headers)
        assert answer.status_code == 503 and 'Redis' in answer.json()['detail']
        assert answer.headers['x-remote-dependency'] == 'failed'

    def test_a_signed_request_passes_and_an_unsigned_one_is_a_401(self):
        from remote_framework.signing import RequestSigner
        client = TestClient(self.signed_app())
        assert client.get('/api/v1/piezas/').status_code == 401
        headers = RequestSigner('s3cret', key_id='pedidos').headers_for(
            'GET', '/api/v1/piezas/?nombre__icontains=e', b'')
        answer = client.get('/api/v1/piezas/?nombre__icontains=e', headers=headers)
        assert answer.status_code == 200 and answer.json()['count'] == 1

    def test_the_signature_covers_the_body_the_route_then_reads(self):
        from remote_framework.signing import RequestSigner
        client = TestClient(self.signed_app())
        body = b'{"nombre": "rueda"}'
        headers = RequestSigner('s3cret', key_id='pedidos').headers_for(
            'POST', '/api/v1/piezas/', body)
        created = client.post('/api/v1/piezas/', content=body,
                              headers={**headers, 'Content-Type': 'application/json'})
        assert created.status_code == 201 and created.json()['nombre'] == 'rueda'
        tampered = RequestSigner('s3cret', key_id='pedidos').headers_for(
            'POST', '/api/v1/piezas/', body)
        assert client.post('/api/v1/piezas/', content=b'{"nombre": "otra"}',
                           headers={**tampered, 'Content-Type': 'application/json'}
                           ).status_code == 401

    def test_the_health_route_stays_open_to_a_probe(self):
        client = TestClient(self.signed_app())
        assert client.get('/api/_health').json() == {
            'status': 'ok', 'service': 'taller', 'version': 'v1'}
        assert '/api/_health' not in client.get('/openapi.json').json()['paths']


class TestInstallErrorHandlers:
    """Another service's error escaping a route of the app."""

    @pytest.mark.parametrize('raised, status', [
        (lambda e: e.RemoteValidationError('no', 400, {'cantidad': ['solo 2']}), 400),
        (lambda e: e.RemoteNotFound('gone', 404), 404),
        (lambda e: e.RemoteConflict('taken', 409), 409),
        (lambda e: e.RemoteUnavailable('down', 503), 503),
        (lambda e: e.RemoteConnectionError('refused'), 503),
        (lambda e: e.RemoteTimeout('slow'), 504),
        (lambda e: e.RemoteRateLimited('too many', 429, retry_after=2), 503),
        (lambda e: e.RemoteAuthenticationError('bad key', 401), 502),
    ])
    def test_it_is_answered_by_whose_fault_it_is(self, raised, status):
        from remote_framework import exceptions
        from remote_framework.fastapi import install_error_handlers
        application = install_error_handlers(FastAPI())

        @application.get('/escaparate')
        def escaparate():
            raise raised(exceptions)

        answer = TestClient(application, raise_server_exceptions=False).get('/escaparate')
        assert answer.status_code == status
        if status == 400:
            assert answer.json() == {'detail': {'cantidad': ['solo 2']}}


class TestTheBodyHasALimit:
    """In the router and in signed(): before the body is read whole."""

    def test_a_chunked_body_over_the_limit_is_413_and_nothing_is_created(self, settings):
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 40
        pieces = store()
        application = FastAPI()
        application.include_router(contract_router(Taller, {'Pieza': pieces}, anonymous=True),
                                   prefix='/api')

        def chunked():          # no Content-Length: httpx sends it chunked
            yield b'{"nombre": "'
            yield b'x' * 60
            yield b'"}'
        answer = TestClient(application).post('/api/v1/piezas/', content=chunked(),
                                              headers={'Content-Type': 'application/json'})

        assert answer.status_code == 413
        assert '40 bytes' in answer.json()['detail']
        assert len(pieces.records()) == 1

    def test_signed_refuses_a_body_over_the_limit_before_checking_it(self, settings):
        from remote_framework.fastapi import signed
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 10
        settings.REMOTE_MODEL_SIGNING_KEYS = {'k': 's' * 32}
        application = FastAPI()
        application.include_router(contract_router(Taller, {'Pieza': store()},
                                                   dependencies=[Depends(signed())]),
                                   prefix='/api')

        answer = TestClient(application).post('/api/v1/piezas/', content=b'x' * 11)

        assert answer.status_code == 413

    def test_ready_is_served_without_the_dependencies(self):
        answer = TestClient(app_with(dependencies=[Depends(api_key)])).get('/api/_ready')

        assert (answer.status_code, answer.json()['status']) == (200, 'ready')


class TestAFakeInPlaceOfAServiceARouteCalls:
    """What the guide says to do in `Testing your own service`."""

    def test_the_route_reaches_the_fake_by_overriding_its_dependency(self):
        taller = remote_client(Taller)
        catalogo = Depends(taller)
        app = FastAPI()

        @app.get('/pieza')
        async def pieza(cliente=catalogo):
            return (await cliente.Pieza.aget(1)).nombre

        with fake(Taller, seed={'Pieza': [{'id': 1, 'nombre': 'eje',
                                           'precio': Decimal('2.50')}]}) as served:
            app.dependency_overrides[taller] = lambda: served.async_client()
            assert TestClient(app).get('/pieza').json() == 'eje'
        assert len(served.calls) == 1

    def test_a_route_whose_dependency_nobody_overrode_calls_no_real_service(self, settings):
        settings.REMOTE_MODEL_SECURITY_PROFILE = 'dev'
        settings.REMOTE_SERVICES = {'taller': {'url': 'http://127.0.0.1:1', 'max_retries': 0}}
        catalogo = Depends(remote_client(Taller))
        app = FastAPI()

        @app.get('/pieza')
        async def pieza(cliente=catalogo):
            return (await cliente.Pieza.aget(1)).nombre

        try:
            with fake(Taller), pytest.raises(RealServiceCalled, match='dependency_overrides'):
                TestClient(app).get('/pieza')
        finally:
            asyncio.run(close_clients())
