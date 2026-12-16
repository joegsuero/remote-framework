from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any

from .base import BaseAuth, Credential, raw_setting

if TYPE_CHECKING:
    from ...secret import SecretRef


class BasicAuth(BaseAuth):
    """
    Autenticación HTTP Basic Auth
    """

    #: Resolved on each request, so a rotated password needs no restart.
    username = Credential()
    password = Credential()

    def __init__(self, username: str | SecretRef | None = None,
                 password: str | SecretRef | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.username = (username or self.config.get('username')
                         or raw_setting(self.settings, 'REMOTE_MODEL_BASIC_USERNAME', ''))
        self.password = (password or self.config.get('password')
                         or raw_setting(self.settings, 'REMOTE_MODEL_BASIC_PASSWORD', ''))

    def get_headers(self) -> dict[str, str]:
        if self.username and self.password:
            credentials = f"{self.username}:{self.password}"
            encoded_credentials = base64.b64encode(
                credentials.encode()).decode()
            return {
                'Authorization': f'Basic {encoded_credentials}'
            }
        return {}

    def authenticate_request(self, request_kwargs: dict[str, Any]) -> None:
        if self.username and self.password:
            if 'headers' not in request_kwargs:
                request_kwargs['headers'] = {}
            request_kwargs['headers']['Authorization'] = f'Basic {self._encode_credentials()}'

    def _encode_credentials(self) -> str:
        credentials = f"{self.username}:{self.password}"
        return base64.b64encode(credentials.encode()).decode()
