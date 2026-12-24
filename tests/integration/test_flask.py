"""The Flask adapter: one extension, a blueprint over the contract, a client per app."""
import io
import json
from decimal import Decimal

import pytest

flask = pytest.importorskip('flask')

# Run by the Flask job of CI, against each Flask it tests.
pytestmark = pytest.mark.flask

from django.test import override_settings  # noqa: E402
from werkzeug.middleware.dispatcher import DispatcherMiddleware  # noqa: E402

from remote_framework import Field, Resource, contract_of, service  # noqa: E402
from remote_framework.context import current_context  # noqa: E402
from remote_framework.exceptions import ConfigurationError  # noqa: E402
from remote_framework.flask import (  # noqa: E402
    RemoteFramework,
    contract_blueprint,
    install_error_handlers,
    remote_client,
    signed,
)
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.serving import signed as door_signed  # noqa: E402
from remote_framework.signing import RequestSigner  # noqa: E402
from remote_framework.testing import fake  # noqa: E402

KEYS = {'pedidos': 's3cret'}
SERVICES = {'taller': {'url': 'https://taller.internal/api'}}
SHARED_NONCES = 'tests.integration.test_flask.SharedNonces'


class SharedNonces:
    """One replay store for every verifier, as Redis is for every worker."""

    seen = set()

    def add_if_new(self, nonce, ttl):
        if nonce in self.seen:
            return False
        self.seen.add(nonce)
        return True


@service(name='taller', version='v1')
class Taller:
    class Pieza(Resource, operations=['list', 'get', 'create', 'delete']):
        id: int = Field(pk=True)
        nombre: str = Field(max_length=50, filterable=['icontains'])
        precio: Decimal = Field(default=Decimal('0'))


PIEZA = contract_of(Taller).resource('Pieza')


def store():
    return MemoryStore(PIEZA, [{'id': 1, 'nombre': 'eje', 'precio': Decimal('2.50')}])


def signature(method, full_path, body=b'', key_id='pedidos', secret='s3cret'):
    return RequestSigner(secret, key_id=key_id).headers_for(method, full_path, body)


def api_key():
    if flask.request.headers.get('X-Api-Key') != 'k':
        return {'detail': 'no key'}, 401
    flask.g.remote_caller = 'tienda'
    return None


def app_with(prefix='/api', **options):
    app = flask.Flask(__name__)
    app.register_blueprint(contract_blueprint(Taller, {'Pieza': store()}, **options),
                           url_prefix=prefix)
    return app


@pytest.fixture
def without_django(monkeypatch):
    """A process with no Django settings, as a Flask service is."""
    from remote_framework import config
    monkeypatch.setattr(config, '_get_django_settings', lambda: None)
    monkeypatch.setattr(config, 'AGNOSTIC_SETTINGS', config.RemoteSettings())
    return config


