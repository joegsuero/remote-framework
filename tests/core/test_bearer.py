"""Bearer tokens from an identity provider, verified at the edge (ADR-051).

Real keys and real tokens (``tests/bearer_keys.py``): an RSA and an EC key
pair made per run, published as a JWKS through a fake fetch that counts how
often it is asked. FastAPI and Flask are in ``tests/integration``.
"""
import io
import json
import time
from decimal import Decimal

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from jwt.algorithms import ECAlgorithm

from remote_framework import Field, Resource, contract_of, service
from remote_framework.bearer import (
    BearerRefused,
    BearerVerifier,
    KeySet,
    KeysUnavailable,
    Principal,
    bearer,
)
from remote_framework.context import current_caller
from remote_framework.exceptions import ConfigurationError
from remote_framework.handler import MemoryStore
from remote_framework.wsgi import wsgi_app
from tests.bearer_keys import (
    AUDIENCE,
    EC_KEY,
    ISSUER,
    NEW_RSA_KEY,
    RSA_KEY,
    SECRET,
    URL,
    Clock,
    Provider,
    jwk,
    token,
)


def verifier(provider, clock=None, **options):
    return BearerVerifier(issuer=ISSUER, audience=AUDIENCE, jwks_url=URL, fetch=provider,
                          clock=clock or Clock(), **options)


class TestAGoodToken:
    def test_names_its_subject_and_carries_its_claims(self):
        caller = verifier(Provider(jwk(RSA_KEY, 'k1'))).verify(
            f'Bearer {token(roles=["admin"])}')

        assert caller == 'ana' and isinstance(caller, Principal)
        assert caller.claims['roles'] == ['admin']

    def test_an_ec_key_verifies_es256(self):
        provider = Provider(jwk(EC_KEY, 'e1', ECAlgorithm))
        assert verifier(provider).verify(
            f'Bearer {token(EC_KEY, "e1", "ES256")}') == 'ana'

    def test_a_single_key_without_a_kid_is_the_key(self):
        entry = jwk(RSA_KEY, 'k1')
        del entry['kid']
        assert verifier(Provider(entry)).verify(f'Bearer {token(kid=None)}') == 'ana'

    def test_the_subject_can_be_another_claim(self):
        caller = verifier(Provider(jwk(RSA_KEY, 'k1')), subject='email').verify(
            f'Bearer {token(email="ana@example.org")}')
        assert caller == 'ana@example.org'

    def test_the_scheme_is_not_case_sensitive(self):
        assert verifier(Provider(jwk(RSA_KEY, 'k1'))).verify(f'bearer {token()}') == 'ana'


class TestARefusedToken:
    @pytest.fixture
    def check(self):
        return verifier(Provider(jwk(RSA_KEY, 'k1'))).verify

    @pytest.mark.parametrize('header', [None, '', 'Basic YW5hOng=', 'Bearer ', 'Bearer'])
    def test_without_a_bearer_token(self, check, header):
        with pytest.raises(BearerRefused) as refused:
            check(header)
        assert refused.value.challenge == 'Bearer error="invalid_request"'

    def test_not_a_jwt(self, check):
        with pytest.raises(BearerRefused) as refused:
            check('Bearer not.a.token')
        assert refused.value.challenge == 'Bearer error="invalid_token"'

    def test_expired(self, check):
        with pytest.raises(BearerRefused, match='expired'):
            check(f'Bearer {token(exp=int(time.time()) - 120)}')

    def test_within_the_leeway_is_still_good(self, check):
        assert check(f'Bearer {token(exp=int(time.time()) - 5)}') == 'ana'

    def test_for_another_audience(self, check):
        with pytest.raises(BearerRefused, match='(?i)audience'):
            check(f'Bearer {token(aud="facturacion")}')

    def test_from_another_issuer(self, check):
        with pytest.raises(BearerRefused, match='(?i)issuer'):
            check(f'Bearer {token(iss="https://evil.example")}')

    @pytest.mark.parametrize('claim', ['aud', 'iss', 'exp', 'sub'])
    def test_missing_a_required_claim(self, check, claim):
        # A token without an audience is good for every service that trusts
        # the provider: absent is refused, not "nothing to check".
        with pytest.raises(BearerRefused):
            check(f'Bearer {token(**{claim: None})}')

    def test_signed_by_another_key_under_a_known_kid(self, check):
        with pytest.raises(BearerRefused, match='Signature'):
            check(f'Bearer {token(NEW_RSA_KEY, "k1")}')

    def test_alg_none(self, check):
        unsigned = jwt.encode({'iss': ISSUER, 'aud': AUDIENCE, 'sub': 'ana',
                               'exp': int(time.time()) + 60}, None, algorithm='none',
                              headers={'kid': 'k1'})
        with pytest.raises(BearerRefused, match="'none'"):
            check(f'Bearer {unsigned}')

    def test_hmac_made_with_the_public_key(self, check):
        # The classic confusion: the provider's public key is public, so a
        # verifier that lets the token pick HS256 accepts anyone's token.
        public = RSA_KEY.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        forged = _hs256_with(public)
        with pytest.raises(BearerRefused, match='HS256'):
            check(f'Bearer {forged}')

    def test_a_subject_that_is_not_a_name(self, check):
        with pytest.raises(BearerRefused):
            check(f'Bearer {token(sub="")}')


