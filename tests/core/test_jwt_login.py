import pytest
import responses
from remote_framework.backends.auth.jwt import JWTAuth
from remote_framework.backends.auth.exceptions import AuthError

@responses.activate
def test_jwt_automatic_login_success():
    """Verify that JWTAuth can fetch an initial token if provided credentials."""
    login_url = "https://api.example.com/login/"
    auth = JWTAuth(
        login_url=login_url,
        username="testuser",
        password="testpassword",
        refresh_url="https://api.example.com/refresh/"
    )
    
    # Mock the login response
    responses.add(
        responses.POST,
        login_url,
        json={'access_token': 'newly-fetched-token'},
        status=200
    )
    
    # Trigger login (since token is None)
    assert auth.token is None
    auth.refresh_auth()
    
    assert auth.token == 'newly-fetched-token'
    assert len(responses.calls) == 1
    assert responses.calls[0].request.url == login_url

@responses.activate
def test_jwt_login_failure():
    """Verify that JWTAuth handles login failures correctly."""
    login_url = "https://api.example.com/login/"
    auth = JWTAuth(
        login_url=login_url,
        username="baduser",
        password="badpassword"
    )
    
    responses.add(
        responses.POST,
        login_url,
        status=401
    )
    
    with pytest.raises(AuthError, match="Error en login automático JWT"):
        auth.refresh_auth()
