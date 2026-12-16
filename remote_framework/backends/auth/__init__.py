"""Authentication method registry.

Concrete auth classes are imported on demand, not at package import time.
That keeps optional dependencies optional: ``jwt`` auth needs PyJWT, which an
install that only ever uses token auth should not require.
"""

from __future__ import annotations

import importlib
from typing import Any

from ...config import SETTINGS
from .base import BaseAuth
from .exceptions import AuthError, RetiredAuthMethod

_AUTH_METHODS = {
    'token': '.token.TokenAuth',
    'basic': '.basic.BasicAuth',
    'jwt': '.jwt.JWTAuth',
    'service_token': '.service_token.ServiceTokenAuth',
    'oauth2': '.oauth.OAuth2Auth',
    'none': '.base.NoAuth',
}

#: Lazily re-exported names, so ``from ...auth import TokenAuth`` keeps working
#: without importing every auth module up front.
_LAZY_EXPORTS = {
    'TokenAuth': '.token',
    'BasicAuth': '.basic',
    'JWTAuth': '.jwt',
    'ServiceTokenAuth': '.service_token',
    'OAuth2Auth': '.oauth',
    'NoAuth': '.base',
}


#: Methods that were removed, and what to use instead. Kept apart from "not
#: registered" so the error says it was a decision, not a misspelling.
RETIRED_AUTH_METHODS = {
    'session': (
        "auth_method 'session' was removed in 0.4.0. It never worked: it "
        "built a Django SessionStore and asked it for HTTP headers, and a "
        "browser session cookie is not an identity one service should present "
        "to another anyway. Use 'service_token' with an audience, request "
        "signing (REMOTE_MODEL_SIGNING_KEY), or a client certificate "
        "(REMOTE_MODEL_TLS_CLIENT_CERT)."
    ),
}


def _import_string(dotted_path: str) -> Any:
    """Import ``module.Class`` from a dotted path, absolute or package-relative."""
    if dotted_path.startswith('.'):
        module_path, class_name = dotted_path.rsplit('.', 1)
        module = importlib.import_module(module_path, package=__package__)
    else:
        module_path, class_name = dotted_path.rsplit('.', 1)
        module = importlib.import_module(module_path)
    return getattr(module, class_name)


def get_auth_class(method_name: str | None = None) -> type[BaseAuth]:
    """Return the auth *class* registered under ``method_name``."""
    if method_name is None:
        method_name = SETTINGS.get_value('REMOTE_MODEL_AUTH_METHOD', 'none')

    if method_name in RETIRED_AUTH_METHODS and method_name not in _AUTH_METHODS:
        raise RetiredAuthMethod(RETIRED_AUTH_METHODS[method_name])
    if method_name not in _AUTH_METHODS:
        raise AuthError(
            f"Authentication method '{method_name}' is not available. "
            f"Available methods: {list(_AUTH_METHODS.keys())}"
        )

    try:
        return _import_string(_AUTH_METHODS[method_name])
    except (ImportError, AttributeError) as e:
        raise AuthError(
            f"Could not import auth method '{method_name}': {e}") from e


def get_auth_method(method_name: str | None = None, **kwargs: Any) -> BaseAuth:
    """Return a configured auth *instance* for ``method_name``."""
    auth_class = get_auth_class(method_name)
    try:
        auth = auth_class(**kwargs)
        checking = getattr(auth, 'check_credentials', None)
        if checking is not None:
            checking()
        return auth
    except AuthError:
        raise
    except Exception as e:
        raise AuthError(
            f"Error initializing auth '{method_name}': {e}") from e


def register_auth_method(name: str, class_path: str) -> None:
    """Register a custom authentication method by dotted import path."""
    _AUTH_METHODS[name] = class_path


def get_available_auth_methods() -> list[str]:
    """List the registered authentication method names."""
    return list(_AUTH_METHODS.keys())


def __getattr__(name: str) -> Any:
    """PEP 562 lazy attribute access for the concrete auth classes."""
    if name in _LAZY_EXPORTS:
        module = importlib.import_module(_LAZY_EXPORTS[name], package=__package__)
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    'AuthError', 'BaseAuth', 'RetiredAuthMethod', 'RETIRED_AUTH_METHODS',
    'get_auth_class', 'get_auth_method',
    'register_auth_method', 'get_available_auth_methods',
    *_LAZY_EXPORTS,
]
