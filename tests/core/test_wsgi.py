"""The WSGI middlewares, driven as plain WSGI: no framework, no server.

They are what Django's three middlewares are, for any WSGI app. What Flask
makes of them is in ``tests/integration/test_framework_middlewares.py``.
"""
import io
import json
from decimal import Decimal

import pytest
from django.test import override_settings

from remote_framework import Field, Resource, contract_of, service
from remote_framework.context import current_caller, current_context
from remote_framework.deadlines import current_deadline
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import MemoryStore
from remote_framework.serving import signed
from remote_framework.signing import RequestSigner
from remote_framework.wsgi import (
    RemoteContextMiddleware,
    RemoteDeadlineMiddleware,
    RemoteSignatureMiddleware,
    wsgi_app,
)

KEYS = {'pedidos': 's3cret'}


class Recording:
    """A WSGI app that answers 200 and remembers what it ran under."""

    def __init__(self, headers=()):
        self.seen = None
        self.headers = list(headers)

    def __call__(self, environ, start_response):
        length = int(environ.get('CONTENT_LENGTH') or 0)
        self.seen = {'caller': current_caller(), 'context': current_context(),
                     'deadline': current_deadline(),
                     'body': environ['wsgi.input'].read(length) if length else b'',
                     'signed_by': environ.get('remote.signed_by')}
        start_response('200 OK', list(self.headers))
        return [b'ok']


def call(application, method='GET', path='/x/', headers=(), body=b'', script_name='',
         query='', chunked=False):
    """``(status, [(header, value)], body)``."""
    environ = {'REQUEST_METHOD': method, 'PATH_INFO': path, 'SCRIPT_NAME': script_name,
               'QUERY_STRING': query, 'SERVER_NAME': 'testserver', 'SERVER_PORT': '80',
               'wsgi.url_scheme': 'http', 'wsgi.input': io.BytesIO(body)}
    if chunked:
        environ['wsgi.input_terminated'] = True
    elif body:
        environ['CONTENT_LENGTH'] = str(len(body))
    for name, value in headers:
        environ['HTTP_' + name.upper().replace('-', '_')] = value
    answer = {}

    def start_response(status, response_headers, exc_info=None):
        answer['status'], answer['headers'] = status, response_headers

    content = b''.join(application(environ, start_response))
    return int(answer['status'].split()[0]), answer['headers'], content


def signed_headers(method, full_path, body=b'', secret='s3cret', key_id='pedidos'):
    return list(RequestSigner(secret, key_id=key_id).headers_for(method, full_path, body).items())


class TestTheDeadline:
    def test_the_callers_budget_is_in_force_while_the_app_runs(self):
        app = Recording()
        call(RemoteDeadlineMiddleware(app), headers=[('X-Request-Deadline-Ms', '2000')])

        assert app.seen['deadline'].remaining() == pytest.approx(2.0, abs=0.1)
        assert current_deadline() is None

    @override_settings(REMOTE_MODEL_DEADLINE=10.0)
    def test_a_caller_cannot_inflate_the_local_ceiling(self):
        app = Recording()
        call(RemoteDeadlineMiddleware(app), headers=[('X-Request-Deadline-Ms', '900000')])

        assert app.seen['deadline'].remaining() == pytest.approx(10.0, abs=0.1)


class TestTheContext:
    def test_the_correlation_id_is_adopted_and_echoed_back(self):
        app = Recording()
        _, headers, _ = call(RemoteContextMiddleware(app), headers=[('X-Correlation-Id', 'abc')])

        assert app.seen['context'].correlation_id == 'abc'
        assert dict(headers)['X-Correlation-Id'] == 'abc'

    def test_the_echo_replaces_one_the_app_set_rather_than_adding_a_second(self):
        app = Recording(headers=[('x-correlation-id', 'other')])
        _, headers, _ = call(RemoteContextMiddleware(app), headers=[('X-Correlation-Id', 'abc')])

        assert headers == [('X-Correlation-Id', 'abc')]

    def test_the_context_is_put_back_once_the_app_returns(self):
        call(RemoteContextMiddleware(Recording()), headers=[('X-Correlation-Id', 'abc')])

        assert current_context().correlation_id is None

    def test_identity_headers_are_not_believed_by_default(self):
        app = Recording()
        call(RemoteContextMiddleware(app), headers=[('X-User-Id', '1')])

        assert app.seen['context'].user_id is None

    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=True)
    def test_identity_headers_are_believed_when_a_gateway_vouches_for_them(self):
        app = Recording()
        call(RemoteContextMiddleware(app), headers=[('X-User-Id', '1'), ('X-Tenant-Id', 'a')])

        assert (app.seen['context'].user_id, app.seen['context'].tenant) == ('1', 'a')


