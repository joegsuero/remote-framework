"""The ASGI middlewares, driven as plain ASGI: no framework, no server.

They are what Django's three middlewares are, for any ASGI app. What FastAPI
and Starlette make of them is in ``tests/integration/test_framework_middlewares.py``.
"""
import asyncio
import json
from decimal import Decimal

import pytest
from django.test import override_settings

from remote_framework import Field, Resource, contract_of, service
from remote_framework.asgi import (
    RemoteContextMiddleware,
    RemoteDeadlineMiddleware,
    RemoteSignatureMiddleware,
    asgi_app,
)
from remote_framework.context import current_caller, current_context
from remote_framework.deadlines import current_deadline
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import MemoryStore
from remote_framework.serving import signed
from remote_framework.signing import RequestSigner

KEYS = {'pedidos': 's3cret'}


class Recording:
    """An ASGI app that answers 200 and remembers what it ran under."""

    def __init__(self, headers=()):
        self.seen = None
        self.headers = list(headers)

    async def __call__(self, scope, receive, send):
        message = await receive()
        self.seen = {'caller': current_caller(), 'context': current_context(),
                     'deadline': current_deadline(), 'body': message.get('body', b''),
                     'state': dict(scope.get('state') or {})}
        await send({'type': 'http.response.start', 'status': 200, 'headers': self.headers})
        await send({'type': 'http.response.body', 'body': b'ok'})


