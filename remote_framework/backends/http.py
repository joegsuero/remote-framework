from .exceptions import ConfigurationError
import requests
import logging
from urllib.parse import urljoin
from requests.exceptions import Timeout, ConnectionError, RequestException, JSONDecodeError

from remote_framework.backends.exceptions import ConfigurationError
from .base import BaseBackend
from ..exceptions import RemoteConnectionError, RemoteAPIError
from ..utils.serializers import json_serializer
from ..security import URLValidator, sanitize_headers
from remote_framework.config import RemoteSettings

logger = logging.getLogger('remote_framework.http')

REQUESTS_CONNECTION_EXCEPTIONS = (Timeout, ConnectionError, RequestException)
REMOTE_EXCEPTIONS = (RemoteConnectionError, RemoteAPIError)


class HttpBackend(BaseBackend):

    def __init__(self, base_url=None, auth_method=None, auth_config=None,
                 timeout=None, max_retries=None, config: RemoteSettings = None, **kwargs):

        super().__init__(
            config=config,
            timeout=timeout,
            max_retries=max_retries,
            **kwargs
        )

        self.base_url = self._get_config_value(
            'REMOTE_MODEL_BASE_URL', base_url, default='')
        self.auth_method = self._get_config_value(
            'REMOTE_MODEL_AUTH_METHOD', auth_method, default='none')
        self.auth_config = self._get_config_value(
            'REMOTE_MODEL_AUTH_CONFIG', auth_config, default={})

        # Initialize URL security validator
        require_https = self._get_config_value(
            'REMOTE_MODEL_REQUIRE_HTTPS', default=True)
        allowed_hosts = self._get_config_value(
            'REMOTE_MODEL_ALLOWED_HOSTS', default=None)
        self._url_validator = URLValidator(
            require_https=require_https,
            allowed_hosts=allowed_hosts
        )

        self._setup_backend(**kwargs)

    def _setup_backend(self, **kwargs):
        """Inicializa la sesión HTTP y la autenticación."""

        if not self.base_url:
            raise ConfigurationError(
                "HttpBackend requires a base_url (via settings or __init__).")

        self._session = requests.Session()
        self._configure_auth()

    def _configure_auth(self):
        """Método para aplicar la autenticación basada en self.auth_method."""

        from .auth import get_auth_method
        self.auth = get_auth_method(self.auth_method, **self.auth_config)
        self.session = self.auth.get_session() or requests.Session()
        self._setup_session_headers()

    def _setup_session_headers(self):
        """Configure default session headers"""
        default_headers = {
            'Content-Type': 'application/json',
            'User-Agent': f'Django-RemoteModel/{self.config.get_value("REMOTE_MODEL_VERSION", "1.0")}'
        }

        # Merge authentication headers
        default_headers.update(self.auth.get_headers())
        self.session.headers.update(default_headers)

    # --- CORE CRUD OPERATIONS ---

    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        """List resources with filtering, pagination and ordering support."""
        try:
            url = self._build_url(model)
            params = self._build_query_params(filters, limit, offset, ordering)
            response = self._request_with_retry('GET', url, params=params)
            data = self._handle_response(response, f"LIST {model.__name__}")

            items, total_count = self._extract_list_data(data)

            return {'results': items, 'count': total_count}
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during list operation: {e}")

    def request(self, method, url, **kwargs):
        """Execute a raw request to a specific URL."""
        # Prepend base_url if it's a relative path
        if not url.startswith(('http://', 'https://')):
            url = urljoin(f"{self.base_url.rstrip('/')}/", url.lstrip('/'))
        
        # Validate URL security
        self._url_validator.validate(url)
        
        response = self._request_with_retry(method, url, **kwargs)
        return self._handle_response(response, f"RAW {method} {url}")

    def get(self, model, remote_id):
        """Retrieve specific resource by ID."""
        try:
            url = self._build_url(model, remote_id)
            response = self._request_with_retry('GET', url)
            data = self._handle_response(
                response, f"GET {model.__name__} {remote_id}")
            return model(**data)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during get operation: {e}")

    def create(self, model, data):
        """Create new resource (POST)."""
        try:
            url = self._build_url(model)
            serialized_data = json_serializer(data)
            response = self._request_with_retry(
                'POST', url, json=serialized_data)
            result = self._handle_response(
                response, f"CREATE {model.__name__}")
            return model(**result)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during create operation: {e}")

    def update(self, model, remote_id, data):
        """Full resource update (PUT)."""
        try:
            url = self._build_url(model, remote_id)
            serialized_data = json_serializer(data)
            response = self._request_with_retry(
                'PUT', url, json=serialized_data)
            result = self._handle_response(
                response, f"UPDATE {model.__name__} {remote_id}")
            return model(**result)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during update operation: {e}")

    def patch(self, model, remote_id, data):
        """Partial resource update (PATCH). Overrides BaseBackend."""
        try:
            url = self._build_url(model, remote_id)
            serialized_data = json_serializer(data)
            response = self._request_with_retry(
                'PATCH', url, json=serialized_data)
            result = self._handle_response(
                response, f"PATCH {model.__name__} {remote_id}")
            return model(**result)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during patch operation: {e}")

    def delete(self, model, remote_id, get_instance=False):
        """Delete resource."""
        try:
            url = self._build_url(model, remote_id)
            params = {'get_instance': True} if get_instance else {}
            response = self._request_with_retry('DELETE', url, params=params)
            result = self._handle_response(
                response, f"DELETE {model.__name__} {remote_id}")

            # Return model instance if data is returned, otherwise return result (True or None)
            if isinstance(result, dict):
                return model(**result)
            return result
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during delete operation: {e}")

    # --- URL & PARAMETER BUILDING ---

    def _build_url(self, model, resource_id=None):
        """Build complete URL for endpoint with security validation."""
        self._validate_model_config(model)

        endpoint = model.get_remote_endpoint()
        model_base_url = model.get_remote_base_url()
        base_url = model_base_url or self.base_url

        # Ensure base URL ends with a slash for safe urljoin operations
        url = urljoin(f"{base_url.rstrip('/')}/", endpoint.lstrip('/'))

        if resource_id is not None:
            # Append ID to URL, ensuring a trailing slash
            url = urljoin(f"{url.rstrip('/')}/", f"{resource_id}/")

        # Validate URL against security policies
        self._url_validator.validate(url)

        return url

    def _extract_list_data(self, data):
        """Extract list data from common API response formats."""
        if isinstance(data, dict):
            # Check for common API list formats (DRF, JSON API, generic)
            if 'results' in data:
                return data['results'], data.get('count', len(data['results']))
            elif 'data' in data:
                return data['data'], data.get('count', len(data['data']))
            elif 'items' in data:
                return data['items'], data.get('count', len(data['items']))

        elif isinstance(data, list):
            # Direct array response
            return data, len(data)

        return [], 0  # Fallback

    def _build_query_params(self, filters=None, limit=None, offset=None, ordering=None):
        """Build query parameters for request."""
        params = {}
        if filters:
            params.update(self._normalize_filters(filters))
        if limit is not None:
            params['limit'] = limit
        if offset is not None:
            params['offset'] = offset
        if ordering:
            params['ordering'] = ','.join(ordering)
        return params

    def _normalize_filters(self, filters):
        """Normalize filters for query parameters format (e.g., bool/None to string)."""
        normalized = {}
        for key, value in filters.items():
            if value is True:
                value = 'true'
            elif value is False:
                value = 'false'
            elif value is None:
                value = 'null'
            # Keep original key (DRF-style lookups like field__gt)
            normalized[key] = value
        return normalized

    def _validate_model_config(self, model):
        """Ensure the model has a remote endpoint configured."""
        endpoint = model.get_remote_endpoint()
        if not endpoint:
            raise ConfigurationError(
                f"Model {model.__name__} must have remote_endpoint configured or return a value from get_remote_endpoint()"
            )

    # --- REQUEST & RESPONSE HANDLING ---

    def _handle_response(self, response, operation):
        """Handle HTTP response with proper error handling."""

        if response.status_code == 204:
            return True  # No Content, success

        # Use requests' built-in check for HTTP errors (4xx, 5xx)
        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError:
            # Capture and re-raise as a RemoteAPIError with status code
            raise RemoteAPIError(
                message=f"Error in {operation}: {response.status_code} - {response.text}",
                status_code=response.status_code,
                response_data=response.text
            )

        try:
            return response.json()
        except JSONDecodeError as e:
            # Handle JSON parsing errors specifically
            raise RemoteAPIError(
                message=f"JSON parsing error in {operation}: {e}",
                status_code=response.status_code,
                response_data=response.text
            )
        except Exception as e:
            # Catch other potential errors
            raise RemoteAPIError(
                message=f"Response processing error in {operation}: {e}",
                status_code=response.status_code,
                response_data=response.text
            )

    def _request_with_retry(self, method, url, **kwargs):
        """Execute request with retries and authentication handling."""
        # Initial authentication application (e.g., adding token)
        self.auth.authenticate_request(kwargs)

        for attempt in range(self.max_retries + 1):
            try:
                # 1. Pre-check auth expiry and refresh if needed
                if self.auth.is_expired():
                    logger.debug("Auth expired, refreshing before request.")
                    self.auth.refresh_auth()
                    self._setup_session_headers()  # Update headers in session

                logger.debug(
                    "%s %s (attempt %d/%d)",
                    method, url, attempt + 1, self.max_retries + 1
                )

                response = self.session.request(
                    method, url, timeout=self.timeout, **kwargs
                )

                logger.debug(
                    "%s %s -> %d",
                    method, url, response.status_code
                )

                # 2. Post-check auth expiry (e.g., 401 response)
                if response.status_code == 401 and attempt < self.max_retries:
                    logger.warning(
                        "Received 401 on %s %s, refreshing auth (attempt %d).",
                        method, url, attempt + 1
                    )
                    self.auth.refresh_auth()  # Attempt refresh
                    self._setup_session_headers()
                    continue  # Retry request

                return response

            except REQUESTS_CONNECTION_EXCEPTIONS as e:
                # Handle all network/connection/timeout errors
                logger.warning(
                    "Network error on %s %s (attempt %d/%d): %s",
                    method, url, attempt + 1, self.max_retries + 1, e
                )
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Network error after {self.max_retries} attempts for {method} {url}: {e}"
                    )
                # If not last attempt, the loop continues (implicitly retries)
            except Exception as e:
                # Handle unexpected errors
                if attempt == self.max_retries:
                    raise RemoteConnectionError(
                        f"Unexpected error during request to {method} {url}: {e}"
                    )