class TestTheSignature:
    @pytest.fixture(autouse=True)
    def signing_keys(self):
        with override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS):
            yield

    def test_it_refuses_to_start_without_keys(self):
        with override_settings(REMOTE_MODEL_SIGNING_KEYS=None):
            with pytest.raises(ConfigurationError, match='RemoteSignatureMiddleware'):
                RemoteSignatureMiddleware(Recording())

    def test_an_unsigned_request_is_a_401_and_never_reaches_the_app(self):
        app = Recording()
        status, headers, body = call(RemoteSignatureMiddleware(app), 'POST', body=b'{}')

        assert status == 401 and 'not signed' in json.loads(body)['detail']
        assert ('Content-Type', 'application/json') in headers
        assert app.seen is None

    def test_a_signed_request_reaches_the_app_with_the_body_it_carried(self):
        app = Recording()
        body = json.dumps({'nombre': 'eje'}).encode()
        status, _, _ = call(RemoteSignatureMiddleware(app), 'POST', body=body,
                            headers=signed_headers('POST', '/x/', body))

        assert status == 200 and app.seen['body'] == body

    def test_a_chunked_body_is_checked_and_handed_on_too(self):
        app = Recording()
        body = b'{"nombre": "eje"}'
        status, _, _ = call(RemoteSignatureMiddleware(app), 'POST', body=body, chunked=True,
                            headers=signed_headers('POST', '/x/', body))

        assert status == 200 and app.seen['body'] == body

    def test_its_redis_failing_is_a_503_marked_as_a_dependency(self):
        # The caller's breaker must not count it against this service.
        from remote_framework.redis import SharedStoreUnavailable

        class Down:
            def add_if_new(self, nonce, ttl):
                raise SharedStoreUnavailable('Redis did not answer (ConnectionError)')

        app = Recording()
        middleware = RemoteSignatureMiddleware(app)
        middleware.gate.verifier.nonce_store = Down()
        status, headers, _ = call(middleware, headers=signed_headers('GET', '/x/'))

        assert status == 503 and app.seen is None
        assert dict(headers)['X-Remote-Dependency'] == 'failed'

    def test_the_key_that_signed_is_the_caller_while_the_app_runs(self):
        app = Recording()
        call(RemoteSignatureMiddleware(app), headers=signed_headers('GET', '/x/'))

        assert app.seen['caller'] == 'pedidos' and app.seen['signed_by'] == 'pedidos'
        assert current_caller() is None

    def test_a_replay_is_refused(self):
        sent = signed_headers('GET', '/x/')
        middleware = RemoteSignatureMiddleware(Recording())
        call(middleware, headers=sent)

        status, _, body = call(middleware, headers=sent)
        assert status == 401 and 'already been seen' in json.loads(body)['detail']

    def test_the_signature_covers_the_mount_point_and_the_query(self):
        status, _, _ = call(RemoteSignatureMiddleware(Recording()), script_name='/api',
                            query='a=1', headers=signed_headers('GET', '/api/x/?a=1'))

        assert status == 200

    @override_settings(REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES=['/api/'])
    def test_a_path_outside_the_prefixes_is_served_unsigned_and_untouched(self):
        app = Recording()
        status, _, _ = call(RemoteSignatureMiddleware(app), 'POST', path='/health', body=b'ping')

        assert status == 200 and app.seen['body'] == b'ping' and app.seen['caller'] is None


@service(name='taller', version='v1')
class Taller:
    class Pieza(Resource, operations=['list', 'get'], callers=['pedidos']):
        id: int = Field(pk=True)
        nombre: str = Field(max_length=50)
        precio: Decimal = Field()


def door(**options):
    store = MemoryStore(contract_of(Taller).resource('Pieza'),
                        [{'id': 1, 'nombre': 'eje', 'precio': Decimal('2.5')}])
    return wsgi_app(Taller, {'Pieza': store}, **options)


