import requests
from django.conf import settings
from urllib.parse import urljoin
from remote_framework.backends.exceptions import ConfigurationError

from .base import BaseBackend
from ..exceptions import RemoteConnectionError, RemoteAPIError
from ..utils.serializers import json_serializer


class HttpBackend(BaseBackend):
    """
    Backend HTTP/REST para RemoteModel
    Soporta autenticación configurable y formatos de respuesta estándar
    """

    def __init__(self, base_url=None, auth_method=None, auth_config=None,
                 timeout=None, max_retries=None, **kwargs):

        self.base_url = self._get_config_value(
            'REMOTE_MODEL_BASE_URL', base_url, '')
        self.auth_method = self._get_config_value(
            'REMOTE_MODEL_AUTH_METHOD', auth_method, 'none')
        self.auth_config = self._get_config_value(
            'REMOTE_MODEL_AUTH_CONFIG', auth_config, {})

        super().__init__(timeout=timeout, max_retries=max_retries, **kwargs)

    def _setup_backend(self, **kwargs):
        """Configurar sesión HTTP y autenticación"""
        from .auth import get_auth_method

        # Configurar autenticación
        self.auth = get_auth_method(self.auth_method, **self.auth_config)
        # Configurar sesión
        self.session = self.auth.get_session() or requests.Session()
        self._setup_session_headers()

    def _setup_session_headers(self):
        """Configurar headers por defecto de la sesión"""
        default_headers = {
            'Content-Type': 'application/json',
            'User-Agent': f'Django-RemoteModel/{getattr(settings, "REMOTE_MODEL_VERSION", "1.0")}'
        }
        # Agregar headers de autenticación
        auth_headers = self.auth.get_headers()
        default_headers.update(auth_headers)

        self.session.headers.update(default_headers)

    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        """Listar recursos con soporte para filtrado, paginación y ordenamiento"""
        url = self._build_url(model)
        params = self._build_query_params(filters, limit, offset, ordering)

        response = self._request_with_retry('GET', url, params=params)
        data = self._handle_response(response, f"LIST {model.__name__}")

        # Extraer datos de lista del formato de respuesta
        items, total_count = self._extract_list_data(data)

        return {
            'results': [model(**item) for item in items],
            'count': total_count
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

    def update(self, model, remote_id, data):
        """Actualización completa de un recurso (PUT)"""
        url = self._build_url(model, remote_id)
        serialized_data = json_serializer(data)

        response = self._request_with_retry('PUT', url, json=serialized_data)
        result = self._handle_response(
            response, f"UPDATE {model.__name__} {remote_id}")
        return model(**result)

    def patch(self, model, remote_id, data):
        """Actualización parcial de un recurso (PATCH)"""
        url = self._build_url(model, remote_id)
        serialized_data = json_serializer(data)

        response = self._request_with_retry('PATCH', url, json=serialized_data)
        result = self._handle_response(
            response, f"PATCH {model.__name__} {remote_id}")
        return model(**result)

    def validate_model_config(self, model):
        endpoint = model.get_remote_endpoint()
        if not endpoint:
            raise ConfigurationError(
                f"El modelo {model.__name__} debe tener configurado un remote_endpoint"
            )

    def _build_url(self, model, resource_id=None):
        """Construir URL completa para el endpoint"""
        self.validate_model_config(model)
        endpoint = model.get_remote_endpoint()
        base_url = self.base_url.rstrip('/')
        endpoint_path = endpoint.lstrip('/')
        url = urljoin(f"{base_url}/", endpoint_path)
        if resource_id is not None:
            url = urljoin(f"{url}/", f"{resource_id}/")

        return url

    def _extract_list_data(self, data):
        """Extraer datos de lista de diferentes formatos de respuesta"""
        if isinstance(data, dict):
            # Formatos comunes de APIs
            if 'results' in data:
                return data['results'], data.get('count', len(data['results']))
            elif 'data' in data:
                return data['data'], data.get('count', len(data['data']))
            elif 'items' in data:
                return data['items'], data.get('count', len(data['items']))
            else:
                return [], 0
        elif isinstance(data, list):
            return data, len(data)
        else:
            return [], 0

    def _build_query_params(self, filters=None, limit=None, offset=None, ordering=None):
        """Construir parámetros de query para la solicitud"""
        params = {}

        # Filtros
        if filters:
            params.update(self._normalize_filters(filters))

        # Paginación
        if limit is not None:
            params['limit'] = limit
        if offset is not None:
            params['offset'] = offset

        # Ordenamiento
        if ordering:
            params['ordering'] = ','.join(ordering)

        return params

    def _normalize_filters(self, filters):
        """Normalizar filtros para formato de query parameters"""
        normalized = {}
        for key, value in filters.items():
            if value is True:
                value = 'true'
            elif value is False:
                value = 'false'
            elif value is None:
                value = 'null'
            if '__' in key:
                # Ejemplo: precio__gt -> precio_gt
                normalized[key.replace('__', '__')] = value
            else:
                normalized[key] = value

        return normalized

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
        """Realizar petición con reintentos y manejo de autenticación"""

        # Aplicar autenticación a la solicitud
        self.auth.authenticate_request(kwargs)

        for attempt in range(self.max_retries + 1):
            try:
                # Verificar y refrescar autenticación si es necesario
                if self.auth.is_expired():
                    self.auth.refresh_auth()
                    self._setup_session_headers()  # Actualizar headers después del refresh

                response = self.session.request(
                    method, url, timeout=self.timeout, **kwargs
                )

                # Manejar errores de autenticación con reintento
                if response.status_code == 401 and attempt < self.max_retries:
                    self.auth.refresh_auth()
                    self._setup_session_headers()
                    continue

                return response

            except requests.exceptions.Timeout:
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Timeout después de {self.max_retries} intentos para {method} {url}"
                    )
            except requests.exceptions.ConnectionError as e:
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Error de conexión después de {self.max_retries} intentos para {method} {url}: {e}"
                    )
            except requests.exceptions.RequestException as e:
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Error de red después de {self.max_retries} intentos para {method} {url}: {e}"
                    )


class StandardHttpBackend(HttpBackend):
    """
    Backend HTTP para APIs que siguen estándares comunes (Django REST Framework, JSON API, etc.)
    """

    def _extract_list_data(self, data):
        """Extraer datos de lista para APIs estándar"""
        if isinstance(data, dict):
            # Django REST Framework
            if 'results' in data:
                return data['results'], data.get('count', len(data['results']))
            # JSON API
            elif 'data' in data:
                return data['data'], data.get('meta', {}).get('count', len(data['data']))
        return super()._extract_list_data(data)


class SimpleHttpBackend(HttpBackend):
    """
    Backend HTTP simplificado para APIs básicas que devuelven arrays directamente
    """

    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        """Listar recursos - versión simplificada que espera arrays directos"""
        url = self._build_url(model)
        params = self._build_query_params(filters, limit, offset, ordering)

        response = self._request_with_retry('GET', url, params=params)
        data = self._handle_response(response, f"LIST {model.__name__}")

        # Esperar array directo
        if not isinstance(data, list):
            data = []

        return {
            'results': [model(**item) for item in data],
            'count': len(data)
        }
