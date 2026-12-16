"""A rotated secret reaches the wire without rebuilding anything.

This is the property that makes a secret reference more than a nicer way to
spell `os.environ[...]`. The backend and the signature middleware are both
built once per process; if either resolved its key at construction and kept
the string, rotating the key would mean restarting every service that holds
it -- which is exactly the ceremony that makes teams stop rotating.
"""
import pytest
import responses
from django.test import RequestFactory, override_settings

from remote_framework.exceptions import ConfigurationError
from remote_framework.middleware import RemoteSignatureMiddleware
from remote_framework.secret import EnvSecret, FileSecret
from remote_framework.signing import RequestSigner, SignatureVerifier
from tests.models import FakeProduct

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'
EMPTY_PAGE = {'count': 0, 'results': []}
FIRST = 'first-signing-key-' + 'x' * 20
SECOND = 'second-signing-key-' + 'y' * 20


def build_backend():
    from remote_framework.backends.http import HttpBackend
    return HttpBackend(base_url=BASE_URL, max_retries=0)


def verifies_with(call, secret):
    request = call.request
    try:
        SignatureVerifier({'orders': secret}).verify(
            request.method, request.path_url, request.headers, request.body)
    except Exception:
        return False
    return True


class TestTheCallingSide:
    @responses.activate
    def test_the_backend_signs_with_the_key_the_reference_points_at(
            self, monkeypatch):
        monkeypatch.setenv('ORDERS_SIGNING_KEY', FIRST)
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with override_settings(
                REMOTE_MODEL_SIGNING_KEY=EnvSecret('ORDERS_SIGNING_KEY'),
                REMOTE_MODEL_SIGNING_KEY_ID='orders'):
            build_backend().list(FakeProduct)

        assert verifies_with(responses.calls[0], FIRST)

    @responses.activate
    def test_a_rotated_key_signs_the_next_request(self, monkeypatch):
        monkeypatch.setenv('ORDERS_SIGNING_KEY', FIRST)
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with override_settings(
                REMOTE_MODEL_SIGNING_KEY=EnvSecret('ORDERS_SIGNING_KEY'),
                REMOTE_MODEL_SIGNING_KEY_ID='orders'):
            backend = build_backend()
            backend.list(FakeProduct)
            monkeypatch.setenv('ORDERS_SIGNING_KEY', SECOND)
            backend.list(FakeProduct)

        assert verifies_with(responses.calls[0], FIRST)
        assert verifies_with(responses.calls[1], SECOND)
        assert not verifies_with(responses.calls[1], FIRST)

    def test_an_unreadable_key_stops_the_backend_being_built(
            self, monkeypatch):
        # At build time, where it reads as a configuration problem -- not as a
        # signature failure on the callee an hour later.
        monkeypatch.delenv('ORDERS_SIGNING_KEY', raising=False)

        with override_settings(
                REMOTE_MODEL_SIGNING_KEY=EnvSecret('ORDERS_SIGNING_KEY')):
            with pytest.raises(ConfigurationError, match='ORDERS_SIGNING_KEY'):
                build_backend()

    def test_the_signer_says_where_its_key_comes_from_and_nothing_else(
            self, monkeypatch):
        monkeypatch.setenv('ORDERS_SIGNING_KEY', FIRST)
        signer = RequestSigner(EnvSecret('ORDERS_SIGNING_KEY'), key_id='orders')

        assert 'ORDERS_SIGNING_KEY' in repr(signer)
        assert FIRST not in repr(signer)

    def test_a_literal_key_is_not_printed_either(self):
        assert FIRST not in repr(RequestSigner(FIRST))


