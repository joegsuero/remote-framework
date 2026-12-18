"""``remote_framework.fastapi.bearer``: a user's token on a FastAPI route (ADR-051)."""
import pytest

from tests.bearer_keys import AUDIENCE, ISSUER, RSA_KEY, URL, Provider, jwk, token

pytest.importorskip('fastapi')

# Run by the FastAPI job of CI (ADR-035).
pytestmark = pytest.mark.fastapi


class TestInFastAPI:
    @pytest.fixture
    def client(self):
        from fastapi import Depends, FastAPI, Request
        from fastapi.testclient import TestClient

        from remote_framework.fastapi import bearer as fastapi_bearer
        app = FastAPI()
        verify = fastapi_bearer(issuer=ISSUER, audience=AUDIENCE, jwks_url=URL,
                                fetch=Provider(jwk(RSA_KEY, 'k1')))

        @app.get('/yo', dependencies=[Depends(verify)])
        def yo(request: Request):
            caller = request.state.remote_caller
            return {'sub': str(caller), 'roles': caller.claims.get('roles')}
        return TestClient(app)

    def test_lets_a_good_token_through(self, client):
        answer = client.get('/yo', headers={'Authorization': f'Bearer {token(roles=["a"])}'})
        assert answer.status_code == 200 and answer.json() == {'sub': 'ana', 'roles': ['a']}

    def test_refuses_without_a_token(self, client):
        answer = client.get('/yo')
        assert answer.status_code == 401
        assert answer.headers['www-authenticate'] == 'Bearer error="invalid_request"'
