"""The HTTP backend: the REST binding, the request policy, and ``requests``.

What used to be one class doing three jobs is now three pieces (ADR-010):
where an operation goes and how its query travels is
:mod:`remote_framework.binding.rest`; when to retry, back off, cut the circuit
or give up is :mod:`remote_framework.pipeline`; this module builds the backend
from its configuration, maps the CRUD operations onto the binding, and sends
the requests the policy asks for through a ``requests`` session with the
address pinned and the peer verified.
"""

import logging
import os
from urllib.parse import urljoin, urlparse

import requests

from remote_framework.backends.exceptions import ConfigurationError
from remote_framework.config import RemoteSettings

from ..binding import rest
from ..codec import to_json as json_serializer
from ..deadlines import DEADLINE_HEADER
from ..exceptions import (
    RemoteAPIError,
    RemoteConnectionError,
    RemoteRateLimited,
    SecurityError,
    exception_for_status,
)
from ..pipeline import (  # noqa: F401 -- re-exported: imported from here before the split
    IDEMPOTENCY_KEY_HEADER,
    IDEMPOTENT_METHODS,
    NON_RETRYABLE_EXCEPTIONS,
    REMOTE_EXCEPTIONS,
    REQUESTS_CONNECTION_EXCEPTIONS,
    SERVER_ERROR_STATUS,
    RequestPolicy,
    drive,
    perform_blocking,
)
from ..querystring import MatchesNothing
from ..resilience import NullCircuitBreaker, get_shared_breaker
from ..security import DEFAULT_PROFILE, URLValidator, get_profile, redact_structure
from ..signing import RequestSigner
from ..tls import RotationWatcher, TLSConfig
from ..transport import install as install_pinning
from ..transport import peer_must_be, pinned_to
from .base import BaseBackend

logger = logging.getLogger('remote_framework.http')

#: Longest error-response excerpt copied into an exception message. Bodies end
#: up in logs and in Sentry, and can carry PII or secrets.
MAX_ERROR_BODY_CHARS = 500