class TestAuthMethodCredentials:
    """Token, Basic, JWT and OAuth2 credentials rotate as the signing key does."""

    @staticmethod
    def sent(call):
        return call.request.headers.get('Authorization')

    @pytest.mark.parametrize('method, settings, header', [
        ('token', {'REMOTE_MODEL_API_TOKEN': EnvSecret('CATALOG_CREDENTIAL')},
         lambda value: f'Token {value}'),
        ('token', {'REMOTE_MODEL_AUTH_CONFIG': {'token': EnvSecret('CATALOG_CREDENTIAL')}},
         lambda value: f'Token {value}'),
        ('basic', {'REMOTE_MODEL_BASIC_USERNAME': 'pedidos',
                   'REMOTE_MODEL_BASIC_PASSWORD': EnvSecret('CATALOG_CREDENTIAL')},
         lambda value: 'Basic ' + __import__('base64').b64encode(
             f'pedidos:{value}'.encode()).decode()),
        ('oauth2', {'REMOTE_MODEL_AUTH_CONFIG': {
            'access_token': EnvSecret('CATALOG_CREDENTIAL')}},
         lambda value: f'Bearer {value}'),
    ])
    @responses.activate
    def test_a_rotated_credential_is_sent_on_the_next_request(
            self, monkeypatch, method, settings, header):
        monkeypatch.setenv('CATALOG_CREDENTIAL', 'first-credential')
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        with override_settings(REMOTE_MODEL_AUTH_METHOD=method, **settings):
            backend = build_backend()
            backend.list(FakeProduct)
            monkeypatch.setenv('CATALOG_CREDENTIAL', 'second-credential')
            backend.list(FakeProduct)

        assert self.sent(responses.calls[0]) == header('first-credential')
        assert self.sent(responses.calls[1]) == header('second-credential')

    def test_a_jwt_signing_secret_is_read_when_it_is_used(self, monkeypatch):
        pytest.importorskip('jwt')
        from remote_framework.backends.auth import get_auth_method
        monkeypatch.setenv('JWT_SECRET', 'first-secret-' + 'x' * 32)
        auth = get_auth_method('jwt', secret_key=EnvSecret('JWT_SECRET'))
        first = auth.create_token({'sub': 'pedidos'})
        monkeypatch.setenv('JWT_SECRET', 'second-secret-' + 'y' * 32)

        assert auth.secret_key.startswith('second-secret-')
        assert auth.create_token({'sub': 'pedidos'}) != first

    @pytest.mark.parametrize('method, settings', [
        ('token', {'REMOTE_MODEL_API_TOKEN': EnvSecret('CATALOG_CREDENTIAL')}),
        # The client secret is only used when the access token runs out: an
        # hour into production, unless it is read once at build time.
        ('oauth2', {'REMOTE_MODEL_AUTH_CONFIG': {
            'access_token': 'still-valid', 'client_id': 'pedidos',
            'client_secret': EnvSecret('CATALOG_CREDENTIAL')}}),
        # The login password, only used once the token has expired; nothing
        # else reads it while the backend is built.
        ('jwt', {'REMOTE_MODEL_AUTH_CONFIG': {
            'token': 'eyJhbGciOiJub25lIn0.eyJzdWIiOiJwZWRpZG9zIn0.',
            'login_url': 'http://testserver/login', 'username': 'pedidos',
            'password': EnvSecret('CATALOG_CREDENTIAL')}}),
    ])
    def test_an_unreadable_credential_still_stops_the_backend_being_built(
            self, monkeypatch, method, settings):
        # Read per request now, and still read once at build time: a missing
        # variable is a startup error naming it, not a 401 an hour later.
        monkeypatch.delenv('CATALOG_CREDENTIAL', raising=False)

        with override_settings(REMOTE_MODEL_AUTH_METHOD=method, **settings):
            with pytest.raises(Exception, match='CATALOG_CREDENTIAL'):
                build_backend()

    @responses.activate
    def test_a_credential_given_to_a_remote_model_as_a_reference_is_sent_resolved(
            self, monkeypatch):
        # A reference in a model's remote_auth_config went straight to the
        # auth method, which put its repr in the header.
        from remote_framework.backends.http import HttpBackend
        monkeypatch.setenv('CATALOG_CREDENTIAL', 'model-credential')
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        HttpBackend(base_url=BASE_URL, max_retries=0, auth_method='token',
                    auth_config={'token': EnvSecret('CATALOG_CREDENTIAL')}).list(FakeProduct)

        assert self.sent(responses.calls[0]) == 'Token model-credential'


class TestTheAnsweringSide:
    @staticmethod
    def signed_request(secret, body=b'{"a": 1}'):
        headers = RequestSigner(secret, key_id='orders').headers_for(
            'POST', '/api/internal/x/', body)
        return RequestFactory().generic(
            'POST', '/api/internal/x/', data=body,
            content_type='application/json', headers=headers)

    @staticmethod
    def middleware(keys):
        from django.http import HttpResponse
        with override_settings(REMOTE_MODEL_SIGNING_KEYS=keys):
            return RemoteSignatureMiddleware(lambda request: HttpResponse('ok'))

    def test_the_middleware_verifies_against_a_referenced_key(
            self, monkeypatch):
        monkeypatch.setenv('ORDERS_SIGNING_KEY', FIRST)
        middleware = self.middleware({'orders': EnvSecret('ORDERS_SIGNING_KEY')})

        assert middleware(self.signed_request(FIRST)).status_code == 200

    def test_a_key_rotated_on_disk_is_used_without_a_restart(self, tmp_path):
        key_file = tmp_path / 'orders-key'
        key_file.write_text(FIRST, encoding='utf-8')
        reference = FileSecret(key_file, ttl=0)
        middleware = self.middleware({'orders': reference})
        assert middleware(self.signed_request(FIRST)).status_code == 200

        key_file.write_text(SECOND, encoding='utf-8')

        assert middleware(self.signed_request(SECOND)).status_code == 200
        assert middleware(self.signed_request(FIRST)).status_code == 401

    def test_an_unreadable_key_stops_the_process_booting(self, monkeypatch):
        monkeypatch.delenv('ORDERS_SIGNING_KEY', raising=False)

        with pytest.raises(ConfigurationError, match='ORDERS_SIGNING_KEY'):
            self.middleware({'orders': EnvSecret('ORDERS_SIGNING_KEY')})
