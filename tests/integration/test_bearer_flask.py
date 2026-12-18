"""``remote_framework.flask.bearer``: a user's token on a Flask view (ADR-051)."""
import time

import pytest

from tests.bearer_keys import AUDIENCE, ISSUER, RSA_KEY, URL, Provider, jwk, token

pytest.importorskip('flask')

# Run by the Flask job of CI (ADR-035).
pytestmark = pytest.mark.flask


class TestInFlask:
    @pytest.fixture
    def client(self):
        from flask import Flask, g

        from remote_framework.flask import bearer as flask_bearer
        app = Flask(__name__)
        app.before_request(flask_bearer(issuer=ISSUER, audience=AUDIENCE, jwks_url=URL,
                                        fetch=Provider(jwk(RSA_KEY, 'k1'))))

        @app.get('/yo')
        def yo():
            return {'sub': str(g.remote_caller)}
        return app.test_client()

    def test_lets_a_good_token_through(self, client):
        answer = client.get('/yo', headers={'Authorization': f'Bearer {token()}'})
        assert answer.status_code == 200 and answer.json == {'sub': 'ana'}

    def test_refuses_an_expired_token(self, client):
        expired = token(exp=int(time.time()) - 600)
        answer = client.get('/yo', headers={'Authorization': f'Bearer {expired}'})
        assert answer.status_code == 401
        assert answer.headers['WWW-Authenticate'] == 'Bearer error="invalid_token"'
