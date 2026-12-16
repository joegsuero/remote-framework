from .base import BaseAuth, Credential, raw_setting


class TokenAuth(BaseAuth):
    """
    Autenticación por token simple (Header: Authorization: Token <token>)
    """

    #: Resolved on each request, so a rotated token needs no restart.
    token = Credential()

    def __init__(self, token=None, token_name='Token', **kwargs):
        super().__init__(**kwargs)
        self.token = (token or self.config.get('token')
                      or raw_setting(self.settings, 'REMOTE_MODEL_API_TOKEN'))
        self.token_name = token_name or self.config.get('token_name', 'Token')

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