def call(application, method='GET', path='/x/', headers=(), body=b'', chunks=1,
         root_path='', query=b''):
    """``(status, [(header, value)], body)``; the body arrives in ``chunks`` pieces."""
    size = max(1, -(-len(body) // chunks))
    pieces = [body[i:i + size] for i in range(0, len(body), size)] or [b'']
    messages = [{'type': 'http.request', 'body': piece, 'more_body': i < len(pieces) - 1}
                for i, piece in enumerate(pieces)]
    messages.append({'type': 'http.disconnect'})
    sent = []

    async def receive():
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    scope = {'type': 'http', 'method': method, 'path': path, 'root_path': root_path,
             'query_string': query, 'scheme': 'http', 'server': ('testserver', 80),
             'headers': [(name.lower().encode('latin-1'), value.encode('latin-1'))
                         for name, value in headers]}
    asyncio.run(application(scope, receive, send))
    start = sent[0]
    return (start['status'],
            [(name.decode('latin-1'), value.decode('latin-1'))
             for name, value in start['headers']],
            b''.join(message.get('body', b'') for message in sent[1:]))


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

    def test_without_a_header_or_a_ceiling_nothing_is_installed(self):
        app = Recording()
        call(RemoteDeadlineMiddleware(app))

        assert app.seen['deadline'] is None


class TestTheContext:
    def test_the_correlation_id_is_adopted_and_echoed_back(self):
        app = Recording()
        _, headers, _ = call(RemoteContextMiddleware(app),
                             headers=[('X-Correlation-Id', 'abc')])

        assert app.seen['context'].correlation_id == 'abc'
        assert dict(headers)['x-correlation-id'] == 'abc'

    def test_the_echo_replaces_one_the_app_set_rather_than_adding_a_second(self):
        app = Recording(headers=[(b'X-Correlation-Id', b'other')])
        _, headers, _ = call(RemoteContextMiddleware(app), headers=[('X-Correlation-Id', 'abc')])

        assert headers == [('x-correlation-id', 'abc')]

    def test_a_missing_correlation_id_is_generated_and_the_context_is_put_back(self):
        app = Recording()
        _, headers, _ = call(RemoteContextMiddleware(app))

        assert dict(headers)['x-correlation-id'] == app.seen['context'].correlation_id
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

    def test_a_subclass_reads_the_tenant_from_wherever_the_app_keeps_it(self):
        class FromScope(RemoteContextMiddleware):
            def get_tenant(self, scope):
                return scope['path'].split('/')[1]

        app = Recording()
        call(FromScope(app), path='/acme/x/')

        assert app.seen['context'].tenant == 'acme'

    def test_a_lifespan_connection_passes_straight_through(self):
        seen = []

        async def app(scope, receive, send):
            seen.append(scope['type'])

        asyncio.run(RemoteContextMiddleware(app)({'type': 'lifespan'}, None, None))
        assert seen == ['lifespan']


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
        assert dict(headers)['content-type'] == 'application/json'
        assert app.seen is None

    def test_a_signed_request_reaches_the_app_with_the_body_it_carried(self):
        # The middleware has read the body to check it; the app must still
        # get every byte, even when it arrived in pieces.
        app = Recording()
        body = json.dumps({'nombre': 'eje', 'precio': '2.50'}).encode()
        status, _, _ = call(RemoteSignatureMiddleware(app), 'POST', body=body, chunks=3,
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
        assert dict(headers)['x-remote-dependency'] == 'failed'

    def test_the_key_that_signed_is_the_caller_while_the_app_runs(self):
        app = Recording()
        call(RemoteSignatureMiddleware(app), headers=signed_headers('GET', '/x/'))

        assert app.seen['caller'] == 'pedidos'
        assert app.seen['state']['remote_caller'] == 'pedidos'
        assert current_caller() is None

    def test_a_replay_is_refused(self):
        sent = signed_headers('GET', '/x/')
        middleware = RemoteSignatureMiddleware(Recording())
        call(middleware, headers=sent)

        status, _, body = call(middleware, headers=sent)
        assert status == 401 and 'already been seen' in json.loads(body)['detail']

    def test_the_signature_covers_the_mount_point_and_the_query(self):
        app = Recording()
        status, _, _ = call(RemoteSignatureMiddleware(app), path='/x/', root_path='/api',
                            query=b'a=1', headers=signed_headers('GET', '/api/x/?a=1'))

        assert status == 200

    @override_settings(REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES=['/api/'])
    def test_a_path_outside_the_prefixes_is_served_unsigned_and_untouched(self):
        app = Recording()
        status, _, _ = call(RemoteSignatureMiddleware(app), 'POST', path='/health',
                            body=b'ping')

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
    return asgi_app(Taller, {'Pieza': store}, **options)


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
                               REMOTE_MODEL_SIGNATURE_NONCE_STORE='tests.core.test_asgi.SharedNonces'):
            yield

    def test_a_signed_door_takes_the_verified_caller_instead_of_checking_again(self):
        # Checking again would find the nonce already spent, and refuse a
        # good request as a replay.
        application = RemoteSignatureMiddleware(door(authenticate=signed()))
        status, _, _ = call(application, path='/v1/piezas/',
                            headers=signed_headers('GET', '/v1/piezas/'))

        assert status == 200

    def test_an_anonymous_door_serves_the_caller_the_middleware_verified(self):
        # The resource names its callers: with no caller it would be a 401.
        application = RemoteSignatureMiddleware(door(anonymous=True))
        status, _, _ = call(application, path='/v1/piezas/',
                            headers=signed_headers('GET', '/v1/piezas/'))

        assert status == 200

    def test_a_header_cannot_pretend_the_middleware_ran(self):
        # Only the middleware writes the verified caller, in the scope; a
        # caller who writes the word in a header gets nothing for it.
        status, _, _ = call(door(authenticate=signed()), path='/v1/piezas/',
                            headers=[('Remote-Signed-By', 'pedidos')])

        assert status == 401


# --- the size of a body --------------------------------------------------------------

class TestTheBodyHasALimit:
    def chunks(self, *parts):
        """An ASGI receive() that hands out ``parts`` and counts what it gave."""
        given = []

        async def receive():
            index = len(given)
            given.append(index)
            return {'type': 'http.request', 'body': parts[index],
                    'more_body': index < len(parts) - 1}
        return receive, given

    def test_a_declared_length_over_the_limit_is_refused_before_reading(self, settings):
        from remote_framework.asgi import read_body
        from remote_framework.serving import Headers as H
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 10
        receive, given = self.chunks(b'x' * 11)

        assert asyncio.run(read_body(receive, H([('content-length', '11')]))) is None
        assert given == []

    def test_a_chunked_body_is_refused_once_it_passes_the_limit(self, settings):
        from remote_framework.asgi import read_body
        from remote_framework.serving import Headers as H
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 10
        receive, given = self.chunks(b'x' * 6, b'x' * 6, b'x' * 6, b'x' * 6)

        assert asyncio.run(read_body(receive, H([]))) is None
        assert len(given) == 2          # the rest was never asked for

    def test_none_reads_any_size_and_the_limit_itself_is_allowed(self, settings):
        from remote_framework.asgi import read_body
        from remote_framework.serving import Headers as H
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 10
        receive, _ = self.chunks(b'x' * 4, b'x' * 6)
        assert asyncio.run(read_body(receive, H([]))) == b'x' * 10

        settings.REMOTE_MODEL_MAX_BODY_SIZE = None
        receive, _ = self.chunks(b'x' * 4000, b'x' * 4000)
        assert asyncio.run(read_body(receive, H([]))) == b'x' * 8000


# --- another service's errors on the app's own routes -------------------------------

ESCAPED = [
    (lambda e: e.RemoteValidationError('no', 400, {'cantidad': ['solo 2']}), 400),
    (lambda e: e.RemoteNotFound('gone', 404), 404),
    (lambda e: e.RemoteConflict('taken', 409), 409),
    (lambda e: e.RemoteUnavailable('down', 503), 503),
    (lambda e: e.RemoteConnectionError('refused'), 503),
    (lambda e: e.RemoteTimeout('slow'), 504),
    (lambda e: e.RemoteRateLimited('too many', 429, retry_after=2), 503),
    (lambda e: e.RemoteAuthenticationError('bad key', 401), 502),
]


class TestRemoteErrorMiddleware:
    def serve(self, app):
        from remote_framework.asgi import RemoteErrorMiddleware
        sent = []

        async def receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}

        async def send(message):
            sent.append(message)

        scope = {'type': 'http', 'method': 'GET', 'path': '/escaparate', 'headers': [],
                 'query_string': b''}
        asyncio.run(RemoteErrorMiddleware(app)(scope, receive, send))
        start = next(m for m in sent if m['type'] == 'http.response.start')
        body = b''.join(m.get('body', b'') for m in sent if m['type'] == 'http.response.body')
        return start['status'], dict(start['headers']), json.loads(body)

    @pytest.mark.parametrize('raised, status', ESCAPED)
    def test_it_is_answered_by_whose_fault_it_is(self, raised, status):
        from remote_framework import exceptions

        async def app(scope, receive, send):
            raise raised(exceptions)

        answer_status, headers, body = self.serve(app)

        assert answer_status == status
        if status == 400:
            assert body == {'detail': {'cantidad': ['solo 2']}}
        assert (headers.get(b'x-remote-dependency') == b'failed') == (status >= 500)

    def test_any_other_error_and_one_after_the_response_started_are_the_servers(self):
        from remote_framework import exceptions

        async def broken(scope, receive, send):
            raise RuntimeError('a bug of this service')

        async def late(scope, receive, send):
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            raise exceptions.RemoteTimeout('slow')

        with pytest.raises(RuntimeError):
            self.serve(broken)
        with pytest.raises(exceptions.RemoteTimeout):
            self.serve(late)