def _hs256_with(secret: bytes) -> str:
    """An HS256 token keyed with ``secret``, made by hand: PyJWT refuses to use a
    PEM key as an HMAC secret, which is the point, but an attacker is not PyJWT."""
    import base64
    import hashlib
    import hmac

    def segment(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b'=')
    signing_input = segment({'alg': 'HS256', 'typ': 'JWT', 'kid': 'k1'}) + b'.' + segment(
        {'iss': ISSUER, 'aud': AUDIENCE, 'sub': 'mallory', 'exp': int(time.time()) + 60})
    signature = base64.urlsafe_b64encode(
        hmac.new(secret, signing_input, hashlib.sha256).digest()).rstrip(b'=')
    return (signing_input + b'.' + signature).decode()


class TestTheKeySet:
    def test_is_fetched_once_while_fresh(self):
        provider = Provider(jwk(RSA_KEY, 'k1'))
        check = verifier(provider).verify
        for _ in range(5):
            check(f'Bearer {token()}')
        assert provider.fetches == 1

    def test_is_fetched_again_once_stale(self):
        provider, clock = Provider(jwk(RSA_KEY, 'k1')), Clock()
        check = verifier(provider, clock, cache_ttl=300).verify
        check(f'Bearer {token()}')
        clock.now += 301
        check(f'Bearer {token()}')
        assert provider.fetches == 2

    def test_a_rotated_key_is_picked_up_without_a_restart(self):
        provider, clock = Provider(jwk(RSA_KEY, 'k1')), Clock()
        check = verifier(provider, clock).verify
        check(f'Bearer {token()}')
        provider.entries.append(jwk(NEW_RSA_KEY, 'k2'))
        clock.now += 31

        assert check(f'Bearer {token(NEW_RSA_KEY, "k2")}') == 'ana'
        assert provider.fetches == 2

    def test_made_up_key_ids_do_not_make_it_fetch_more_than_once_per_min_refresh(self):
        provider, clock = Provider(jwk(RSA_KEY, 'k1')), Clock()
        check = verifier(provider, clock, min_refresh=30).verify
        check(f'Bearer {token()}')
        clock.now += 31
        for kid in ('x1', 'x2', 'x3'):
            with pytest.raises(BearerRefused, match='does not know'):
                check(f'Bearer {token(kid=kid)}')
        # The first unknown kid was a reason to look again; the rest were not.
        assert provider.fetches == 2
        clock.now += 31
        with pytest.raises(BearerRefused):
            check(f'Bearer {token(kid="x4")}')
        assert provider.fetches == 3

    def test_a_provider_that_is_down_is_a_503_not_a_401(self):
        provider = Provider(jwk(RSA_KEY, 'k1'))
        provider.down = True
        with pytest.raises(KeysUnavailable) as unavailable:
            verifier(provider).verify(f'Bearer {token()}')
        assert unavailable.value.status == 503 and unavailable.value.dependency

    def test_while_it_is_down_it_is_not_asked_on_every_request(self):
        provider, clock = Provider(jwk(RSA_KEY, 'k1')), Clock()
        provider.down = True
        check = verifier(provider, clock).verify
        for _ in range(3):
            with pytest.raises(KeysUnavailable):
                check(f'Bearer {token()}')
        assert provider.fetches == 1

    def test_the_keys_in_hand_outlive_a_provider_that_goes_down(self):
        provider, clock = Provider(jwk(RSA_KEY, 'k1')), Clock()
        check = verifier(provider, clock).verify
        check(f'Bearer {token()}')
        provider.down = True
        clock.now += 301

        assert check(f'Bearer {token()}') == 'ana'

    def test_keys_for_encryption_are_not_signing_keys(self):
        entry = jwk(RSA_KEY, 'k1')
        entry['use'] = 'enc'
        with pytest.raises(KeysUnavailable):
            verifier(Provider(entry)).verify(f'Bearer {token()}')

    def test_must_be_fetched_over_https(self):
        with pytest.raises(ConfigurationError, match='HTTPS'):
            KeySet('http://idp.example/jwks.json')