class TestTheBlueprint:
    def test_it_refuses_to_be_built_without_an_authentication_decision(self):
        with pytest.raises(ConfigurationError, match='anonymous=True'):
            contract_blueprint(Taller, {'Pieza': store()})

    def test_it_refuses_anonymous_beside_a_way_to_authenticate(self):
        with pytest.raises(ConfigurationError, match='choose one'):
            contract_blueprint(Taller, {'Pieza': store()}, anonymous=True,
                               before_request=[api_key])

    def test_its_before_request_functions_authenticate_every_route(self):
        client = app_with(before_request=[api_key]).test_client()

        assert client.get('/api/v1/piezas/').status_code == 401
        response = client.get('/api/v1/piezas/', headers={'X-Api-Key': 'k'})
        assert response.status_code == 200 and response.get_json()['count'] == 1

    def test_the_health_route_stays_open_to_a_probe(self):
        client = app_with(before_request=[api_key]).test_client()
        assert client.get('/api/_health').get_json() == {
            'status': 'ok', 'service': 'taller', 'version': 'v1'}

    @pytest.mark.parametrize('prefix', ['', '/api', '/v1/legacy'])
    def test_its_links_hold_whatever_it_is_mounted_under(self, prefix):
        # A prefix that itself holds '/v1/' is the case a search for the
        # version in the URL gets wrong; a mounted app adds a script root.
        rows = MemoryStore(PIEZA, [{'id': 1, 'nombre': 'eje', 'precio': Decimal('1')},
                                   {'id': 2, 'nombre': 'tuerca', 'precio': Decimal('1')}])
        inner = flask.Flask(__name__)
        inner.register_blueprint(contract_blueprint(Taller, {'Pieza': rows}, anonymous=True),
                                 url_prefix=prefix or None)
        outer = flask.Flask('outer')
        outer.wsgi_app = DispatcherMiddleware(outer.wsgi_app, {'/edge': inner})
        client = outer.test_client()

        page = client.get(f'/edge{prefix}/v1/piezas/?limit=1').get_json()
        assert page['next'] == (f'http://localhost/edge{prefix}/v1/piezas/?limit=1&cursor='
                                + page['next_cursor'])
        assert client.get(page['next']).get_json()['results'][0]['nombre'] == 'tuerca'
        assert client.get(f'/edge{prefix}/v1/piezas/2/').get_json()['nombre'] == 'tuerca'

    def test_a_resource_is_served_at_its_own_path(self):
        @service(name='tienda', version='v1')
        class Tienda:
            class Category(Resource, path='categories'):
                id: int = Field(pk=True)

        stores = {'Category': MemoryStore(Tienda.Category, [{'id': 1}])}
        application = flask.Flask(__name__)
        application.register_blueprint(contract_blueprint(Tienda, stores, anonymous=True))
        client = application.test_client()

        assert client.get('/v1/categories/1/').status_code == 200
        assert client.get('/v1/categorys/').status_code == 404

    @pytest.mark.parametrize('nombre, status', [('eje', 200), ('otra', 404)])
    def test_a_scope_hides_a_record(self, nombre, status):
        scopes = {'Pieza': {'nombre': lambda: nombre}}
        application = flask.Flask(__name__)
        application.register_blueprint(contract_blueprint(
            Taller, {'Pieza': store()}, anonymous=True, scopes=scopes))
        client = application.test_client()

        assert client.get('/v1/piezas/1/').status_code == status

    def test_it_answers_as_every_other_server(self):
        client = app_with(anonymous=True).test_client()

        assert client.get('/api/v1/piezas/1/').get_json()['precio'] == '2.50'
        assert client.get('/api/v1/piezas/?precio__lt=3').status_code == 400   # undeclared
        assert client.put('/api/v1/piezas/1/', json={}).status_code == 405
        created = client.post('/api/v1/piezas/', json={'nombre': 'tuerca'})
        assert created.status_code == 201 and created.get_json()['precio'] == '0'
        assert client.get('/api/v1/nada/').status_code == 404

    def test_an_empty_answer_carries_no_content_type(self):
        # Flask would label an empty 204 text/html; the other doors send none.
        deleted = app_with(anonymous=True).test_client().delete('/api/v1/piezas/1/')
        assert deleted.status_code == 204 and 'Content-Type' not in deleted.headers

    def test_a_deprecated_version_says_so_in_its_headers(self):
        @service(name='taller', version='v1', deprecated='use v2', sunset='2027-06-30')
        class Viejo:
            class Pieza(Resource):
                id: int = Field(pk=True)

        app = flask.Flask(__name__)
        app.register_blueprint(contract_blueprint(
            Viejo, {'Pieza': MemoryStore(contract_of(Viejo).resource('Pieza'))},
            anonymous=True))
        response = app.test_client().get('/v1/piezas/')

        assert response.headers['Deprecation'] == 'true'
        assert response.headers['Sunset'] == 'Wed, 30 Jun 2027 00:00:00 GMT'

    def test_whoever_a_before_request_left_in_g_is_checked_against_callers(self):
        @service(name='despacho', version='v1')
        class Despacho:
            class Envio(Resource, operations=['get'], callers=['tienda']):
                id: int = Field(pk=True)

        def as_header():
            flask.g.remote_caller = flask.request.headers.get('X-Who')

        app = flask.Flask(__name__)
        app.register_blueprint(contract_blueprint(
            Despacho, {'Envio': MemoryStore(contract_of(Despacho).resource('Envio'),
                                            [{'id': 1}])},
            before_request=[as_header]))
        client = app.test_client()

        assert client.get('/v1/envios/1/', headers={'X-Who': 'tienda'}).status_code == 200
        assert client.get('/v1/envios/1/', headers={'X-Who': 'otro'}).status_code == 403

    def test_a_doors_authenticate_checks_the_path_the_caller_signed(self):
        # The prefix is part of what the client signed: a check against the
        # routed path alone would refuse every request under /api.
        client = app_with(authenticate=door_signed(KEYS)).test_client()

        assert client.get('/api/v1/piezas/').status_code == 401
        headers = signature('GET', '/api/v1/piezas/?nombre__icontains=e')
        answer = client.get('/api/v1/piezas/?nombre__icontains=e', headers=headers)
        assert answer.status_code == 200 and answer.get_json()['count'] == 1


