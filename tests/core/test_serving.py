"""What both doors share: routing, authentication, and the ambient context.

Driven with plain :class:`Request` objects, so nothing here needs a server.
The doors themselves are exercised against real requests in
``tests/conformance/``.
"""
import json
from decimal import Decimal

import pytest
from django.test import override_settings

from remote_framework import Field, Resource, contract_of, service
from remote_framework.context import current_context
from remote_framework.deadlines import current_deadline
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import MemoryStore
from remote_framework.serving import ContractApp, Headers, Request, signed
from remote_framework.signing import RequestSigner


@service(name='taller', version='v1')
class Taller:
    class Pieza(Resource, operations=['list', 'get', 'create', 'update']):
        id: int = Field(pk=True)
        nombre: str = Field(max_length=50, filterable=True)
        precio: Decimal = Field(default=Decimal('0'))


PIEZA = contract_of(Taller).resource('Pieza')


def app(**options):
    options.setdefault('anonymous', True)
    store = MemoryStore(PIEZA, [{'id': 1, 'nombre': 'eje', 'precio': Decimal('2.5')}])
    return ContractApp(Taller, {'Pieza': store}, **options)


def call(application, method, path, body=None, query='', headers=(), root=''):
    raw = b'' if body is None else json.dumps(body).encode()
    pairs = list(headers) + ([('Content-Type', 'application/json')] if body is not None else [])
    response = application.handle(Request(method, path, query, Headers(pairs), raw,
                                          host='testserver', root=root))
    return response.status, (json.loads(response.body) if response.body else None), \
        dict(response.headers)


class TestItRefusesToStartUndecided:
    def test_a_door_with_no_authentication_decision_refuses_to_start(self):
        # A door serves whoever reaches it; nobody decided that here.
        with pytest.raises(ConfigurationError, match='anonymous=True'):
            app(anonymous=False)

    def test_a_missing_store_and_a_misspelt_one_are_both_reported(self):
        with pytest.raises(ConfigurationError) as caught:
            ContractApp(Taller, {'Piezas': MemoryStore(PIEZA)}, anonymous=True)

        assert 'Pieza: no store' in str(caught.value)
        assert 'Piezas: no resource' in str(caught.value)


class TestRouting:
    def test_a_list_is_a_page(self):
        status, body, _ = call(app(), 'GET', '/v1/piezas/')

        assert status == 200 and body['count'] == 1 and body['next'] is None

    def test_an_undeclared_operation_is_a_405_that_says_what_is_allowed(self):
        status, _, headers = call(app(), 'DELETE', '/v1/piezas/1/')

        assert status == 405 and headers['Allow'] == 'GET, PUT, PATCH'

    def test_anything_else_is_a_404(self):
        assert call(app(), 'GET', '/v1/otra/')[0] == 404

    def test_a_body_that_is_not_json_is_a_415(self):
        response = app().handle(Request('POST', '/v1/piezas/', '',
                                        Headers([('Content-Type', 'text/plain')]),
                                        b'nombre=x'))
        assert response.status == 415

    def test_broken_json_is_a_400(self):
        response = app().handle(Request('POST', '/v1/piezas/', '',
                                        Headers([('Content-Type', 'application/json')]),
                                        b'{nope'))
        assert response.status == 400

    def test_an_unknown_filter_is_a_400_naming_what_can_be_used(self):
        status, body, _ = call(app(), 'GET', '/v1/piezas/', query='precio__lt=3')

        assert status == 400 and 'refused rather than ignored' in body['precio__lt'][0]

    def test_next_carries_the_mount_point_and_the_filters(self):
        store = MemoryStore(PIEZA, [{'id': n, 'nombre': 'x', 'precio': Decimal(1)}
                                    for n in range(1, 4)])
        application = ContractApp(Taller, {'Pieza': store}, anonymous=True)

        _, body, _ = call(application, 'GET', '/v1/piezas/', query='nombre=x&limit=2',
                          root='/api')

        assert body['next'] == ('http://testserver/api/v1/piezas/?nombre=x&limit=2&cursor='
                                + body['next_cursor'])

        _, second, _ = call(application, 'GET', '/v1/piezas/', root='/api',
                            query=body['next'].split('?')[1])
        assert [r['id'] for r in second['results']] == [3]
        assert second['next'] is None
        assert second['previous'] == 'http://testserver/api/v1/piezas/?nombre=x&limit=2'

    def test_an_error_inside_never_reaches_the_caller(self, caplog):
        class Broken(MemoryStore):
            def list(self, query, limit, offset):
                raise RuntimeError('secret detail')

        application = ContractApp(Taller, {'Pieza': Broken(PIEZA)}, anonymous=True)
        status, body, _ = call(application, 'GET', '/v1/piezas/')

        assert status == 500 and 'secret' not in json.dumps(body)
        assert 'secret detail' in caplog.text


