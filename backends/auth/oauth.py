import time
from django.conf import settings

from backends.auth.exceptions import AuthError
from .base import BaseAuth


class OAuth2Auth(BaseAuth):
    """
    Autenticación OAuth2 con soporte para diferentes flujos
    """

    def __init__(self, client_id=None, client_secret=None, token_url=None,
                 access_token=None, refresh_token=None, token_type='Bearer', **kwargs):
        super().__init__(**kwargs)
        self.client_id = client_id or self.config.get('client_id')
        self.client_secret = client_secret or self.config.get('client_secret')
        self.token_url = token_url or self.config.get('token_url')
        self.access_token = access_token or self.config.get('access_token')
        self.refresh_token = refresh_token or self.config.get('refresh_token')
        self.token_type = token_type or self.config.get('token_type', 'Bearer')
        self.token_expires_at = self.config.get('token_expires_at')

        # Configuración desde settings
        if not self.client_id:
            self.client_id = getattr(
                settings, 'REMOTE_MODEL_OAUTH_CLIENT_ID', None)
        if not self.client_secret:
            self.client_secret = getattr(
                settings, 'REMOTE_MODEL_OAUTH_CLIENT_SECRET', None)
        if not self.token_url:
            self.token_url = getattr(
                settings, 'REMOTE_MODEL_OAUTH_TOKEN_URL', None)

    def get_headers(self):
        token = self._get_valid_access_token()
        if token:
            return {
                'Authorization': f'{self.token_type} {token}'
            }
        return {}

    def authenticate_request(self, request_kwargs):
        token = self._get_valid_access_token()
        if token:
            if 'headers' not in request_kwargs:
                request_kwargs['headers'] = {}
            request_kwargs['headers']['Authorization'] = f'{self.token_type} {token}'

    def _get_valid_access_token(self):
        """
        Obtener access token válido (refrescar si es necesario)
        """
        if self.access_token:
            if self._is_access_token_expired():
                self._refresh_access_token()
            return self.access_token
        elif self.client_id and self.client_secret:
            self._request_new_token()
            return self.access_token
        return None

    def _is_access_token_expired(self):
        """
        Verificar si el access token ha expirado
        """
        if not self.token_expires_at:
            return False
        return time.time() >= self.token_expires_at

    def _refresh_access_token(self):
        """
        Refrescar access token usando refresh token
        """
        if not self.refresh_token:
            raise AuthError("No hay refresh token disponible")

        # Implementar lógica de refresh OAuth2
        # Esto depende de la implementación específica de tu API
        pass

    def _request_new_token(self):
        """
        Solicitar nuevo token (client credentials flow)
        """
        if not all([self.client_id, self.client_secret, self.token_url]):
            raise AuthError("Faltan credenciales OAuth2 para solicitar token")

        # Implementar client credentials flow
        # Esto depende de la implementación específica de tu API
        pass

    def is_expired(self):
        return self._is_access_token_expired()
