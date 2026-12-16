from __future__ import annotations

from ...exceptions import ConfigurationError


class AuthError(Exception):
    """Authentication error for remote API connections."""


class RetiredAuthMethod(AuthError, ConfigurationError):
    """An auth method that existed and was removed on purpose.

    A ``ConfigurationError`` as well, so that ``build_backend`` lets it through
    as itself: wrapped in a generic "error initializing backend" it would read
    like a typo in the settings, and the person reading it would go looking
    for one.
    """


class TokenExpiredError(AuthError):
    """API authentication token has expired."""


class InvalidCredentialsError(AuthError):
    """Invalid credentials provided for API authentication."""