class TestAuthentication:
    def signed_call(self, application, secret, path='/v1/piezas/', root=''):
        signer = RequestSigner(secret, key_id='pedidos')
        headers = signer.headers_for('GET', root + path, b'')
        return call(application, 'GET', path, headers=headers.items(), root=root)

    def test_a_signed_request_is_served_and_its_key_is_the_caller(self):
        seen = []

        class Watching(MemoryStore):
            def list(self, query, limit, offset):
                seen.append(current_context().user_id)
                return super().list(query, limit, offset)

        application = ContractApp(Taller, {'Pieza': Watching(PIEZA)},
                                  authenticate=signed({'pedidos': 's3cret'}))
        assert self.signed_call(application, 's3cret')[0] == 200
        assert seen == ['pedidos']

    def test_the_signature_covers_the_mount_point(self):
        # The client signs the URL it requested; checking the routed path
        # alone would refuse every app not mounted at the root.
        application = app(anonymous=False, authenticate=signed({'pedidos': 's3cret'}))

        assert self.signed_call(application, 's3cret', root='/api')[0] == 200

    def test_a_wrong_signature_is_a_401(self):
        application = app(anonymous=False, authenticate=signed({'pedidos': 's3cret'}))

        status, body, _ = self.signed_call(application, 'other')
        assert status == 401 and 'does not match' in body['detail']

    def test_an_unsigned_request_is_a_401(self):
        application = app(anonymous=False, authenticate=signed({'pedidos': 's3cret'}))

        assert call(application, 'GET', '/v1/piezas/')[0] == 401


class TestTheAmbientContext:
    def watching_app(self):
        seen = {}

        class Watching(MemoryStore):
            def get(self, pk):
                seen['deadline'] = current_deadline()
                seen['context'] = current_context()
                return super().get(pk)

        return ContractApp(Taller, {'Pieza': Watching(PIEZA, [
            {'id': 1, 'nombre': 'eje', 'precio': Decimal(1)}])}, anonymous=True), seen

    def test_the_caller_deadline_is_installed_and_capped(self):
        application, seen = self.watching_app()
        with override_settings(REMOTE_MODEL_DEADLINE=2):
            call(application, 'GET', '/v1/piezas/1/',
                 headers=[('X-Request-Deadline-Ms', '900000')])

        assert seen['deadline'].remaining() <= 2

    def test_the_correlation_id_is_adopted_and_echoed(self):
        application, seen = self.watching_app()
        _, _, headers = call(application, 'GET', '/v1/piezas/1/',
                             headers=[('X-Correlation-Id', 'abc')])

        assert seen['context'].correlation_id == 'abc'
        assert headers['X-Correlation-Id'] == 'abc'

    def test_identity_headers_are_ignored_unless_trusted(self):
        application, seen = self.watching_app()
        call(application, 'GET', '/v1/piezas/1/', headers=[('X-User-Id', '1')])
        assert seen['context'].user_id is None

        with override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=True):
            call(application, 'GET', '/v1/piezas/1/', headers=[('X-User-Id', '1')])
        assert seen['context'].user_id == '1'

    def test_nothing_leaks_out_of_the_request(self):
        application, _ = self.watching_app()
        call(application, 'GET', '/v1/piezas/1/', headers=[('X-Correlation-Id', 'abc')])

        assert current_context().correlation_id is None
        assert current_deadline() is None


def test_a_create_through_the_door_takes_the_contract_default():
    status, body, _ = call(app(), 'POST', '/v1/piezas/', {'nombre': 'tuerca'})

    assert status == 201 and body['precio'] == '0'


class TestADeprecatedVersion:
    def test_it_answers_with_deprecation_and_sunset(self):
        @service(name='taller', version='v1', deprecated='use v2', sunset='2027-06-30')
        class Viejo:
            class Pieza(Resource):
                id: int = Field(pk=True)

        application = ContractApp(Viejo, {'Pieza': MemoryStore(
            contract_of(Viejo).resource('Pieza'))}, anonymous=True)
        _, _, headers = call(application, 'GET', '/v1/piezas/')

        assert headers['Deprecation'] == 'true'
        assert headers['Sunset'] == 'Wed, 30 Jun 2027 00:00:00 GMT'

    def test_a_current_version_says_nothing(self):
        _, _, headers = call(app(), 'GET', '/v1/piezas/')

        assert 'Deprecation' not in headers


class TestHealth:
    def test_a_probe_reaches_it_without_authenticating(self):
        application = app(anonymous=False, authenticate=signed({'pedidos': 's3cret'}))
        assert call(application, 'GET', '/v1/piezas/')[0] == 401
        status, body, _ = call(application, 'GET', '/_health')
        assert (status, body) == (200, {'status': 'ok', 'service': 'taller', 'version': 'v1'})

    def test_only_reading_it_is_open(self):
        application = app(anonymous=False, authenticate=signed({'pedidos': 's3cret'}))
        assert call(application, 'POST', '/_health', body={})[0] == 401


@service(name='despacho', version='v1')
class Despacho:
    class Envio(Resource, operations=['list', 'get'], callers=['tienda']):
        id: int = Field(pk=True)


ENVIO = contract_of(Despacho).resource('Envio')


