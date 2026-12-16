from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, cast

from .base import BaseAuth, Credential, raw_setting
from .exceptions import AuthError

if TYPE_CHECKING:
    from ...secret import SecretRef


class OAuth2Auth(BaseAuth):
    """
    Autenticación OAuth2 con soporte para diferentes flujos
    """

    #: Resolved on each use, so a rotated client secret needs no restart. The
    #: tokens are replaced by each grant, and hold the configured ones until.
    client_secret = Credential()
    access_token = Credential()
    refresh_token = Credential()

    def __init__(self, client_id: str | None = None,
                 client_secret: str | SecretRef | None = None, token_url: str | None = None,
                 access_token: str | SecretRef | None = None,
                 refresh_token: str | SecretRef | None = None, token_type: str = 'Bearer',
                 **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.client_id = client_id or self.config.get('client_id')
        self.client_secret = client_secret or self.config.get('client_secret')
        self.token_url = token_url or self.config.get('token_url')
        self.access_token = access_token or self.config.get('access_token')
        self.refresh_token = refresh_token or self.config.get('refresh_token')
        self.token_type = token_type or self.config.get('token_type', 'Bearer')
        self.token_expires_at: float | None = self.config.get('token_expires_at')

        # Configuración desde settings
        if not self.client_id:
            self.client_id = self.settings.get_value('REMOTE_MODEL_OAUTH_CLIENT_ID', None)
        if not self.client_secret:
            self.client_secret = raw_setting(self.settings, 'REMOTE_MODEL_OAUTH_CLIENT_SECRET')
        if not self.token_url:
            self.token_url = self.settings.get_value('REMOTE_MODEL_OAUTH_TOKEN_URL', None)

    def get_headers(self) -> dict[str, str]:
        token = self._get_valid_access_token()
        if token:
            return {
                'Authorization': f'{self.token_type} {token}'
            }
        return {}

    def authenticate_request(self, request_kwargs: dict[str, Any]) -> None:
        token = self._get_valid_access_token()
        if token:
            if 'headers' not in request_kwargs:
                request_kwargs['headers'] = {}
            request_kwargs['headers']['Authorization'] = f'{self.token_type} {token}'

    def _get_valid_access_token(self) -> Any:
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

    def _is_access_token_expired(self) -> bool:
        """
        Verificar si el access token ha expirado
        """
        if not self.token_expires_at:
            return False
        return time.time() >= self.token_expires_at

    def _refresh_access_token(self) -> None:
        """
        Refrescar access token usando refresh token (refresh_token grant).
        """
        if not self.refresh_token:
            raise AuthError("No hay refresh token disponible")
        if not self.token_url:
            raise AuthError(
                "No hay token_url configurada para refresh OAuth2."
            )

        import requests

        try:
            response = requests.post(
                self.token_url,
                data={
                    'grant_type': 'refresh_token',
                    'refresh_token': self.refresh_token,
                    'client_id': self.client_id,
                    'client_secret': self.client_secret,
                },
                timeout=10
            )
            response.raise_for_status()
            data = response.json()

            self.access_token = data.get('access_token')
            if not self.access_token:
                raise AuthError(
                    "OAuth2 refresh response did not contain access_token."
                )

            # Update refresh token if rotated
            if 'refresh_token' in data:
                self.refresh_token = data['refresh_token']

            # Update expiry
            expires_in = data.get('expires_in')
            if expires_in:
                self.token_expires_at = time.time() + int(expires_in)

        except requests.exceptions.RequestException as e:
            raise AuthError(f"Failed to refresh OAuth2 token: {e}")

    def _request_new_token(self) -> None:
        """
        Solicitar nuevo token (client_credentials flow).
        """
        if not all([self.client_id, self.client_secret, self.token_url]):
            raise AuthError(
                "Faltan credenciales OAuth2 para solicitar token "
                "(client_id, client_secret, token_url requeridos)."
            )

        import requests

        try:
            response = requests.post(
                cast(str, self.token_url),  # checked just above
                data={
                    'grant_type': 'client_credentials',
                    'client_id': self.client_id,
                    'client_secret': self.client_secret,
                },
                timeout=10
            )
            response.raise_for_status()
            data = response.json()

            self.access_token = data.get('access_token')
            if not self.access_token:
                raise AuthError(
                    "OAuth2 token response did not contain access_token."
                )

            # Store expiry
            expires_in = data.get('expires_in')
            if expires_in:
                self.token_expires_at = time.time() + int(expires_in)

        except requests.exceptions.RequestException as e:
            raise AuthError(
                f"Failed to request new OAuth2 token: {e}"
            )

    def is_expired(self) -> bool:
        return self._is_access_token_expired()
