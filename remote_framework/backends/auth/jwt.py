from __future__ import annotations

import time
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

from .base import BaseAuth, Credential, raw_setting
from .exceptions import AuthError

if TYPE_CHECKING:
    from ...secret import SecretRef


def _require_jwt() -> ModuleType:
    """Import PyJWT on demand.

    PyJWT is an optional dependency: importing it at module level would make
    every install of the library carry it, even the ones that never touch JWT
    auth. Install it with ``pip install remote-framework[jwt]``.
    """
    try:
        import jwt
    except ImportError as e:  # pragma: no cover - depends on the environment
        raise AuthError(
            "JWT authentication requires PyJWT. "
            "Install it with: pip install remote-framework[jwt]"
        ) from e
    return jwt


class JWTAuth(BaseAuth):
    """
    Autenticación JWT (JSON Web Token)
    """

    #: Resolved on each use, so a rotated secret needs no restart. ``token``
    #: is replaced by a refresh, and holds the configured one until then.
    token = Credential()
    secret_key = Credential()
    password = Credential()

    def __init__(self, token: str | SecretRef | None = None,
                 secret_key: str | SecretRef | None = None, algorithm: str = 'HS256',
                 refresh_url: str | None = None, login_url: str | None = None,
                 username: str | None = None, password: str | SecretRef | None = None,
                 **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.token = token or self.config.get('token')
        self.secret_key = secret_key or self.config.get('secret_key')
        self.algorithm = algorithm or self.config.get('algorithm', 'HS256')
        self.refresh_url = refresh_url or self.config.get('refresh_url')
        self.login_url = login_url or self.config.get('login_url')
        self.username = username or self.config.get('username')
        self.password = password or self.config.get('password')
        self._cached_token: str | None = None

        # Configuración por defecto desde settings
        if not self.secret_key:
            self.secret_key = raw_setting(self.settings, 'REMOTE_MODEL_JWT_SECRET_KEY')
        if not self.refresh_url:
            self.refresh_url = self.settings.get_value('REMOTE_MODEL_JWT_REFRESH_URL', None)

    def get_headers(self) -> dict[str, str]:
        token = self._get_valid_token()
        if token:
            return {
                'Authorization': f'Bearer {token}'
            }
        return {}

    def authenticate_request(self, request_kwargs: dict[str, Any]) -> None:
        token = self._get_valid_token()
        if token:
            if 'headers' not in request_kwargs:
                request_kwargs['headers'] = {}
            request_kwargs['headers']['Authorization'] = f'Bearer {token}'

    def _get_valid_token(self) -> Any:
        """
        Obtener token válido (verificar expiración y refrescar si es necesario)
        """
        if self.token:
            # Verificar si el token está expirado
            if self._is_token_expired(self.token):
                if self.refresh_url:
                    self._refresh_token()
                else:
                    raise AuthError(
                        "Token JWT expirado y no hay URL de refresh configurada")

            return self.token
        return None

    def _is_token_expired(self, token: str) -> bool:
        """
        Verificar si el token JWT ha expirado
        """
        jwt = _require_jwt()
        try:
            # Decodificar sin verificar para obtener payload
            payload = jwt.decode(token, options={"verify_signature": False})
            exp = payload.get('exp')
            if exp:
                return time.time() >= exp
            return False
        except jwt.DecodeError:
            return True

    def _refresh_token(self) -> None:
        """
        Refrescar token usando el refresh URL.
        Makes a POST to refresh_url with the current token.
        """
        if not self.refresh_url:
            raise AuthError(
                "No hay URL de refresh configurada para JWT."
            )

        import requests

        try:
            response = requests.post(
                self.refresh_url,
                json={'token': self.token},
                headers={'Content-Type': 'application/json'},
                timeout=10
            )
            response.raise_for_status()
            data = response.json()

            new_token = data.get('token') or data.get('access') or data.get('access_token')
            if not new_token:
                raise AuthError(
                    "Refresh response did not contain a valid token."
                )

            self.token = new_token
            self._cached_token = new_token
        except requests.exceptions.RequestException as e:
            raise AuthError(f"Failed to refresh JWT token: {e}")

    def create_token(self, payload: dict[str, Any], expires_in: float = 3600) -> str:
        """
        Crear nuevo token JWT (útil para testing)
        """
        if not self.secret_key:
            raise AuthError("Se requiere secret_key para crear tokens JWT")

        payload = payload.copy()
        payload['exp'] = time.time() + expires_in

        return _require_jwt().encode(
            payload, self.secret_key, algorithm=self.algorithm)

    def decode_token(self, token: str) -> dict[str, Any]:
        """
        Decodificar y verificar token JWT
        """
        if not self.secret_key:
            raise AuthError(
                "Se requiere secret_key para decodificar tokens JWT")

        return _require_jwt().decode(
            token, self.secret_key, algorithms=[self.algorithm])

    def refresh_auth(self) -> bool | None:
        """
        Refrescar la autenticación.
        Si no hay token, intenta un login. Si hay, hace un refresh.
        """
        if not self.token:
            if self.login_url and self.username and self.password:
                return self._perform_login()
            raise AuthError("No hay token inicial ni credenciales para login.")

        self._refresh_token()
        return None

    def _perform_login(self) -> bool:
        """
        Realizar login inicial para obtener el primer token.
        """
        import requests
        try:
            response = requests.post(
                cast(str, self.login_url),  # only called when there is one
                json={'username': self.username, 'password': self.password},
                timeout=10
            )
            response.raise_for_status()
            data = response.json()

            # Buscar el token en los campos comunes
            new_token = data.get('access') or data.get('token') or data.get('access_token')
            if not new_token:
                raise AuthError(f"Login exitoso pero no se encontró el token en la respuesta: {data}")

            self.token = new_token
            self._cached_token = new_token
            return True
        except requests.exceptions.RequestException as e:
            raise AuthError(f"Error en login automático JWT: {e}")

    def is_expired(self) -> bool:
        if self.token:
            return self._is_token_expired(self.token)
        return True