class TestSigned:
    """The framework's own signature as a Flask before_request function."""

    def signed_app(self, nonce_store=None):
        return app_with(before_request=[signed(KEYS, nonce_store=nonce_store)])

    def test_a_signed_request_passes_and_an_unsigned_one_is_a_401(self):
        client = self.signed_app().test_client()
        unsigned = client.get('/api/v1/piezas/')
        assert unsigned.status_code == 401 and 'detail' in unsigned.get_json()
        headers = signature('GET', '/api/v1/piezas/')
        assert client.get('/api/v1/piezas/', headers=headers).status_code == 200

    def test_the_signature_covers_the_body_the_route_then_reads(self):
        client = self.signed_app().test_client()
        body = b'{"nombre": "rueda"}'
        created = client.post('/api/v1/piezas/', data=body,
                              headers={**signature('POST', '/api/v1/piezas/', body),
                                       'Content-Type': 'application/json'})
        assert created.status_code == 201 and created.get_json()['nombre'] == 'rueda'
        tampered = client.post('/api/v1/piezas/', data=b'{"nombre": "otra"}',
                               headers={**signature('POST', '/api/v1/piezas/', body),
                                        'Content-Type': 'application/json'})
        assert tampered.status_code == 401

    def test_the_key_id_it_verified_is_who_callers_is_checked_against(self):
        @service(name='despacho', version='v1')
        class Despacho:
            class Envio(Resource, operations=['get'], callers=['pedidos']):
                id: int = Field(pk=True)

        app = flask.Flask(__name__)
        app.register_blueprint(contract_blueprint(
            Despacho, {'Envio': MemoryStore(contract_of(Despacho).resource('Envio'),
                                            [{'id': 1}])},
            before_request=[signed({'pedidos': 's3cret', 'otro': 'other'})]))
        client = app.test_client()

        def get(key_id, secret):
            headers = signature('GET', '/v1/envios/1/', key_id=key_id, secret=secret)
            return client.get('/v1/envios/1/', headers=headers).status_code
        assert get('pedidos', 's3cret') == 200
        assert get('otro', 'other') == 403

    def test_a_nonce_store_that_cannot_answer_is_a_503_not_a_pass(self):
        from remote_framework.redis import SharedStoreUnavailable

        class Down:
            def add_if_new(self, nonce, ttl):
                raise SharedStoreUnavailable('Redis did not answer (ConnectionError)')
        client = self.signed_app(nonce_store=Down()).test_client()
        answer = client.get('/api/v1/piezas/', headers=signature('GET', '/api/v1/piezas/'))
        assert answer.status_code == 503 and 'Redis' in answer.get_json()['detail']
        assert answer.headers['X-Remote-Dependency'] == 'failed'

    def test_the_health_route_stays_open_to_a_probe(self):
        client = self.signed_app().test_client()
        assert client.get('/api/_health').status_code == 200


