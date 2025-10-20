import time
import jwt
from django.conf import settings

from backends.auth.exceptions import AuthError
from .base import BaseAuth


class JWTAuth(BaseAuth):
    """
    Autenticación JWT (JSON Web Token)
    """

    def __init__(self, token=None, secret_key=None, algorithm='HS256',
                 refresh_url=None, **kwargs):
        super().__init__(**kwargs)
        self.token = token or self.config.get('token')
        self.secret_key = secret_key or self.config.get('secret_key')
        self.algorithm = algorithm or self.config.get('algorithm', 'HS256')
        self.refresh_url = refresh_url or self.config.get('refresh_url')
        self._cached_token = None

        # Configuración por defecto desde settings
        if not self.secret_key:
            self.secret_key = getattr(
                settings, 'REMOTE_MODEL_JWT_SECRET_KEY', None)
        if not self.refresh_url:
            self.refresh_url = getattr(
                settings, 'REMOTE_MODEL_JWT_REFRESH_URL', None)

    def get_headers(self):
        token = self._get_valid_token()
        if token:
            return {
                'Authorization': f'Bearer {token}'
            }
        return {}

    def authenticate_request(self, request_kwargs):
        token = self._get_valid_token()
        if token:
            if 'headers' not in request_kwargs:
                request_kwargs['headers'] = {}
            request_kwargs['headers']['Authorization'] = f'Bearer {token}'

    def _get_valid_token(self):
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

    def _is_token_expired(self, token):
        """
        Verificar si el token JWT ha expirado
        """
        try:
            # Decodificar sin verificar para obtener payload
            payload = jwt.decode(token, options={"verify_signature": False})
            exp = payload.get('exp')
            if exp:
                return time.time() >= exp
            return False
        except jwt.DecodeError:
            return True

    def _refresh_token(self):
        """
        Refrescar token usando el refresh URL
        """
        # Implementar lógica de refresh según tu API
        # Esto depende de la implementación específica de tu backend
        pass

    def create_token(self, payload, expires_in=3600):
        """
        Crear nuevo token JWT (útil para testing)
        """
        if not self.secret_key:
            raise AuthError("Se requiere secret_key para crear tokens JWT")

        payload = payload.copy()
        payload['exp'] = time.time() + expires_in

        return jwt.encode(payload, self.secret_key, algorithm=self.algorithm)

    def decode_token(self, token):
        """
        Decodificar y verificar token JWT
        """
        if not self.secret_key:
            raise AuthError(
                "Se requiere secret_key para decodificar tokens JWT")

        return jwt.decode(token, self.secret_key, algorithms=[self.algorithm])

    def is_expired(self):
        if self.token:
            return self._is_token_expired(self.token)
        return True