class TestWhoMayCall:
    def door(self, **options):
        return ContractApp(Despacho, {'Envio': MemoryStore(ENVIO, [{'id': 1}])}, **options)

    def signed_get(self, application, key_id, secret='k' * 32):
        headers = RequestSigner(secret, key_id=key_id).headers_for('GET', '/v1/envios/1/', b'')
        return call(application, 'GET', '/v1/envios/1/', headers=headers.items())

    def test_the_key_id_that_signed_is_the_caller(self):
        door = self.door(authenticate=signed({'tienda': 'k' * 32, 'otro': 'k' * 32}))

        assert self.signed_get(door, 'tienda')[0] == 200
        status, body, _ = self.signed_get(door, 'otro')
        assert status == 403 and 'tienda' not in body['detail']

    def test_an_anonymous_door_serves_no_restricted_resource(self):
        status, body, _ = call(self.door(anonymous=True), 'GET', '/v1/envios/1/')

        assert status == 401 and 'not authenticated' in body['detail']

    def test_a_trusted_identity_header_is_a_user_never_a_caller(self):
        # REMOTE_MODEL_TRUST_IDENTITY_HEADERS lets a gateway say which user a
        # request is for. It does not let anyone say which service sent it.
        with override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=True):
            status, _, _ = call(self.door(anonymous=True), 'GET', '/v1/envios/1/',
                                headers=[('X-User-Id', 'tienda')])

        assert status == 401


class TestAKeyStillInUse:
    @override_settings(REMOTE_MODEL_IDEMPOTENCY_WAIT=0)
    def test_the_409_says_when_to_ask_again(self):
        # Retry-After is what tells the client this 409 is not a conflict.
        import threading
        entered, release = threading.Event(), threading.Event()

        def slow(values):
            entered.set()
            release.wait(5)
            return values
        application = app(hooks={'Pieza': {'create': slow}})
        key = [('Idempotency-Key', 'k')]
        first = threading.Thread(target=call, args=(application, 'POST', '/v1/piezas/',
                                                    {'nombre': 'tuerca'}), kwargs={'headers': key})
        first.start()
        entered.wait(5)
        try:
            status, body, headers = call(application, 'POST', '/v1/piezas/',
                                         {'nombre': 'tuerca'}, headers=key)
        finally:
            release.set()
            first.join(5)
        assert status == 409 and headers['Retry-After'] == '1'
        assert 'still being served' in body['detail']


# --- readiness -----------------------------------------------------------------------

class WithACheck(MemoryStore):
    """A memory store whose ready() answers what the test sets."""

    def __init__(self, answer):
        super().__init__(PIEZA, [])
        self.answer = answer
        self.asked = 0

    def ready(self):
        self.asked += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class ADownNonceStore:
    """What REMOTE_MODEL_SIGNATURE_NONCE_STORE can name: a shared store that is down."""

    def ready(self):
        raise ConnectionError('redis://:hunter2@10.0.0.1:6379 is down')


class TestReady:
    def test_it_is_ready_when_every_store_answers(self):
        store = WithACheck(True)

        status, body, _ = call(ContractApp(Taller, {'Pieza': store}, anonymous=True),
                               'GET', '/_ready')

        assert (status, body['status'], store.asked) == (200, 'ready', 1)

    @pytest.mark.parametrize('answer', [False, ConnectionError('postgres://u:pw@db/x')])
    def test_a_store_that_fails_or_says_no_makes_it_503_and_names_the_store(self, answer):
        application = ContractApp(Taller, {'Pieza': WithACheck(answer)}, anonymous=True)

        status, body, _ = call(application, 'GET', '/_ready')

        assert status == 503
        assert body['failing'] == ['Pieza store']
        # The error is logged by its class, never answered: its text can hold
        # the address, and the password, it failed to reach.
        assert 'pw' not in json.dumps(body)

    def test_a_store_without_a_check_is_not_asked_and_liveness_asks_nothing(self):
        store = WithACheck(False)
        application = app()           # a MemoryStore, which has no ready()

        assert call(application, 'GET', '/_ready')[0] == 200
        assert call(ContractApp(Taller, {'Pieza': store}, anonymous=True),
                    'GET', '/_health')[0] == 200
        assert store.asked == 0

    def test_a_shared_store_the_settings_name_is_checked_too(self):
        with override_settings(
                REMOTE_MODEL_SIGNATURE_NONCE_STORE='tests.core.test_serving.ADownNonceStore'):
            status, body, _ = call(app(), 'GET', '/_ready')

        assert (status, body['failing']) == (503, ['nonce store'])
        assert 'hunter2' not in json.dumps(body)

    def test_it_needs_no_authentication(self):
        # An orchestrator's probe cannot sign.
        application = app(anonymous=False, authenticate=signed(keys={'k': 's' * 32}))

        assert call(application, 'GET', '/_ready')[0] == 200
        assert call(application, 'GET', '/v1/piezas/')[0] == 401

    def test_an_async_check_is_awaited_on_the_loop(self):
        import asyncio

        class Awaited(WithACheck):
            async def ready(self):
                await asyncio.sleep(0)
                return False

        application = ContractApp(Taller, {'Pieza': Awaited(None)}, anonymous=True)
        answer = asyncio.run(application.aready())

        assert (answer.status, answer.data['failing']) == (503, ['Pieza store'])