class TestASharedSecret:
    def test_verifies_hs256(self):
        check = BearerVerifier(issuer=ISSUER, audience=AUDIENCE, secret=SECRET).verify
        assert check(f'Bearer {token(SECRET, alg="HS256")}') == 'ana'

    def test_refuses_another_secret(self):
        check = BearerVerifier(issuer=ISSUER, audience=AUDIENCE, secret=SECRET).verify
        with pytest.raises(BearerRefused):
            check(f'Bearer {token("otro-secreto-de-treinta-y-dos-bytes!", alg="HS256")}')


class TestTheConfiguration:
    @pytest.mark.parametrize('options', [
        {},
        {'jwks_url': URL, 'secret': 's3cret'},
    ])
    def test_takes_exactly_one_source_of_keys(self, options):
        with pytest.raises(ConfigurationError, match='exactly one'):
            BearerVerifier(issuer=ISSUER, audience=AUDIENCE, **options)

    def test_an_hmac_algorithm_cannot_sit_beside_a_key_set(self):
        with pytest.raises(ConfigurationError, match='secret='):
            BearerVerifier(issuer=ISSUER, audience=AUDIENCE, jwks_url=URL,
                           algorithms=['RS256', 'HS256'])

    def test_a_secret_verifies_hmac_only(self):
        with pytest.raises(ConfigurationError, match='HMAC'):
            BearerVerifier(issuer=ISSUER, audience=AUDIENCE, secret='s', algorithms=['RS256'])

    @pytest.mark.parametrize('missing', ['issuer', 'audience'])
    def test_issuer_and_audience_are_required(self, missing):
        options = {'issuer': ISSUER, 'audience': AUDIENCE, missing: ''}
        with pytest.raises(ConfigurationError):
            BearerVerifier(jwks_url=URL, **options)

    def test_an_empty_secret_stops_the_service(self):
        with pytest.raises(ConfigurationError, match='empty'):
            BearerVerifier(issuer=ISSUER, audience=AUDIENCE, secret='')


# --- IN A DOOR --------------------------------------------------------------------

@service(name='perfil', version='v1')
class Perfil:
    class Cuenta(Resource, operations=['list']):
        id: int = Field(pk=True)
        saldo: Decimal = Field()


def call(application, headers=()):
    environ = {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/v1/cuentas/', 'SCRIPT_NAME': '',
               'QUERY_STRING': '', 'SERVER_NAME': 'testserver', 'SERVER_PORT': '80',
               'wsgi.url_scheme': 'http', 'wsgi.input': io.BytesIO()}
    for name, value in headers:
        environ['HTTP_' + name.upper().replace('-', '_')] = value
    answer = {}

    def start_response(status, response_headers, exc_info=None):
        answer['status'], answer['headers'] = status, dict(response_headers)

    body = b''.join(application(environ, start_response))
    return int(answer['status'].split()[0]), answer['headers'], body


class Seen(MemoryStore):
    caller = None

    def list(self, *args, **kwargs):
        Seen.caller = current_caller()
        return super().list(*args, **kwargs)


class TestInADoor:
    @pytest.fixture
    def app(self):
        store = Seen(contract_of(Perfil).resource('Cuenta'), [{'id': 1, 'saldo': Decimal('3')}])
        authenticate = bearer(issuer=ISSUER, audience=AUDIENCE, jwks_url=URL,
                              fetch=Provider(jwk(RSA_KEY, 'k1')))
        return wsgi_app(Perfil, {'Cuenta': store}, authenticate=authenticate)

    def test_the_tokens_subject_is_the_caller(self, app):
        status, _, _ = call(app, [('Authorization', f'Bearer {token(roles=["cliente"])}')])

        assert status == 200
        assert Seen.caller == 'ana' and Seen.caller.claims['roles'] == ['cliente']

    def test_a_refused_token_is_a_401_that_says_why(self, app):
        status, headers, body = call(app, [('Authorization', 'Bearer x')])

        assert status == 401
        assert headers['WWW-Authenticate'] == 'Bearer error="invalid_token"'
        assert 'not a JWT' in json.loads(body)['detail']

    def test_a_provider_that_is_down_is_a_503_from_a_dependency(self):
        provider = Provider()
        provider.down = True
        store = Seen(contract_of(Perfil).resource('Cuenta'), [])
        app = wsgi_app(Perfil, {'Cuenta': store}, authenticate=bearer(
            issuer=ISSUER, audience=AUDIENCE, jwks_url=URL, fetch=provider))

        status, headers, _ = call(app, [('Authorization', f'Bearer {token()}')])

        assert status == 503 and headers['X-Remote-Dependency'] == 'failed'
