import requests
from django.conf import settings
from urllib.parse import urljoin
from remote_framework.backends.exceptions import ConfigurationError

from .base import BaseBackend
from ..exceptions import RemoteConnectionError, RemoteAPIError
from ..utils.serializers import json_serializer


class HttpBackend(BaseBackend):
    """
    HTTP/REST backend for RemoteModel
    Supports configurable authentication and standard response formats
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
        """Configure HTTP session and authentication"""
        from .auth import get_auth_method

        # Configure authentication
        self.auth = get_auth_method(self.auth_method, **self.auth_config)
        # Configure session
        self.session = self.auth.get_session() or requests.Session()
        self._setup_session_headers()

    def _setup_session_headers(self):
        """Configure default session headers"""
        default_headers = {
            'Content-Type': 'application/json',
            'User-Agent': f'Django-RemoteModel/{getattr(settings, "REMOTE_MODEL_VERSION", "1.0")}'
        }
        # Add authentication headers
        auth_headers = self.auth.get_headers()
        default_headers.update(auth_headers)

        self.session.headers.update(default_headers)

    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        """List resources with filtering, pagination and ordering support"""
        try:
            url = self._build_url(model)
            params = self._build_query_params(filters, limit, offset, ordering)

            response = self._request_with_retry('GET', url, params=params)
            data = self._handle_response(response, f"LIST {model.__name__}")

            # Extract list data from response format
            items, total_count = self._extract_list_data(data)

            return {
                'results': items,
                'count': total_count
            }
        except (RemoteConnectionError, RemoteAPIError):
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during list operation: {str(e)}")

    def get(self, model, remote_id):
        """Retrieve specific resource by ID"""
        try:
            url = self._build_url(model, remote_id)
            response = self._request_with_retry('GET', url)
            data = self._handle_response(
                response, f"GET {model.__name__} {remote_id}")
            return model(**data)
        except (RemoteConnectionError, RemoteAPIError):
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during get operation: {str(e)}")

    def create(self, model, data):
        """Create new resource"""
        try:
            url = self._build_url(model)
            serialized_data = json_serializer(data)
            response = self._request_with_retry(
                'POST', url, json=serialized_data)
            result = self._handle_response(
                response, f"CREATE {model.__name__}")
            return model(**result)
        except (RemoteConnectionError, RemoteAPIError):
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during create operation: {str(e)}")

    def update(self, model, remote_id, data):
        """Full resource update (PUT)"""
        try:
            url = self._build_url(model, remote_id)
            serialized_data = json_serializer(data)
            response = self._request_with_retry(
                'PUT', url, json=serialized_data)
            result = self._handle_response(
                response, f"UPDATE {model.__name__} {remote_id}")
            return model(**result)
        except (RemoteConnectionError, RemoteAPIError):
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during update operation: {str(e)}")

    def patch(self, model, remote_id, data):
        """Partial resource update (PATCH)"""
        try:
            url = self._build_url(model, remote_id)
            serialized_data = json_serializer(data)
            response = self._request_with_retry(
                'PATCH', url, json=serialized_data)
            result = self._handle_response(
                response, f"PATCH {model.__name__} {remote_id}")
            return model(**result)
        except (RemoteConnectionError, RemoteAPIError):
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during patch operation: {str(e)}")

    def delete(self, model, remote_id, get_instance=False):
        """Delete resource"""
        try:
            url = self._build_url(model, remote_id)
            params = {}
            if get_instance:
                params = self._build_query_params(
                    filters={'get_instance': get_instance})
            response = self._request_with_retry('DELETE', url, params=params)
            result = self._handle_response(
                response, f"DELETE {model.__name__} {remote_id}")
            if result and type(result) != bool:
                return model(**result)
            return result
        except (RemoteConnectionError, RemoteAPIError):
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during delete operation: {str(e)}")

    def validate_model_config(self, model):
        """Validate model has required configuration"""
        endpoint = model.get_remote_endpoint()
        if not endpoint:
            raise ConfigurationError(
                f"Model {model.__name__} must have remote_endpoint configured"
            )

    def _build_url(self, model, resource_id=None):
        """Build complete URL for endpoint"""
        self.validate_model_config(model)
        endpoint = model.get_remote_endpoint()
        model_base_url = model.get_remote_base_url()
        base_url = model_base_url if model_base_url else self.base_url
        base_url = base_url.rstrip('/')
        endpoint_path = endpoint.lstrip('/')
        url = urljoin(f"{base_url}/", endpoint_path)
        if resource_id is not None:
            url = urljoin(f"{url}/", f"{resource_id}/")
        return url

    def _extract_list_data(self, data):
        """Extract list data from different response formats"""
        if isinstance(data, dict):
            # Common API formats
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
        """Build query parameters for request"""
        params = {}

        # Filters
        if filters:
            params.update(self._normalize_filters(filters))

        # Pagination
        if limit is not None:
            params['limit'] = limit
        if offset is not None:
            params['offset'] = offset

        # Ordering
        if ordering:
            params['ordering'] = ','.join(ordering)

        return params

    def _normalize_filters(self, filters):
        """Normalize filters for query parameters format"""
        normalized = {}
        for key, value in filters.items():
            # Convert Python values to API-compatible strings
            if value is True:
                value = 'true'
            elif value is False:
                value = 'false'
            elif value is None:
                value = 'null'

            # Keep original key (don't replace __ with _)
            normalized[key] = value

        return normalized

    def _handle_response(self, response, operation):
        """Handle HTTP response with proper error handling"""

        if response.status_code == 204:
            return True

        if response.status_code >= 400:
            raise RemoteAPIError(
                message=f"Error in {operation}: {response.status_code} - {response.text}",
                status_code=response.status_code,
                response_data=response.text
            )

        try:
            return response.json()
        except ValueError as e:  # requests 2.27+ usa JSONDecodeError, que hereda de ValueError
            raise RemoteAPIError(
                message=f"JSON parsing error in {operation}: {str(e)}",
                status_code=response.status_code,
                response_data=response.text
            )
        except Exception as e:
            raise RemoteAPIError(
                message=f"Response processing error in {operation}: {str(e)}",
                status_code=response.status_code,
                response_data=response.text
            )

    def _request_with_retry(self, method, url, **kwargs):
        """Execute request with retries and authentication handling"""
        # Apply authentication to request
        self.auth.authenticate_request(kwargs)

        for attempt in range(self.max_retries + 1):
            try:
                # Check and refresh authentication if needed
                if self.auth.is_expired():
                    self.auth.refresh_auth()
                    self._setup_session_headers()

                response = self.session.request(
                    method, url, timeout=self.timeout, **kwargs
                )

                # Handle authentication errors with retry
                if response.status_code == 401 and attempt < self.max_retries:
                    self.auth.refresh_auth()
                    self._setup_session_headers()
                    continue

                return response

            except requests.exceptions.Timeout as e:
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Timeout after {self.max_retries} attempts for {method} {url}: {str(e)}"
                    )
            except requests.exceptions.ConnectionError as e:
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Connection error after {self.max_retries} attempts for {method} {url}: {str(e)}"
                    )
            except requests.exceptions.RequestException as e:
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Network error after {self.max_retries} attempts for {method} {url}: {str(e)}"
                    )
            except Exception as e:
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Unexpected error during request to {method} {url}: {str(e)}"
                    )


class StandardHttpBackend(HttpBackend):
    """
    HTTP backend for standard APIs (Django REST Framework, JSON API, etc.)
    """

    def _extract_list_data(self, data):
        """Extract list data for standard APIs"""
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
    Simplified HTTP backend for basic APIs returning arrays directly
    """

    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        """List resources - simplified version expecting direct arrays"""
        try:
            url = self._build_url(model)
            params = self._build_query_params(filters, limit, offset, ordering)

            response = self._request_with_retry('GET', url, params=params)
            data = self._handle_response(response, f"LIST {model.__name__}")

            # Expect direct array
            if not isinstance(data, list):
                data = []

            return {
                'results': data,
                'count': len(data)
            }
        except (RemoteConnectionError, RemoteAPIError):
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during list operation: {str(e)}")