class HttpBackend(RequestPolicy, BaseBackend):

    def __init__(self, base_url=None, auth_method=None, auth_config=None,
                 timeout=None, max_retries=None, config: RemoteSettings = None,
                 circuit_breaker=None, tls=None, signer=None, **kwargs):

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

        # Security posture. `require_https` stays honoured when set explicitly;
        # left unset, the profile decides.
        self.security_profile = get_profile(self._get_config_value(
            'REMOTE_MODEL_SECURITY_PROFILE', default=DEFAULT_PROFILE))
        self.max_redirects = self._get_config_value(
            'REMOTE_MODEL_MAX_REDIRECTS', default=5)
        self.retry_backoff = self._get_config_value(
            'REMOTE_MODEL_RETRY_BACKOFF', default=0.5)
        self.retry_backoff_max = self._get_config_value(
            'REMOTE_MODEL_RETRY_BACKOFF_MAX', default=30.0)
        self.deadline_header = self._get_config_value(
            'REMOTE_MODEL_DEADLINE_HEADER', default=DEADLINE_HEADER)
        self.propagate_deadline = self._get_config_value(
            'REMOTE_MODEL_PROPAGATE_DEADLINE', default=True)
        self.propagate_trace = self._get_config_value(
            'REMOTE_MODEL_PROPAGATE_TRACE', default=True)
        self.pin_address = self._get_config_value(
            'REMOTE_MODEL_PIN_ADDRESS', default=True)
        explicit = self._get_config_value('REMOTE_MODEL_TRUST_ENV_PROXIES')
        self.trust_env_proxies = (self.security_profile.trust_env_proxies
                                  if explicit is None else bool(explicit))
        self.circuit_breaker = self._build_circuit_breaker(circuit_breaker)
        self.tls = tls if tls is not None else self._build_tls_config()
        self.signer = signer if signer is not None else self._build_signer()
        # Only watch files that exist: with no client material there is
        # nothing to rotate, and the request path should not pay a stat for it.
        paths = self.tls.material_paths()
        self._rotation = RotationWatcher(paths) if paths else None
        self._url_validator = URLValidator(
            require_https=self._get_config_value('REMOTE_MODEL_REQUIRE_HTTPS'),
            allowed_hosts=self._get_config_value('REMOTE_MODEL_ALLOWED_HOSTS'),
            profile=self.security_profile,
        )

        self._setup_backend(**kwargs)

    def _build_circuit_breaker(self, provided):
        """Return the breaker this backend reports to.

        The default is the process-wide one, keyed by service: Django builds a
        manager -- and so a backend -- per model, but whether the catalog
        service is answering is a fact about the service, not about the model
        asking. Ten models pointing at one host have to trip together.
        """
        if provided is not None:
            return provided
        if not self._get_config_value('REMOTE_MODEL_CIRCUIT_BREAKER',
                                      default=True):
            return NullCircuitBreaker()
        return get_shared_breaker(
            failure_threshold=self._get_config_value(
                'REMOTE_MODEL_CIRCUIT_FAILURE_THRESHOLD', default=5),
            reset_timeout=self._get_config_value(
                'REMOTE_MODEL_CIRCUIT_RESET_TIMEOUT', default=30.0),
        )

    def _build_tls_config(self):
        """The TLS posture, resolved from settings.

        Certificate material is a property of the deployment, not of a model,
        so it is not among the per-model overrides. A caller who needs a
        different posture per backend passes ``tls=TLSConfig(...)``.
        """
        return TLSConfig(
            client_cert=self._get_config_value('REMOTE_MODEL_TLS_CLIENT_CERT'),
            client_key=self._get_config_value('REMOTE_MODEL_TLS_CLIENT_KEY'),
            ca_bundle=self._get_config_value('REMOTE_MODEL_TLS_CA_BUNDLE'),
            verify=self._get_config_value('REMOTE_MODEL_TLS_VERIFY',
                                          default=True),
            spiffe_trust_domain=self._get_config_value(
                'REMOTE_MODEL_SPIFFE_TRUST_DOMAIN'),
            spiffe_allowed_ids=self._get_config_value(
                'REMOTE_MODEL_SPIFFE_ALLOWED_IDS'),
            profile=self.security_profile,
        )

    def _build_signer(self):
        """The HMAC signer, when a signing key is configured.

        Read raw: a secret reference goes to the signer as a reference, so a
        rotated key reaches the next request. Resolving it here would freeze
        the value for the life of the backend.
        """
        get_raw = getattr(self.config, 'get_raw', self.config.get_value)
        secret = get_raw('REMOTE_MODEL_SIGNING_KEY')
        if not secret:
            return None
        return RequestSigner(
            secret,
            key_id=self._get_config_value('REMOTE_MODEL_SIGNING_KEY_ID'))

    def _setup_backend(self, **kwargs):
        """Inicializa la sesión HTTP y la autenticación."""

        if not self.base_url:
            raise ConfigurationError(
                "HttpBackend requires a base_url (via settings or __init__).")

        self._check_identity_requirement()
        self._session = requests.Session()
        self._configure_auth()

    def _check_identity_requirement(self):
        """Refuse anonymous traffic where the profile demands an identity.

        On a private network the transport is trusted to the mesh, so the
        caller's identity is the only thing left distinguishing a legitimate
        request from anything else that reached the pod network.

        A client certificate satisfies this, and does it better than a header:
        it proves possession of a private key that never leaves the process,
        where a bearer token only proves that someone once obtained it.
        """
        if not self.security_profile.require_identity:
            return
        if self.auth_method and self.auth_method != 'none':
            return
        if self.tls.presents_identity:
            return

        raise SecurityError(
            f"Security profile '{self.security_profile.name}' requires an "
            f"authenticated identity, but REMOTE_MODEL_AUTH_METHOD is 'none' "
            f"and no client certificate is configured. Private-network "
            f"traffic carries no transport identity, so the request must "
            f"carry one. Configure an auth method, set "
            f"REMOTE_MODEL_TLS_CLIENT_CERT for mTLS, or use the 'dev' profile "
            f"for local development."
        )

    def _configure_auth(self):
        """Método para aplicar la autenticación basada en self.auth_method."""

        from .auth import get_auth_method
        self.auth = get_auth_method(self.auth_method, settings=self.config,
                                    **self.auth_config)
        self.session = self.auth.get_session() or requests.Session()
        if not self.trust_env_proxies and hasattr(self.session, 'trust_env'):
            # Also stops `requests` reading .netrc and the CA variables. The
            # CA is handled by `_trust_store`, which reads the environment
            # itself; .netrc is no way to authenticate one service to another.
            self.session.trust_env = False
        if self.pin_address:
            # Connections made through this session dial the address the
            # validator approved, instead of resolving the name a second time
            # and trusting whatever comes back.
            install_pinning(self.session)
        self._apply_tls(self.session)
        if self.signer is not None:
            # `session.auth` and not a header, because the signature covers
            # the query string and the body -- neither of which is final
            # until `requests` has prepared the request.
            self.session.auth = self.signer
        self._setup_session_headers()

    def _apply_tls(self, session):
        """Put the client certificate and the trust store on the session."""
        if not hasattr(session, 'mount'):
            return
        if self.tls.requests_cert is not None:
            session.cert = self.tls.requests_cert
        session.verify = self.tls.requests_verify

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
            params = self._build_query_params(filters, limit, offset, ordering)
        except MatchesNothing:
            return {'results': [], 'count': 0}

        try:
            url = self._build_url(model)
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
        base_url = model.get_remote_base_url() or self.base_url
        url = (rest.collection_url(base_url, endpoint) if resource_id is None
               else rest.item_url(base_url, endpoint, resource_id))

        # Validate URL against security policies
        self._url_validator.validate(url)

        return url

    def _extract_list_data(self, data):
        """``(items, total)`` from a list response. See :func:`rest.page`."""
        return rest.page(data)

    def _build_query_params(self, filters=None, limit=None, offset=None, ordering=None):
        """The query string of a list. See :func:`rest.list_params`."""
        return rest.list_params(filters, limit, offset, ordering)

    def _validate_model_config(self, model):
        """Ensure the model has a remote endpoint configured."""
        endpoint = model.get_remote_endpoint()
        if not endpoint:
            raise ConfigurationError(
                f"Model {model.__name__} must have remote_endpoint configured or return a value from get_remote_endpoint()"
            )

    # --- REQUEST & RESPONSE HANDLING ---

    @staticmethod
    def _error_excerpt(response):
        """Return a short, safe excerpt of an error body for a message.

        The whole body used to be interpolated into the exception message, and
        from there into logs and Sentry -- exactly the leak `sanitize_headers`
        works to prevent two modules away. The full payload is still reachable
        through `RemoteAPIError.response_data` for callers that need it.
        """
        text = response.text or ''
        if len(text) <= MAX_ERROR_BODY_CHARS:
            return text
        return f"{text[:MAX_ERROR_BODY_CHARS]}... [truncated, {len(text)} chars]"

    @staticmethod
    def _error_payload(response):
        """Parsed JSON body when it parses, else the raw text -- redacted.

        A DRF validation error is a dict of field -> messages; keeping it
        structured is what lets a caller act on it. Values under
        sensitive-looking keys are masked on the way out, because this ends up
        in logs.
        """
        try:
            return redact_structure(response.json())
        except Exception:
            return response.text

    @staticmethod
    def _retry_after_seconds(response):
        """The server's own `Retry-After`, in seconds, when it sent one.

        Only the delta-seconds form is read; an HTTP-date needs clock
        agreement this library has no way to check.
        """
        raw = response.headers.get('retry-after')
        if not raw:
            return None
        try:
            return max(0.0, float(raw.strip()))
        except (TypeError, ValueError):
            return None

    def _api_error(self, response, operation):
        """Build the most specific exception for an error response."""
        status = response.status_code
        error_class = exception_for_status(status)
        message = (f"Error in {operation}: {status} - "
                   f"{self._error_excerpt(response)}")
        kwargs = {
            'status_code': status,
            'response_data': self._error_payload(response),
        }
        if error_class is RemoteRateLimited:
            kwargs['retry_after'] = self._retry_after_seconds(response)
        return error_class(message, **kwargs)

    def _handle_response(self, response, operation):
        """Handle HTTP response with proper error handling."""

        if response.status_code == 204:
            return True  # No Content, success

        # Use requests' built-in check for HTTP errors (4xx, 5xx)
        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError as e:
            raise self._api_error(response, operation) from e

        try:
            return response.json()
        except ValueError as e:
            # A body that is not JSON. ValueError rather than requests'
            # JSONDecodeError, which is one: so is the json module's, which
            # another transport raises.
            raise RemoteAPIError(
                message=f"JSON parsing error in {operation}: {e}",
                status_code=response.status_code,
                response_data=self._error_excerpt(response)
            ) from e
        except Exception as e:
            # Catch other potential errors
            raise RemoteAPIError(
                message=f"Response processing error in {operation}: {e}",
                status_code=response.status_code,
                response_data=self._error_excerpt(response)
            ) from e

    # --- SENDING ---

    def _request_with_retry(self, method, url, **kwargs):
        """One logical request: the policy, driven over this backend's session."""
        return drive(self._policy(method, url, **kwargs),
                     perform_blocking(self._send_pinned))

    def _send_pinned(self, effect):
        """Perform one :class:`~remote_framework.pipeline.Send`.

        Dialled at the addresses the policy approved for the host, with the
        peer's SPIFFE identity checked on the handshake, and the pool dropped
        first if the certificate on disk has been replaced.
        """
        self._drop_pool_if_rotated()
        kwargs = dict(effect.kwargs)
        kwargs.setdefault('verify', self._trust_store())
        self._refuse_unpinnable_proxy(kwargs.get('proxies'))
        with pinned_to(urlparse(effect.url).hostname, effect.approved), \
                peer_must_be(self.tls.spiffe_verifier):
            return self.session.request(effect.method, effect.url,
                                        timeout=effect.timeout, **kwargs)

    def _refuse_unpinnable_proxy(self, proxies):
        """Fail rather than send pinned-only traffic through an explicit proxy.

        Turning off ``trust_env`` keeps the environment's proxy out, but a
        proxy passed on purpose -- ``objects.raw(..., proxies=...)``, or set on
        a session a custom auth method supplies -- would still be used, and
        would carry the same bypass the profile exists to prevent.
        """
        if self.trust_env_proxies:
            return
        explicit = {**(getattr(self.session, 'proxies', None) or {}),
                    **(proxies or {})}
        if any(explicit.values()):
            raise ConfigurationError(
                f"A proxy is configured for this request "
                f"({', '.join(sorted(k for k, v in explicit.items() if v))}), "
                f"but security profile '{self.security_profile.name}' does not "
                f"send traffic through proxies: the proxy resolves the name "
                f"itself and connects wherever it likes, so the address this "
                f"process validated would not be the one reached. Remove the "
                f"proxy, or set REMOTE_MODEL_TRUST_ENV_PROXIES = True to accept "
                f"that.")

    def _trust_store(self):
        """What to verify the peer against, decided here and not by the environment.

        Left to `requests`, a ``REQUESTS_CA_BUNDLE`` in the environment replaces
        ``session.verify`` on every request -- including a private CA set with
        ``REMOTE_MODEL_TLS_CA_BUNDLE``. The configured trust store was silently
        not the one used: a server the private CA never vouched for was
        accepted on the word of whatever the environment bundle trusts. Passing
        a path per request is what stops `requests` from looking.

        Only with no bundle configured does the environment still count, read
        the way `requests` reads it: there it stands in for the system trust
        store, which is how a corporate CA is usually installed.
        """
        verify = self.tls.requests_verify
        if verify is True:
            return (os.environ.get('REQUESTS_CA_BUNDLE')
                    or os.environ.get('CURL_CA_BUNDLE') or True)
        return verify

    def _drop_pool_if_rotated(self):
        """Reopen connections when the certificate on disk has been replaced.

        A short-lived workload certificate is the point of SPIFFE, and the
        failure it causes without this is quiet: `requests` reads
        ``session.cert`` on every request, but the handshake happened once, so
        a pooled connection goes on presenting the certificate it was opened
        with until that one expires and every call starts failing -- with the
        files on disk perfectly fresh and nothing in the configuration
        changed.
        """
        if self._rotation is None or not self._rotation.rotated():
            return
        logger.info(
            "TLS material rotated; dropping pooled connections so the new "
            "certificate is presented.")
        self.session.close()
