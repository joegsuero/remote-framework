"""Who a request is for, when a trusted caller says so (HALLAZGOS_PRODUCCION P-14).

A gateway authenticates the end user and calls the next service signing with
its own key. Before, the next service saw only the key id: the user was lost
on the first hop, unless `REMOTE_MODEL_TRUST_IDENTITY_HEADERS = True` let
*anyone* name any user. A list of callers believes only those, and only for
headers their signature covers (`X-Signature-Identity`, ADR-038). The caller
stays what `current_caller()` says; the user is the request's `user_id`.
"""
from decimal import Decimal

import pytest
import requests
from django.test import RequestFactory, override_settings

from remote_framework import asgi as asgi_middleware
from remote_framework import config, inbound, middleware
from remote_framework import wsgi as wsgi_middleware
from remote_framework.context import current_caller, current_context
from remote_framework.handler import MemoryStore
from remote_framework.serving import ContractApp, signed
from remote_framework.signing import IDENTITY_HEADER, RequestSigner, SignatureVerifier
from tests.core.test_serving import PIEZA, Taller, call

KEYS = {'pasarela': 'k' * 32, 'tienda': 't' * 32}
GATEWAY = ['pasarela']


def signed_headers(key_id, path='/v1/piezas/1/', vouch=True, **identity):
    """What a caller of this version sends: the signature, and the identity it vouches for."""
    sent = {name: value for name, value in (('X-User-Id', identity.get('user')),
                                            ('X-Tenant-Id', identity.get('tenant'))) if value}
    signer = RequestSigner(KEYS[key_id], key_id=key_id)
    return {**sent, **signer.headers_for('GET', path, b'', sent if vouch else None)}


@pytest.fixture
def door():
    seen = {}

    class Watching(MemoryStore):
        def get(self, pk):
            seen['user'] = current_context().user_id
            seen['tenant'] = current_context().tenant
            seen['caller'] = current_caller()
            return super().get(pk)

    store = Watching(PIEZA, [{'id': 1, 'nombre': 'eje', 'precio': Decimal(1)}])
    application = ContractApp(Taller, {'Pieza': store}, authenticate=signed(KEYS))

    def get(headers):
        status, _, _ = call(application, 'GET', '/v1/piezas/1/', headers=list(headers.items()))
        assert status == 200
        return seen

    with override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS):
        yield get


class TestAGatewayActingForAUser:
    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=GATEWAY)
    def test_the_user_it_names_is_the_user_and_it_stays_the_caller(self, door):
        seen = door(signed_headers('pasarela', user='ana', tenant='norte'))

        assert seen == {'user': 'ana', 'tenant': 'norte', 'caller': 'pasarela'}

    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=GATEWAY)
    def test_a_caller_not_on_the_list_is_not_believed(self, door):
        seen = door(signed_headers('tienda', user='ana', tenant='norte'))

        assert seen == {'user': 'tienda', 'tenant': None, 'caller': 'tienda'}

    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=GATEWAY)
    def test_a_user_changed_on_the_way_is_not_believed(self, door):
        headers = signed_headers('pasarela', user='ana')
        headers['X-User-Id'] = 'admin'

        assert door(headers)['user'] == 'pasarela'

    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=GATEWAY)
    def test_a_user_outside_the_signature_is_not_believed(self, door):
        # What a caller on an older version sends: the header, unvouched.
        assert door(signed_headers('pasarela', vouch=False, user='ana'))['user'] == 'pasarela'

    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=GATEWAY)
    def test_a_vouch_moved_to_another_request_is_not_believed(self, door):
        # Bound to the nonce: a vouch for 'ana' taken from one request does
        # not name her on another, even one the same gateway signed.
        theirs = signed_headers('pasarela', user='ana')
        mine = signed_headers('pasarela', user='admin')
        mine[IDENTITY_HEADER] = theirs[IDENTITY_HEADER]
        mine['X-User-Id'] = 'ana'

        assert door(mine)['user'] == 'pasarela'

    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=True)
    def test_true_keeps_the_signer_as_the_user(self, door):
        # As before: under True, what this process authenticated wins.
        assert door(signed_headers('pasarela', user='ana'))['user'] == 'pasarela'

    def test_off_nobody_names_a_user(self, door):
        assert door(signed_headers('pasarela', user='ana', tenant='norte')) == {
            'user': 'pasarela', 'tenant': None, 'caller': 'pasarela'}


