import requests
from django.conf import settings

from remote_framework.backends.auth import get_auth_method
from .base import BaseBackend
from ..exceptions import RemoteConnectionError, RemoteAPIError
from ..utils.serializers import json_serializer


class HttpBackend(BaseBackend):
    """
    Backend HTTP/REST para RemoteModel
    """

    def __init__(self, base_url=None, auth_method=None, auth_config=None,
                 timeout=None, max_retries=None, **kwargs):

        # Asumimos que BaseBackend existe y toma kwargs
        super().__init__(**kwargs)

        # --- AÑADIR ESTO ---
        # Guardar config de reintentos y timeout
        self.timeout = timeout or getattr(
            settings, 'REMOTE_MODEL_TIMEOUT', 10)
        self.max_retries = max_retries or getattr(
            settings, 'REMOTE_MODEL_MAX_RETRIES', 1)
        # --- FIN DE AÑADIDO ---

        self.base_url = base_url or getattr(
            settings, 'REMOTE_MODEL_BASE_URL', '')

        # Configuración de autenticación
        self.auth_method = auth_method or getattr(
            settings, 'REMOTE_MODEL_AUTH_METHOD', 'none')
        self.auth_config = auth_config or getattr(
            settings, 'REMOTE_MODEL_AUTH_CONFIG', {})

        # Inicializar autenticación
        self.auth = get_auth_method(self.auth_method, **self.auth_config)

        # Configurar sesión
        self.session = self.auth.get_session() or requests.Session()

        # Headers por defecto
        default_headers = {
            'Content-Type': 'application/json',
            'User-Agent': 'Django-RemoteModel/1.0'
        }

        # Agregar headers de autenticación
        auth_headers = self.auth.get_headers()
        default_headers.update(auth_headers)

        self.session.headers.update(default_headers)

    def _build_url(self, model, resource_id=None):
        """Construir URL completa para el endpoint"""
        endpoint = model.get_remote_endpoint()
        url = f"{self.base_url.rstrip('/')}/{endpoint.lstrip('/')}"
        if resource_id is not None:
            url = f"{url}{resource_id}/"
        return url

    def _build_params(self, filters=None, limit=None, offset=None, ordering=None):
        """Construir parámetros de query"""
        params = {}

        if filters:
            # Convertir filters Django a parámetros de API
            for key, value in filters.items():
                params[key] = value

        if limit is not None:
            params['limit'] = limit

        if offset is not None:
            params['offset'] = offset

        if ordering:
            params['ordering'] = ','.join(ordering)

        return params

    def _handle_response(self, response, operation):
        """Manejar respuesta HTTP"""
        if response.status_code >= 400:
            raise RemoteAPIError(
                message=f"Error en {operation}: {response.status_code} - {response.text}",
                status_code=response.status_code,
                response_data=response.text
            )

        try:
            return response.json()
        except ValueError as e:
            raise RemoteAPIError(
                message=f"Error parseando JSON en {operation}: {e}",
                status_code=response.status_code,
                response_data=response.text
            )

    def _request_with_retry(self, method, url, **kwargs):
        """Realizar petición con reintentos y autenticación"""

        # Aplicar autenticación a los kwargs de la petición
        self.auth.authenticate_request(kwargs)

        for attempt in range(self.max_retries + 1):
            try:
                # Verificar si la autenticación necesita refresh
                if self.auth.is_expired():
                    self.auth.refresh_auth()

                response = self.session.request(
                    method, url, timeout=self.timeout, **kwargs)

                # Si es error 401, intentar refresh de auth
                if response.status_code == 401 and attempt < self.max_retries:
                    self.auth.refresh_auth()
                    continue

                return response

            except requests.exceptions.Timeout:
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Timeout después de {self.max_retries} intentos")
            except requests.exceptions.ConnectionError as e:
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Error de conexión después de {self.max_retries} intentos: {e}")
            except requests.exceptions.RequestException as e:
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Error de red después de {self.max_retries} intentos: {e}")

    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        url = self._build_url(model)
        params = self._build_params(filters, limit, offset, ordering)

        response = self._request_with_retry('GET', url, params=params)
        data = self._handle_response(response, f"LIST {model.__name__}")

        count = None
        results_data = data

        if isinstance(data, dict):
            # ¡Capturamos el count total de la API!
            if 'count' in data:
                count = data['count']

            if 'results' in data:
                results_data = data['results']  # Formato paginado
            elif 'data' in data:
                results_data = data['data']
            elif 'items' in data:
                results_data = data['items']
            else:
                # No es un formato de lista esperado, probablemente no es una lista
                results_data = []

        # Asegurarnos de que results_data sea una lista
        if not isinstance(results_data, list):
            results_data = []

        # Si la API no dio un count, lo calculamos (solo para esta página)
        if count is None:
            count = len(results_data)

        # ¡Devolvemos un dict con los resultados Y el count!
        return {
            'results': [model(**item) for item in results_data],
            'count': count
        }

    def get(self, model, remote_id):
        url = self._build_url(model, remote_id)
        response = self._request_with_retry('GET', url)
        data = self._handle_response(
            response, f"GET {model.__name__} {remote_id}")
        return model(**data)

    def create(self, model, data):
        url = self._build_url(model)
        serialized_data = json_serializer(data)
        response = self._request_with_retry('POST', url, json=serialized_data)
        result = self._handle_response(response, f"CREATE {model.__name__}")
        return model(**result)

    def update(self, model, remote_id, data):
        url = self._build_url(model, remote_id)
        serialized_data = json_serializer(data)
        response = self._request_with_retry('PUT', url, json=serialized_data)
        result = self._handle_response(
            response, f"UPDATE {model.__name__} {remote_id}")
        return model(**result)

    def delete(self, model, remote_id):
        url = self._build_url(model, remote_id)
        response = self._request_with_retry('DELETE', url)
        self._handle_response(response, f"DELETE {model.__name__} {remote_id}")
        return True

    def patch(self, model, remote_id, data):
        """Actualización parcial"""
        url = self._build_url(model, remote_id)
        serialized_data = json_serializer(data)
        response = self._request_with_retry('PATCH', url, json=serialized_data)
        result = self._handle_response(
            response, f"PATCH {model.__name__} {remote_id}")
        return model(**result)
