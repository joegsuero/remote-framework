"""Short-lived service tokens, kept fresh and checked before they are sent.

The mechanics live in :mod:`remote_framework.tokens`; this is the adapter that
puts one on a request. What it does differently from the other auth methods in
this package is that the credential is never put on the session: a rotating
token attached once at construction is a token that stops working an hour
later, and the failure looks like the remote service rejecting a valid
credential.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ...tokens import DEFAULT_LEEWAY, TokenManager, build_source
from .base import BaseAuth
from .exceptions import AuthError

if TYPE_CHECKING:
    from ...tokens import TokenSource


class ServiceTokenAuth(BaseAuth):
    """Bearer authentication with a token that expires and is replaced.

    Configure a source — a file the platform rewrites, or a callable that
    fetches one — and the audience the token must carry::

        REMOTE_MODEL_AUTH_METHOD = 'service_token'
        REMOTE_MODEL_TOKEN_FILE = '/var/run/secrets/tokens/catalog'
        REMOTE_MODEL_TOKEN_AUDIENCE = 'catalog'
    """

    def __init__(self, source: TokenSource | Callable[[], Any] | str | None = None,
                 token_file: str | None = None, audience: str | None = None,
                 leeway: float | None = None, header: str = 'Authorization',
                 scheme: str = 'Bearer', **kwargs: Any) -> None:
        super().__init__(**kwargs)

        source = source or self.config.get('source')
        if isinstance(source, str):
            source = _resolve(source)
        token_file = (token_file or self.config.get('token_file')
                      or self.settings.get_value('REMOTE_MODEL_TOKEN_FILE'))
        if source is None and token_file is None:
            configured = self.settings.get_value('REMOTE_MODEL_TOKEN_SOURCE')
            if configured:
                source = _resolve(configured)

        self.header = header
        self.scheme = scheme
        self.audience = (audience or self.config.get('audience')
                         or self.settings.get_value('REMOTE_MODEL_TOKEN_AUDIENCE'))
        leeway = (leeway if leeway is not None else self.config.get('leeway'))
        if leeway is None:
            leeway = self.settings.get_value('REMOTE_MODEL_TOKEN_LEEWAY',
                                        DEFAULT_LEEWAY)

        built = build_source(source=source, token_file=token_file)
        if built is None:
            raise AuthError(
                "Service token authentication needs somewhere to get a token "
                "from. Set REMOTE_MODEL_TOKEN_FILE to a file the platform "
                "rotates, or REMOTE_MODEL_TOKEN_SOURCE to a dotted path to a "
                "callable that returns one."
            )
        self.manager = TokenManager(built, audience=self.audience,
                                    leeway=leeway)

    def get_headers(self) -> dict[str, str]:
        """Nothing. The token belongs on the request, not on the session.

        ``_setup_session_headers`` runs once; a token put there would be the
        one this process presents for the rest of its life, and the failure —
        a service rejecting a credential that looks perfectly valid in the
        configuration — is a bad afternoon.
        """
        return {}

    def authenticate_request(self, request_kwargs: dict[str, Any]) -> None:
        token = self.manager.current()
        request_kwargs.setdefault('headers', {})
        request_kwargs['headers'][self.header] = f'{self.scheme} {token.value}'

    def is_expired(self) -> bool:
        """Always ``False``: expiry is the manager's business.

        Answering truthfully would make the backend call ``refresh_auth()``
        before the request, duplicating a decision that is already made — and
        made better, since the manager knows whether another thread is
        already fetching.
        """
        return False

    def refresh_auth(self) -> None:
        """Drop the current token. Called when the callee answered 401.

        That answer is more authoritative than any expiry claim the token
        carried: the service that has to accept it says it will not.
        """
        self.manager.invalidate()


def _resolve(dotted_path: str) -> Any:
    """Import ``module.attribute`` from a dotted path."""
    import importlib

    module_path, _, attribute = dotted_path.rpartition('.')
    if not module_path:
        raise AuthError(
            f"'{dotted_path}' is not a dotted path to a callable. Expected "
            f"something like 'myapp.auth.fetch_service_token'."
        )
    try:
        return getattr(importlib.import_module(module_path), attribute)
    except (ImportError, AttributeError) as e:
        raise AuthError(
            f"Could not import the token source '{dotted_path}': {e}"
        ) from e