class TestTheSetting:
    @pytest.mark.parametrize('value, read', [
        (False, False), (True, True), ('pasarela', frozenset({'pasarela'})),
        (['pasarela', 'tienda'], frozenset({'pasarela', 'tienda'})), ([], False), ('', False)])
    def test_it_is_off_true_or_the_callers(self, value, read):
        with override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=value):
            assert inbound.identity_trust() == read

    @pytest.mark.parametrize('text, read', [
        ('true', True), ('false', False), ('["pasarela"]', ['pasarela'])])
    def test_from_the_environment(self, text, read):
        # 'false' read as text would be a caller named "false", and true.
        found = config.settings_from_env({'REMOTE_MODEL_TRUST_IDENTITY_HEADERS': text})
        assert found['REMOTE_MODEL_TRUST_IDENTITY_HEADERS'] == read

    @override_settings(REMOTE_MODEL_TRUST_IDENTITY_HEADERS=GATEWAY)
    def test_a_caller_with_no_signature_is_vouched_for_by_its_channel(self):
        # A client certificate: nothing to sign the headers with, and nothing
        # between the two ends to change them.
        assert inbound.trusted_user({'X-User-Id': 'ana'}, caller='pasarela') == 'ana'
        assert inbound.trusted_user({'X-User-Id': 'ana'}, caller='tienda') is None
        assert inbound.trusted_user({'X-User-Id': 'ana'}) is None


class TestTheSigner:
    def test_it_vouches_only_for_identity_headers_that_are_there(self):
        signer = RequestSigner('s3cret', key_id='pasarela')

        assert IDENTITY_HEADER not in signer.headers_for('GET', '/', b'', {'Accept': '*/*'})
        assert IDENTITY_HEADER in signer.headers_for('GET', '/', b'', {'x-user-id': 'ana'})

    def test_a_renamed_header_is_vouched_for_under_its_name(self):
        signer = RequestSigner('s3cret', key_id='p', identity_headers=('X-Usuario', 'X-Org'))
        headers = {'X-Usuario': 'ana'}
        headers.update(signer.headers_for('GET', '/', b'', headers))

        verifier = SignatureVerifier({'p': 's3cret'})
        assert verifier.vouches_for(headers, ('X-Usuario', 'X-Org'))
        assert not verifier.vouches_for(headers)

    def test_a_requests_session_vouches_for_the_headers_it_sends(self):
        # HttpBackend installs the signer as session.auth: what it signs is
        # the prepared request, propagated context headers included.
        prepared = requests.Request('GET', 'http://pedidos/v1/x/',
                                    headers={'X-User-Id': 'ana'}).prepare()
        RequestSigner('s3cret', key_id='p')(prepared)

        assert SignatureVerifier({'p': 's3cret'}).vouches_for(prepared.headers)

    def test_an_old_verifier_still_accepts_the_request(self):
        # The vouch is a header of its own: the signed string is unchanged,
        # so a service not yet upgraded verifies the new caller as before.
        headers = signed_headers('pasarela', path='/x', user='ana')
        verifier = SignatureVerifier(KEYS)

        assert verifier.verify('GET', '/x', headers, b'') == 'pasarela'


class TestEveryDoor:
    """The context middlewares, behind their signature middleware, read it alike."""

    @pytest.fixture(autouse=True)
    def gateway(self):
        with override_settings(REMOTE_MODEL_SIGNING_KEYS=KEYS,
                               REMOTE_MODEL_TRUST_IDENTITY_HEADERS=GATEWAY):
            yield

    def test_wsgi(self):
        headers = signed_headers('pasarela', user='ana', tenant='norte')
        environ = {'HTTP_' + name.upper().replace('-', '_'): value
                   for name, value in headers.items()}
        environ[wsgi_middleware.SIGNED_BY_ENVIRON] = 'pasarela'
        context = wsgi_middleware.RemoteContextMiddleware(lambda e, s: [])

        assert context.get_user_id(environ) == 'ana'
        assert context.get_tenant(environ) == 'norte'
        environ[wsgi_middleware.SIGNED_BY_ENVIRON] = 'tienda'
        assert context.get_user_id(environ) == 'tienda'
        assert context.get_tenant(environ) is None

    def test_asgi(self):
        headers = signed_headers('pasarela', user='ana', tenant='norte')
        scope = {'type': 'http', 'headers': [(name.lower().encode(), value.encode())
                                             for name, value in headers.items()],
                 'state': {asgi_middleware.SIGNED_BY_STATE: 'pasarela'}}
        context = asgi_middleware.RemoteContextMiddleware(None)

        assert context.get_user_id(scope) == 'ana'
        assert context.get_tenant(scope) == 'norte'
        scope['state'] = {}
        assert context.get_user_id(scope) is None

    def test_django(self):
        headers = signed_headers('pasarela', user='ana', tenant='norte')
        request = RequestFactory().get('/', **{
            'HTTP_' + name.upper().replace('-', '_'): value for name, value in headers.items()})
        request.signed_by = 'pasarela'
        context = middleware.RemoteContextMiddleware(lambda r: None)

        assert context.get_user_id(request) == 'ana'
        assert context.get_tenant(request) == 'norte'
        request.signed_by = None
        assert context.get_user_id(request) is None
