"""Signing, from the ORM down to the wire and back up into the middleware.

The two halves have to agree on one string. Almost every way of getting this
wrong is invisible in a unit test of either half: the caller signs the URL it
built, the callee verifies the path it received, and `params={...}` is added
in between. So the requests captured on the wire here are fed straight into
the verifier, and then into the middleware as a real Django request.
"""
import json

import pytest
import responses
from django.test import RequestFactory, override_settings

from remote_framework.exceptions import ConfigurationError
from remote_framework.middleware import RemoteSignatureMiddleware
from remote_framework.signing import (
    NONCE_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    RequestSigner,
    SignatureVerifier,
)
from tests.models import FakeProduct

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'
EMPTY_PAGE = {'count': 0, 'results': []}
SECRET = 'the-shared-secret'
KEY_ID = 'orders'


def build_backend(**kwargs):
    from remote_framework.backends.http import HttpBackend
    kwargs.setdefault('base_url', BASE_URL)
    kwargs.setdefault('max_retries', 0)
    return HttpBackend(**kwargs)


@pytest.fixture
def signing_backend():
    with override_settings(REMOTE_MODEL_SIGNING_KEY=SECRET,
                           REMOTE_MODEL_SIGNING_KEY_ID=KEY_ID):
        yield build_backend()


def verifier(**kwargs):
    kwargs.setdefault('keys', {KEY_ID: SECRET})
    return SignatureVerifier(**kwargs)


def verify(call, check=None):
    """Verify a request exactly as it went out."""
    request = call.request
    return (check or verifier()).verify(
        request.method, request.path_url, request.headers, request.body)