class TestTheExtension:
    def test_it_configures_the_library_from_app_config(self, without_django):
        app = flask.Flask(__name__)
        app.config.update(REMOTE_MODEL_SECURITY_PROFILE='internal',
                          REMOTE_SERVICES={'taller': {'url': 'http://taller/api'}},
                          SECRET_KEY='not ours')
        RemoteFramework(app)

        config = without_django
        assert config.SETTINGS.get_value('REMOTE_MODEL_SECURITY_PROFILE') == 'internal'
        assert config.service_settings('taller').get_value('REMOTE_MODEL_BASE_URL') == \
            'http://taller/api'
        # What remote doctor reports as where the values came from.
        assert config.SETTINGS.origin('REMOTE_MODEL_SECURITY_PROFILE') == 'Flask app.config'

    def test_a_misspelt_setting_is_refused_rather_than_ignored(self, without_django):
        app = flask.Flask(__name__)
        app.config['REMOTE_MODEL_SIGNNG_KEY'] = 'k' * 32
        with pytest.raises(ConfigurationError, match='REMOTE_MODEL_SIGNING_KEY'):
            RemoteFramework(app)

    def test_two_apps_that_disagree_on_a_setting_are_refused(self, without_django):
        # Process-wide settings: the second app would silently win, and the
        # first would sign with its key.
        first, second, third = (flask.Flask(n) for n in ('first', 'second', 'third'))
        first.config['REMOTE_MODEL_TIMEOUT'] = 5
        second.config['REMOTE_MODEL_TIMEOUT'] = 9
        third.config['REMOTE_MODEL_TIMEOUT'] = 5
        RemoteFramework(first)
        with pytest.raises(ConfigurationError, match='REMOTE_MODEL_TIMEOUT'):
            RemoteFramework(second)
        RemoteFramework(third)                          # the same value is no clash
        assert without_django.SETTINGS.get_value('REMOTE_MODEL_TIMEOUT') == 5

    def test_it_refuses_to_be_installed_twice(self):
        app = flask.Flask(__name__)
        remote = RemoteFramework(app)
        with pytest.raises(ConfigurationError, match='once'):
            remote.init_app(app)

    def test_an_application_factory_installs_it_with_init_app(self):
        remote = RemoteFramework()

        def create_app():
            app = flask.Flask(__name__)
            remote.init_app(app)
            return app
        first, second = create_app(), create_app()
        with override_settings(REMOTE_SERVICES=SERVICES), first.app_context():
            assert remote.client(Taller) is remote.client(Taller)
            from_first = remote.client(Taller)
        with override_settings(REMOTE_SERVICES=SERVICES), second.app_context():
            assert remote.client(Taller) is not from_first

    def test_a_view_runs_in_context_and_under_the_callers_budget(self):
        app = flask.Flask(__name__)
        RemoteFramework(app)

        @app.get('/eco')
        def eco():
            from remote_framework.deadlines import current_deadline
            return {'correlation_id': current_context().correlation_id,
                    'deadline': round(current_deadline().remaining())}

        response = app.test_client().get('/eco', headers={'X-Correlation-Id': 'abc',
                                                          'X-Request-Deadline-Ms': '5000'})
        assert response.get_json() == {'correlation_id': 'abc', 'deadline': 5}
        assert response.headers['X-Correlation-Id'] == 'abc'

    def test_a_contract_route_logs_under_the_correlation_id_the_caller_is_told(self):
        # No id from the caller: the middleware generates one and echoes it.
        # The handler has to run under that one, not under a second it made.
        seen = []

        def create(values):
            seen.append(current_context().correlation_id)
            return values

        app = flask.Flask(__name__)
        RemoteFramework(app)
        app.register_blueprint(contract_blueprint(Taller, {'Pieza': store()}, anonymous=True,
                                                  hooks={'Pieza': {'create': create}}))
        created = app.test_client().post('/v1/piezas/', json={'nombre': 'tuerca'})

        assert created.status_code == 201
        assert seen == [created.headers['X-Correlation-Id']]

    def test_signatures_refuse_to_start_without_keys(self):
        with pytest.raises(ConfigurationError):
            RemoteFramework(flask.Flask(__name__), signatures=True)

    @pytest.mark.parametrize('who', ['door', 'hook'])
    def test_behind_its_signature_check_a_signed_request_is_not_checked_twice(self, who):
        # A second check would find the nonce spent and refuse a good request
        # as a replay: the blueprint takes the key id the middleware verified.
        # The nonce store is shared, as Redis is between workers; with one per
        # verifier a second check would pass here and fail in production.
        SharedNonces.seen.clear()
        with override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS,
                               REMOTE_MODEL_SIGNATURE_NONCE_STORE=SHARED_NONCES):
            if who == 'door':
                app = app_with(authenticate=door_signed())
            else:
                app = app_with(before_request=[signed()])
            RemoteFramework(app, signatures=True)
            client = app.test_client()
            body = json.dumps({'nombre': 'rueda'}).encode()
            created = client.post('/api/v1/piezas/', data=body,
                                  headers={**signature('POST', '/api/v1/piezas/', body),
                                           'Content-Type': 'application/json'})
            assert created.status_code == 201, created.get_data(as_text=True)
            assert client.get('/api/v1/piezas/').status_code == 401

    def test_it_answers_another_services_errors_unless_told_not_to(self):
        from remote_framework.exceptions import RemoteConflict

        def app_raising(**options):
            app = flask.Flask(__name__)
            RemoteFramework(app, **options)

            @app.get('/reservar')
            def reservar():
                raise RemoteConflict('taken', 409)
            return app

        assert app_raising().test_client().get('/reservar').status_code == 409
        assert app_raising(error_handlers=False).test_client().get(
            '/reservar').status_code == 500


