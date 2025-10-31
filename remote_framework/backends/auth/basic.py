import base64
from django.conf import settings
from .base import BaseAuth


class BasicAuth(BaseAuth):
    """
    Autenticación HTTP Basic Auth
    """

    def __init__(self, username=None, password=None, **kwargs):
        super().__init__(**kwargs)
        self.username = username or self.config.get('username')
        self.password = password or self.config.get('password')

        if not self.username:
            self.username = getattr(
                settings, 'REMOTE_MODEL_BASIC_USERNAME', '')
        if not self.password:
            self.password = getattr(
                settings, 'REMOTE_MODEL_BASIC_PASSWORD', '')

    def get_headers(self):
        if self.username and self.password:
            credentials = f"{self.username}:{self.password}"
            encoded_credentials = base64.b64encode(
                credentials.encode()).decode()
            return {
                'Authorization': f'Basic {encoded_credentials}'
            }
        return {}

    def authenticate_request(self, request_kwargs):
        if self.username and self.password:
            if 'headers' not in request_kwargs:
                request_kwargs['headers'] = {}
            request_kwargs['headers']['Authorization'] = f'Basic {self._encode_credentials()}'

    def _encode_credentials(self):
        credentials = f"{self.username}:{self.password}"
        return base64.b64encode(credentials.encode()).decode()