class TestWhatGoesOut:
    @responses.activate
    def test_the_signature_headers_are_on_the_wire(self, signing_backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        signing_backend.list(FakeProduct)

        headers = responses.calls[0].request.headers
        assert headers[SIGNATURE_HEADER].startswith('v1=')
        assert headers[TIMESTAMP_HEADER] and headers[NONCE_HEADER]

    @responses.activate
    def test_nothing_is_signed_without_a_key(self):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        build_backend().list(FakeProduct)

        assert SIGNATURE_HEADER not in responses.calls[0].request.headers

    @responses.activate
    def test_each_request_gets_its_own_nonce(self, signing_backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        signing_backend.list(FakeProduct)
        signing_backend.list(FakeProduct)

        nonces = {call.request.headers[NONCE_HEADER]
                  for call in responses.calls}
        assert len(nonces) == 2


class TestTheTwoHalvesAgree:
    @responses.activate
    def test_a_plain_get_verifies(self, signing_backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        signing_backend.list(FakeProduct)

        assert verify(responses.calls[0]) == KEY_ID

    @responses.activate
    def test_a_query_string_verifies(self, signing_backend):
        # The one that catches signing the wrong thing: `params={...}` is
        # added by `requests` after this library has built the URL, so a
        # signer that used the URL string would sign a path without them.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)

        signing_backend.list(FakeProduct, filters={'category': 'tools'},
                             limit=10)

        assert '?' in responses.calls[0].request.path_url
        assert verify(responses.calls[0]) == KEY_ID

    @responses.activate
    def test_a_body_verifies(self, signing_backend):
        responses.add(responses.POST, LIST_URL, json={'id': 1, 'name': 'w'},
                      status=201)

        signing_backend.create(FakeProduct, {'name': 'widget'})

        assert responses.calls[0].request.body
        assert verify(responses.calls[0]) == KEY_ID

    @responses.activate
    def test_a_changed_body_no_longer_verifies(self, signing_backend):
        responses.add(responses.POST, LIST_URL, json={'id': 1, 'name': 'w'},
                      status=201)
        signing_backend.create(FakeProduct, {'name': 'widget'})
        request = responses.calls[0].request

        from remote_framework.exceptions import SecurityError
        with pytest.raises(SecurityError, match='does not match'):
            verifier().verify(request.method, request.path_url,
                              request.headers, b'{"name": "something else"}')

    @responses.activate
    def test_the_same_request_cannot_be_replayed(self, signing_backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        signing_backend.list(FakeProduct)
        check = verifier()
        verify(responses.calls[0], check)

        from remote_framework.exceptions import SecurityError
        with pytest.raises(SecurityError, match='already been seen'):
            verify(responses.calls[0], check)


class TestTheMiddleware:
    """The captured request, replayed into Django as the callee sees it."""

    @staticmethod
    def middleware(get_response=None, **settings):
        settings.setdefault('REMOTE_MODEL_SIGNING_KEYS', {KEY_ID: SECRET})
        settings.setdefault('REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES',
                            ['/api/'])
        from django.http import HttpResponse
        with override_settings(**settings):
            return RemoteSignatureMiddleware(
                get_response or (lambda request: HttpResponse('ok')))

    @staticmethod
    def django_request(call):
        """The wire request, as Django would receive it."""
        request = call.request
        headers = {name: value for name, value in request.headers.items()
                   if name.startswith('X-Signature')}
        return RequestFactory().generic(
            request.method, request.path_url, data=request.body or b'',
            content_type='application/json', headers=headers)

    @responses.activate
    def test_a_signed_request_is_accepted(self, signing_backend):
        responses.add(responses.POST, LIST_URL, json={'id': 1, 'name': 'w'},
                      status=201)
        signing_backend.create(FakeProduct, {'name': 'widget'})

        response = self.middleware()(self.django_request(responses.calls[0]))

        assert response.status_code == 200

    @responses.activate
    def test_the_path_and_query_survive_the_round_trip(self, signing_backend):
        # `path_url` on the way out and `get_full_path()` on the way in have
        # to be the same string. Nothing else in either half would notice.
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        signing_backend.list(FakeProduct, filters={'category': 'tools'})

        response = self.middleware()(self.django_request(responses.calls[0]))

        assert response.status_code == 200

    @responses.activate
    def test_the_key_id_is_left_on_the_request(self, signing_backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        signing_backend.list(FakeProduct)
        seen = {}

        def view(request):
            from django.http import HttpResponse
            seen['signed_by'] = request.signed_by
            return HttpResponse('ok')

        self.middleware(view)(self.django_request(responses.calls[0]))

        assert seen['signed_by'] == KEY_ID

    @responses.activate
    def test_a_replay_is_refused(self, signing_backend):
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        signing_backend.list(FakeProduct)
        middleware = self.middleware()
        middleware(self.django_request(responses.calls[0]))

        response = middleware(self.django_request(responses.calls[0]))

        assert response.status_code == 401
        assert 'already been seen' in json.loads(response.content)['detail']

    @responses.activate
    def test_a_nonce_store_that_cannot_answer_is_a_503_not_a_pass(self, signing_backend):
        # A shared store that is down must not turn into "no replay check":
        # the request is refused, and the answer says why.
        from remote_framework.redis import SharedStoreUnavailable

        class Down:
            def add_if_new(self, nonce, ttl):
                raise SharedStoreUnavailable('Redis did not answer (ConnectionError)')
        responses.add(responses.GET, LIST_URL, json=EMPTY_PAGE)
        signing_backend.list(FakeProduct)
        reached = []
        middleware = self.middleware(lambda request: reached.append(request))
        middleware.verifier.nonce_store = Down()

        response = middleware(self.django_request(responses.calls[0]))

        assert response.status_code == 503 and not reached
        assert 'Redis' in json.loads(response.content)['detail']
        assert response['X-Remote-Dependency'] == 'failed'     # P-19

    def test_an_unsigned_request_is_refused(self):
        response = self.middleware()(
            RequestFactory().get('/api/v1/products/'))

        assert response.status_code == 401

    def test_a_path_outside_the_prefixes_is_left_alone(self):
        # Not every path on a service is service-to-service traffic. A health
        # check that a load balancer cannot sign still has to answer.
        response = self.middleware(
            REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES=['/api/internal/'],
        )(RequestFactory().get('/healthz'))

        assert response.status_code == 200

    def test_a_tampered_body_is_refused(self, signing_backend):
        signer = RequestSigner(SECRET, key_id=KEY_ID)
        headers = signer.headers_for('POST', '/api/v1/products/', b'{"a": 1}')
        request = RequestFactory().generic(
            'POST', '/api/v1/products/', data=b'{"a": 2}',
            content_type='application/json', headers=headers)

        response = self.middleware()(request)

        assert response.status_code == 401

    def test_installing_it_without_keys_is_an_error(self):
        # A security control that silently does not run is worse than one
        # nobody added.
        with pytest.raises(ConfigurationError, match='SIGNING_KEYS'):
            self.middleware(REMOTE_MODEL_SIGNING_KEYS=None)