class TestTheClient:
    def test_a_view_calls_another_service_and_a_test_puts_a_fake_in_its_place(self):
        taller = fake(Taller, seed={'Pieza': [{'id': 1, 'nombre': 'eje',
                                               'precio': Decimal('2.50')}]})
        app = flask.Flask(__name__)
        remote = RemoteFramework(app)

        @app.get('/escaparate')
        def escaparate():
            return [p.nombre for p in remote_client(Taller).Pieza.objects.filter(
                nombre__icontains='e')]

        with remote.override(Taller, taller.backend(versioned=False)):
            assert app.test_client().get('/escaparate').get_json() == ['eje']
        assert taller.calls[-1].path == '/v1/piezas/'
        with override_settings(REMOTE_SERVICES=SERVICES), app.app_context():
            # Gone with the block: the app's own client is back.
            assert remote_client(Taller).backend is not taller.backend

    def test_the_client_is_built_from_remote_services_once_per_app(self, without_django):
        app = flask.Flask(__name__)
        app.config['REMOTE_SERVICES'] = SERVICES
        remote = RemoteFramework(app)
        with app.app_context():
            client = remote_client(Taller)
            assert remote_client(Taller) is client
            assert client.backend.base_url == 'https://taller.internal/api'
        remote.close_clients()
        with app.app_context():
            assert remote_client(Taller) is not client

    def test_a_typed_client_reads_its_services_section(self, without_django):
        from remote_framework.typed import TypedClient

        class TallerClient(TypedClient, service=Taller):
            pass
        app = flask.Flask(__name__)
        app.config['REMOTE_SERVICES'] = SERVICES
        remote = RemoteFramework(app)
        with app.app_context():
            client = remote.client(TallerClient)
            assert type(client) is TallerClient
            assert client.backend.base_url == 'https://taller.internal/api'

    def test_without_the_extension_it_says_what_to_install(self):
        app = flask.Flask(__name__)
        with app.app_context(), pytest.raises(ConfigurationError, match='RemoteFramework'):
            remote_client(Taller)


class TestInstallErrorHandlers:
    """Another service's error escaping a view, answered as FastAPI answers it."""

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
        app = install_error_handlers(flask.Flask(__name__))

        @app.get('/escaparate')
        def escaparate():
            raise raised(exceptions)

        answer = app.test_client().get('/escaparate')
        assert answer.status_code == status
        if status == 400:
            assert answer.get_json() == {'detail': {'cantidad': ['solo 2']}}


class TestTheBodyHasALimit:
    """In the blueprint and in signed(), before the body is read whole."""

    def test_a_chunked_body_over_the_limit_is_413_and_nothing_is_created(self, settings):
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 40
        pieces = store()
        app = flask.Flask(__name__)
        app.register_blueprint(contract_blueprint(Taller, {'Pieza': pieces}, anonymous=True),
                               url_prefix='/api')
        body = b'{"nombre": "' + b'x' * 60 + b'"}'

        # Chunked: no Content-Length, and the server says the input ends.
        answer = app.test_client().post(
            '/api/v1/piezas/', input_stream=io.BytesIO(body),
            headers={'Content-Type': 'application/json', 'Transfer-Encoding': 'chunked'},
            environ_overrides={'wsgi.input_terminated': True})

        assert answer.status_code == 413
        assert '40 bytes' in answer.get_json()['detail']
        assert len(pieces.records()) == 1

    def test_signed_refuses_a_body_over_the_limit_before_checking_it(self, settings):
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 10
        with override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS):
            app = app_with(before_request=[signed()])

            answer = app.test_client().post('/api/v1/piezas/', data=b'x' * 11)

        assert answer.status_code == 413

    def test_ready_is_served_without_the_before_request_checks(self):
        # Keep the app alive: Flask 2.2's JSON provider holds it by a weak reference.
        app = app_with(before_request=[api_key])
        answer = app.test_client().get('/api/_ready')

        assert (answer.status_code, answer.get_json()['status']) == (200, 'ready')
