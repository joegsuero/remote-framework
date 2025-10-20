class AuthError(Exception):
    """Error general de autenticación"""
    pass


class TokenExpiredError(AuthError):
    """Error cuando el token ha expirado"""
    pass


class InvalidCredentialsError(AuthError):
    """Error cuando las credenciales son inválidas"""
    pass
