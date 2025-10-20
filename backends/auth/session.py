import requests
from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from .base import BaseAuth


class SessionAuth(BaseAuth):
    """
    Autenticación usando sesiones Django (para APIs internas)
    """

    def __init__(self, session_key=None, **kwargs):
        super().__init__(**kwargs)
        self.session_key = session_key or self.config.get('session_key')
        self._session = None

    def get_session(self):
        if self._session is None and self.session_key:
            self._session = SessionStore(session_key=self.session_key)
        return self._session

    def get_headers(self):
        headers = {}
        session = self.get_session()

        if session and self.session_key:
            # Usar cookie de sesión
            headers['Cookie'] = f'sessionid={self.session_key}'

        return headers

    def authenticate_request(self, request_kwargs):
        session = self.get_session()
        if session:
            # Agregar cookies a la petición
            if 'cookies' not in request_kwargs:
                request_kwargs['cookies'] = {}
            request_kwargs['cookies']['sessionid'] = self.session_key

            # Agregar headers CSRF si está disponible
            if hasattr(session, 'get'):
                csrf_token = session.get('csrf_token')
                if csrf_token:
                    request_kwargs['headers']['X-CSRFToken'] = csrf_token

    def is_expired(self):
        session = self.get_session()
        if session:
            return session.is_empty()
        return True