class SharedNonces:
    """One replay store for every verifier, as Redis is for every worker.

    With the per-process default, the middleware and the door would each
    keep their own nonces, and a door that verified again would pass here
    and fail in production.
    """

    seen = set()

    def add_if_new(self, nonce, ttl):
        if nonce in self.seen:
            return False
        self.seen.add(nonce)
        return True


class TestADoorBehindTheSignatureMiddleware:
    @pytest.fixture(autouse=True)
    def signing_keys(self):
        SharedNonces.seen.clear()
        with override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS,
                               REMOTE_MODEL_SIGNATURE_NONCE_STORE='tests.core.test_wsgi.SharedNonces'):
            yield

    def test_a_signed_door_takes_the_verified_caller_instead_of_checking_again(self):
        # Checking again would find the nonce already spent, and refuse a
        # good request as a replay.
        application = RemoteSignatureMiddleware(door(authenticate=signed()))
        status, _, _ = call(application, path='/v1/piezas/',
                            headers=signed_headers('GET', '/v1/piezas/'))

        assert status == 200

    def test_an_anonymous_door_serves_the_caller_the_middleware_verified(self):
        application = RemoteSignatureMiddleware(door(anonymous=True))
        status, _, _ = call(application, path='/v1/piezas/',
                            headers=signed_headers('GET', '/v1/piezas/'))

        assert status == 200

    def test_a_header_cannot_pretend_the_middleware_ran(self):
        # A header arrives as HTTP_REMOTE_SIGNED_BY, never as the environ key
        # the middleware writes.
        status, _, _ = call(door(authenticate=signed()), path='/v1/piezas/',
                            headers=[('Remote.Signed-By', 'pedidos')])

        assert status == 401


# --- the size of a body --------------------------------------------------------------

class TestTheBodyHasALimit:
    def test_a_declared_length_over_the_limit_is_refused_before_reading(self, settings):
        from remote_framework.wsgi import read_body
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 10
        stream = io.BytesIO(b'x' * 11)

        assert read_body({'wsgi.input': stream, 'CONTENT_LENGTH': '11'}) is None
        assert stream.tell() == 0

    def test_a_chunked_body_is_read_one_byte_past_the_limit_at_most(self, settings):
        from remote_framework.wsgi import read_body
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 10
        stream = io.BytesIO(b'x' * 1000)

        assert read_body({'wsgi.input': stream, 'wsgi.input_terminated': True}) is None
        assert stream.tell() == 11

    def test_a_chunked_body_within_the_limit_is_read_whole(self, settings):
        from remote_framework.wsgi import read_body
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 10

        assert read_body({'wsgi.input': io.BytesIO(b'x' * 10),
                          'wsgi.input_terminated': True}) == b'x' * 10


# --- another service's errors on the app's own views --------------------------------

class TestRemoteErrorMiddleware:
    @pytest.mark.parametrize('raised, status', [
        (lambda e: e.RemoteValidationError('no', 400, {'cantidad': ['solo 2']}), 400),
        (lambda e: e.RemoteNotFound('gone', 404), 404),
        (lambda e: e.RemoteUnavailable('down', 503), 503),
        (lambda e: e.RemoteTimeout('slow'), 504),
        (lambda e: e.RemoteRateLimited('too many', 429, retry_after=2), 503),
        (lambda e: e.RemoteAuthenticationError('bad key', 401), 502),
    ])
    def test_it_is_answered_by_whose_fault_it_is(self, raised, status):
        from remote_framework import exceptions
        from remote_framework.wsgi import RemoteErrorMiddleware
        started = []

        def app(environ, start_response):
            raise raised(exceptions)

        def start_response(status_line, headers, exc_info=None):
            started.append((status_line, dict(headers)))

        body = b''.join(RemoteErrorMiddleware(app)({}, start_response))

        assert started[0][0].startswith(str(status))
        assert (started[0][1].get('X-Remote-Dependency') == 'failed') == (status >= 500)
        if status == 400:
            assert json.loads(body) == {'detail': {'cantidad': ['solo 2']}}

    def test_any_other_error_is_the_servers(self):
        from remote_framework.wsgi import RemoteErrorMiddleware

        def app(environ, start_response):
            raise RuntimeError('a bug of this service')

        with pytest.raises(RuntimeError):
            RemoteErrorMiddleware(app)({}, lambda *args: None)
