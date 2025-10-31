class AuthError(Exception):
    """Authentication error for remote API connections."""


class TokenExpiredError(AuthError):
    """API authentication token has expired."""


class InvalidCredentialsError(AuthError):
    """Invalid credentials provided for API authentication."""
