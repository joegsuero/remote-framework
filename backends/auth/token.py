from .base import BaseAuth
from django.conf import settings


class TokenAuth(BaseAuth):
    """
    Autenticación por token simple (Header: Authorization: Token <token>)
    """

    def __init__(self, token=None, token_name='Token', **kwargs):
        super().__init__(**kwargs)
        self.token = token or self.config.get('token')
        self.token_name = token_name or self.config.get('token_name', 'Token')

        if not self.token:
            # Intentar obtener de settings
            self.token = getattr(settings, 'REMOTE_MODEL_API_TOKEN', None)

    def get_headers(self):
        if self.token:
            return {
                'Authorization': f'{self.token_name} {self.token}'
            }
        return {}

    def authenticate_request(self, request_kwargs):
        if self.token:
            if 'headers' not in request_kwargs:
                request_kwargs['headers'] = {}
            request_kwargs['headers']['Authorization'] = f'{self.token_name} {self.token}'
