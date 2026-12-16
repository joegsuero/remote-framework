from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .base import BaseAuth, Credential, raw_setting

if TYPE_CHECKING:
    from ...secret import SecretRef


class TokenAuth(BaseAuth):
    """
    Autenticación por token simple (Header: Authorization: Token <token>)
    """

    #: Resolved on each request, so a rotated token needs no restart.
    token = Credential()

    def __init__(self, token: str | SecretRef | None = None, token_name: str = 'Token',
                 **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.token = (token or self.config.get('token')
                      or raw_setting(self.settings, 'REMOTE_MODEL_API_TOKEN'))
        self.token_name = token_name or self.config.get('token_name', 'Token')

    def get_headers(self) -> dict[str, str]:
        if self.token:
            return {
                'Authorization': f'{self.token_name} {self.token}'
            }
        return {}

    def authenticate_request(self, request_kwargs: dict[str, Any]) -> None:
        if self.token:
            if 'headers' not in request_kwargs:
                request_kwargs['headers'] = {}
            request_kwargs['headers']['Authorization'] = f'{self.token_name} {self.token}'
