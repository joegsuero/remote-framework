"""Two services, one process: each request carries its own service's secrets.

The property that justifies per-service configuration. With one global
signing key, whoever compromised one destination could sign requests to every
other; with one global token, each service receives a credential it can
replay against the rest. Here two models of two services are queried through
the ORM, and what reached the wire is checked against each service's keys.
"""
import pytest
import responses
from django.test import override_settings

from remote_framework.exceptions import SecurityError
from remote_framework.signing import SignatureVerifier
from tests.models import CatalogItem, FakeProduct, Invoice

CATALOGO = 'https://catalogo.test/api'
FACTURACION = 'https://facturacion.test/api'
EMPTY = {'count': 0, 'results': []}

SERVICES = {
    'catalogo': {'url': CATALOGO, 'signing_key': 'catalogo-secret',
                 'signing_key_id': 'orders', 'auth_method': 'token',
                 'api_token': 'catalogo-token', 'max_retries': 0},
    'facturacion': {'url': FACTURACION, 'signing_key': 'facturacion-secret',
                    'signing_key_id': 'orders', 'auth_method': 'token',
                    'api_token': 'facturacion-token', 'max_retries': 0},
}


@pytest.fixture(autouse=True)
def wire():
    # A fixture rather than @responses.activate, which does not apply to a
    # test class's methods.
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


@pytest.fixture(autouse=True)
def fresh_backends():
    # Backends are cached per model; the settings change from test to test.
    for model in (CatalogItem, Invoice, FakeProduct):
        model.objects.reset_backend()
    yield
    for model in (CatalogItem, Invoice, FakeProduct):
        model.objects.reset_backend()


@pytest.fixture
def two_services(wire, resolves_publicly):
    with override_settings(REMOTE_SERVICES=SERVICES,
                           REMOTE_MODEL_BASE_URL='https://global.test/api',
                           REMOTE_MODEL_API_TOKEN='global-token',
                           REMOTE_MODEL_SIGNING_KEY='global-secret'):
        wire.add(responses.GET, f'{CATALOGO}/items/', json=EMPTY)
        wire.add(responses.GET, f'{FACTURACION}/invoices/', json=EMPTY)
        list(CatalogItem.objects.all())
        list(Invoice.objects.all())
        yield {call.request.url.split('/api')[0]: call.request
               for call in wire.calls}


@pytest.fixture
def resolves_publicly(monkeypatch):
    import ipaddress
    monkeypatch.setattr(
        'remote_framework.security.resolve_hostname',
        lambda hostname, use_cache=True: [ipaddress.ip_address('93.184.216.34')])


def verifies(request, secret):
    try:
        SignatureVerifier(keys={'orders': secret}).verify(
            request.method, request.path_url, request.headers, request.body)
    except SecurityError:
        return False
    return True


class TestEachServiceGetsItsOwn:
    def test_each_request_goes_to_its_service(self, two_services):
        assert set(two_services) == {'https://catalogo.test',
                                     'https://facturacion.test'}

    def test_each_request_is_signed_with_its_service_key(self, two_services):
        assert verifies(two_services['https://catalogo.test'], 'catalogo-secret')
        assert verifies(two_services['https://facturacion.test'], 'facturacion-secret')

    def test_no_request_verifies_under_another_service_key(self, two_services):
        # The guarantee itself: catalogo cannot replay what it received as a
        # request to facturacion, nor the global key sign for either.
        catalogo = two_services['https://catalogo.test']
        facturacion = two_services['https://facturacion.test']

        assert not verifies(catalogo, 'facturacion-secret')
        assert not verifies(facturacion, 'catalogo-secret')
        assert not verifies(catalogo, 'global-secret')

    def test_each_request_carries_its_service_token(self, two_services):
        # The auth method reads its token from the service's settings, not
        # from the global REMOTE_MODEL_API_TOKEN.
        assert two_services['https://catalogo.test'].headers['Authorization'] \
            == 'Token catalogo-token'
        assert two_services['https://facturacion.test'].headers['Authorization'] \
            == 'Token facturacion-token'


class TestInheritanceAndRefusals:
    def test_what_a_section_omits_comes_from_the_globals(self, wire, resolves_publicly):
        services = {'catalogo': {'url': CATALOGO, 'max_retries': 0}}
        wire.add(responses.GET, f'{CATALOGO}/items/', json=EMPTY)

        with override_settings(REMOTE_SERVICES=services,
                               REMOTE_MODEL_AUTH_METHOD='token',
                               REMOTE_MODEL_API_TOKEN='global-token'):
            list(CatalogItem.objects.all())

        assert wire.calls[0].request.headers['Authorization'] == 'Token global-token'

    def test_a_model_without_a_service_still_uses_the_globals(self, wire, resolves_publicly):
        wire.add(responses.GET, 'https://global.test/api/products/', json=EMPTY)

        with override_settings(REMOTE_SERVICES=SERVICES,
                               REMOTE_MODEL_BASE_URL='https://global.test/api',
                               REMOTE_MODEL_MAX_RETRIES=0):
            list(FakeProduct.objects.all())

        assert wire.calls[0].request.url.startswith('https://global.test/')

    def test_a_service_with_no_section_refuses_instead_of_using_the_global_url(self, wire):
        with override_settings(REMOTE_SERVICES={'facturacion': SERVICES['facturacion']},
                               REMOTE_MODEL_BASE_URL='https://global.test/api'):
            with pytest.raises(Exception) as excinfo:
                list(CatalogItem.objects.all())

        assert "No REMOTE_SERVICES entry for service 'catalogo'" in str(excinfo.value)
        assert len(wire.calls) == 0

    def test_a_misspelt_key_refuses_to_build(self, wire):
        services = {'catalogo': {'url': CATALOGO, 'signing_kye': 'x'}}

        with override_settings(REMOTE_SERVICES=services):
            with pytest.raises(Exception) as excinfo:
                list(CatalogItem.objects.all())

        assert "unknown key 'signing_kye'" in str(excinfo.value)
        assert len(wire.calls) == 0
