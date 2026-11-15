import logging
import os
import random
import time
from urllib.parse import urljoin, urlparse

import requests
from requests.exceptions import ConnectionError, JSONDecodeError, RequestException, Timeout

from remote_framework.backends.exceptions import ConfigurationError
from remote_framework.config import RemoteSettings

from ..codec import to_json as json_serializer
from ..context import context_headers
from ..deadlines import (
    DEADLINE_HEADER,
    DeadlineExceeded,
    clamp_timeout,
    current_deadline,
    remaining_time,
)
from ..exceptions import (
    InvalidFilter,
    RemoteAPIError,
    RemoteConnectionError,
    RemoteRateLimited,
    RemoteTimeout,
    SecurityError,
    exception_for_status,
)
from ..observability import (
    DURATION_METRIC,
    RETRY_METRIC,
    Span,
    get_instrumentation,
)
from ..querystring import MatchesNothing, encode_filters
from ..resilience import (
    CircuitOpen,
    NullCircuitBreaker,
    get_shared_breaker,
    service_key,
)
from ..security import DEFAULT_PROFILE, URLValidator, get_profile, redact_structure
from ..signing import RequestSigner
from ..tls import RotationWatcher, TLSConfig
from ..transport import install as install_pinning
from ..transport import peer_must_be, pinned_to
from .base import BaseBackend

logger = logging.getLogger('remote_framework.http')

REQUESTS_CONNECTION_EXCEPTIONS = (Timeout, ConnectionError, RequestException)
REMOTE_EXCEPTIONS = (RemoteConnectionError, RemoteAPIError, SecurityError,
                     CircuitOpen, DeadlineExceeded, InvalidFilter)

#: Failures that retrying cannot fix, and that must reach the caller intact.
NON_RETRYABLE_EXCEPTIONS = (SecurityError, ConfigurationError, CircuitOpen,
                            DeadlineExceeded)

#: A response at or above this status counts as the service failing, not as the
#: service correctly refusing. A 404 must never open a circuit.
SERVER_ERROR_STATUS = 500

#: Longest error-response excerpt copied into an exception message. Bodies end
#: up in logs and in Sentry, and can carry PII or secrets.
MAX_ERROR_BODY_CHARS = 500

#: Redirect statuses where the follow-up request must become a GET without a
#: body, matching what browsers and `requests` do.
_REDIRECT_TO_GET_STATUSES = (301, 302, 303)

#: Methods whose repetition is safe by definition. A network failure tells you
#: nothing about whether the server processed the request, so retrying anything
#: else risks acting twice -- a timeout after a POST was handled creates a
#: second resource.
IDEMPOTENT_METHODS = frozenset(
    {'GET', 'HEAD', 'OPTIONS', 'TRACE', 'PUT', 'DELETE'})

#: A caller who sets this header asserts the server deduplicates by it, which
#: makes a non-idempotent method safe to retry.
IDEMPOTENCY_KEY_HEADER = 'idempotency-key'


class HttpBackend(BaseBackend):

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
        """Encode filters the way the server's filter backend reads them.

        See :mod:`remote_framework.querystring` for what each rule prevents.
        """
        return encode_filters(filters)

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
        except JSONDecodeError as e:
            # Handle JSON parsing errors specifically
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

    # --- REDIRECTS ---

    def _ambient_headers(self, headers):
        """Add what the current request context contributes to ``headers``.

        Recomputed for every hop and every retry: the deadline value is what is
        left *now*, and a redirect chain can spend a meaningful part of it.
        Headers the caller passed explicitly win, since they were asked for.
        """
        ambient = context_headers(self.config)

        if self.propagate_trace:
            # Delegated to the sink: whoever mints span ids owns the header,
            # or the callee joins a trace tree the collector never saw.
            get_instrumentation().inject(ambient)

        active = current_deadline()
        if active is not None and self.propagate_deadline:
            ambient[self.deadline_header] = str(active.remaining_ms())

        if not ambient:
            return headers
        return {**ambient, **(headers or {})}

    def _send(self, method, url, **kwargs):
        """Send one request, following redirects only to validated destinations.

        `requests` follows redirects itself by default, and nothing revalidated
        where they led: a 302 to `http://169.254.169.254/` passed through every
        check the original URL had to clear. Redirects are disabled on the
        session and walked here instead, validating each hop.

        The socket timeout is the smaller of `self.timeout` and what is left of
        the deadline. Without that clamp the deadline would be advisory: a
        30-second timeout under a 2-second budget still holds the thread for 30.

        Each hop resolves its destination exactly once, and the connection is
        pinned to what that resolution returned. Validating a name and then
        letting the socket layer look it up again is a race an attacker who
        controls the name gets to win.
        """
        kwargs['allow_redirects'] = False
        kwargs['headers'] = self._ambient_headers(kwargs.get('headers'))
        self._drop_pool_if_rotated()
        response = self._send_pinned(
            method, url, self._url_validator.approve(url), **kwargs)

        for hop in range(self.max_redirects):
            location = response.headers.get('location')
            if not response.is_redirect or not location:
                return response

            target = urljoin(response.url, location)
            approved = self._url_validator.approve_redirect(
                target, from_url=response.url)
            logger.debug("Redirect %d: %s %s -> %s",
                         hop + 1, method, response.url, target)

            method, kwargs = self._redirect_request(response, method, kwargs)
            kwargs['headers'] = self._ambient_headers(kwargs.get('headers'))
            response = self._send_pinned(method, target, approved, **kwargs)

        if response.is_redirect:
            raise RemoteConnectionError(
                f"Exceeded {self.max_redirects} redirects starting at "
                f"{method} {url}."
            )
        return response

    def _send_pinned(self, method, url, approved, **kwargs):
        """One request, dialled at the addresses ``approved`` for its host."""
        kwargs.setdefault('verify', self._trust_store())
        self._refuse_unpinnable_proxy(kwargs.get('proxies'))
        with pinned_to(urlparse(url).hostname, approved),                 peer_must_be(self.tls.spiffe_verifier):
            return self.session.request(
                method, url,
                timeout=clamp_timeout(self.timeout, f"{method} {url}"),
                **kwargs)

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

    @staticmethod
    def _redirect_request(response, method, kwargs):
        """Adjust method and body for the next hop of a redirect."""
        if response.status_code in _REDIRECT_TO_GET_STATUSES and method != 'HEAD':
            # 303 mandates it; 301 and 302 do it by convention, and `requests`
            # behaves the same way.
            kwargs = {k: v for k, v in kwargs.items()
                      if k not in ('json', 'data', 'files')}
            return 'GET', kwargs
        return method, kwargs

    # --- RETRIES ---

    @staticmethod
    def is_retryable(method, headers=None):
        """Whether repeating ``method`` after a network failure is safe.

        A timeout says nothing about whether the server processed the request.
        Repeating a ``POST`` on that basis is how one order becomes two, so
        writes are not retried unless the caller supplies an
        ``Idempotency-Key``, which asserts the server deduplicates by it.
        """
        if method.upper() in IDEMPOTENT_METHODS:
            return True
        return any(key.lower() == IDEMPOTENCY_KEY_HEADER
                   for key in (headers or {}))

    def _retry_delay(self, attempt):
        """Full-jitter exponential backoff, in seconds.

        The delay is drawn uniformly from ``[0, base]`` rather than being the
        base itself: fixed backoff re-synchronises every client that failed
        together, which is a retry storm with extra steps.
        """
        base = min(self.retry_backoff * (2 ** attempt), self.retry_backoff_max)
        return random.uniform(0, base)

    def _request_with_retry(self, method, url, **kwargs):
        """Send a request through the circuit breaker, retrying if allowed.

        The gate is checked once per logical request, not once per attempt: the
        retry budget and the breaker measure different things, and letting
        retries multiply the failure count would trip the circuit N times
        faster than the configured threshold says.
        """
        service = service_key(url)
        instrumentation = get_instrumentation()

        # The span wraps the whole logical request, retries included: "how long
        # did this take to answer" is the question a caller has, and three
        # attempts of one request are one answer.
        with instrumentation.start_span(
                f'{method} {service}',
                {'http.request.method': method,
                 'server.address': service,
                 # Path only, never the query string: an API that takes a token
                 # as a query parameter would put it in the trace otherwise.
                 'url.path': urlparse(url).path},
        ) as span:
            started = time.monotonic()
            error_type = None
            try:
                return self._guarded_request(method, url, service, span,
                                             **kwargs)
            except BaseException as e:
                # The span learns this from `__exit__`, which runs *after* this
                # `finally`. Reading it off the span here would label every
                # failed request as a successful one.
                error_type = type(e).__name__
                raise
            finally:
                # `url.path` is deliberately dropped: a metric label is a time
                # series, and one per URL is how a metrics backend falls over.
                attributes = {k: v for k, v in span.attributes.items()
                              if k != 'url.path'}
                if error_type is not None:
                    attributes['error.type'] = error_type
                instrumentation.histogram(
                    DURATION_METRIC, time.monotonic() - started, attributes)

    def _guarded_request(self, method, url, service, span, **kwargs):
        """The breaker gate and the retry budget, with the span kept honest."""
        # The deadline is checked before the gate, not after: a request that is
        # already too late must not consume the breaker's single half-open
        # trial, which is the one chance a recovering service gets.
        active = current_deadline()
        if active is not None:
            active.check(f"{method} {url}")

        self.circuit_breaker.before_request(service)

        try:
            response = self._attempt_with_retries(method, url, span=span,
                                                  **kwargs)
        except RemoteConnectionError as e:
            # The transport failed. That is the service being unreachable,
            # which is exactly what the breaker exists to notice.
            self.circuit_breaker.record_failure(service, e)
            raise
        except BaseException:
            # Ran out of budget, refused a redirect, or hit a bug here. None of
            # that is evidence about the remote host, so it must not count as a
            # failure -- but the half-open trial still has to be given back, or
            # the circuit stays half-open forever with a trial that never lands.
            self.circuit_breaker.release(service)
            raise

        span.set_attribute('http.response.status_code', response.status_code)

        if response.status_code >= SERVER_ERROR_STATUS:
            # A 5xx is the service failing. A 4xx is the service working and
            # saying no, and must not count -- otherwise one client sending bad
            # input takes a healthy service offline for everybody.
            self.circuit_breaker.record_failure(
                service, f"HTTP {response.status_code}")
        else:
            self.circuit_breaker.record_success(service)

        return response

    def _attempt_with_retries(self, method, url, span=None, **kwargs):
        """Execute request with retries and authentication handling."""
        span = span if span is not None else Span('unrecorded')
        # Whether this request may be repeated is decided from the headers the
        # caller supplied, before auth adds any of its own: an `Idempotency-Key`
        # is the caller's assertion, and nothing here should be able to create
        # one by accident.
        # A network failure may or may not have reached the server, so only
        # safely repeatable requests get more than one attempt. A 401 is
        # different -- the server answered, and answered "no" -- so an auth
        # refresh is always worth one more try, whatever the method.
        network_attempts = (self.max_retries + 1
                            if self.is_retryable(method, kwargs.get('headers'))
                            else 1)
        auth_retries_left = self.max_retries

        attempt = 0
        while True:
            try:
                # 1. Pre-check auth expiry and refresh if needed
                if self.auth.is_expired():
                    logger.debug("Auth expired, refreshing before request.")
                    self.auth.refresh_auth()
                    self._setup_session_headers()  # Update headers in session

                # Applied on every attempt, not once before the loop. A
                # request-level header wins over a session one, so applying it
                # once meant that after a 401 the credential was refreshed and
                # then the *old* one was sent again -- making the whole
                # refresh-and-retry path do nothing but spend an attempt.
                self.auth.authenticate_request(kwargs)

                logger.debug("%s %s (attempt %d/%d)",
                             method, url, attempt + 1, network_attempts)

                response = self._send(method, url, **kwargs)

                logger.debug("%s %s -> %d", method, url, response.status_code)

                # 2. Post-check auth expiry (e.g., 401 response)
                if response.status_code == 401 and auth_retries_left > 0:
                    auth_retries_left -= 1
                    logger.warning(
                        "Received 401 on %s %s, refreshing auth.", method, url)
                    self.auth.refresh_auth()  # Attempt refresh
                    self._setup_session_headers()
                    continue  # Retry request, without consuming a network try

                return response

            except NON_RETRYABLE_EXCEPTIONS:
                # A refused destination stays refused. Retrying a security
                # decision only turns one blocked request into N, and wrapping
                # it in RemoteConnectionError hides why it was refused.
                raise

            except REQUESTS_CONNECTION_EXCEPTIONS as e:
                attempt += 1
                span.set_attribute('http.request.resend_count', attempt)
                get_instrumentation().counter(RETRY_METRIC, 1, {
                    'http.request.method': method,
                    'server.address': service_key(url),
                    'error.type': type(e).__name__,
                })
                logger.warning(
                    "Network error on %s %s (attempt %d/%d): %s",
                    method, url, attempt, network_attempts, e
                )
                # A timeout gets its own type: unlike a refused connection, it
                # leaves open the possibility that the server did the work and
                # only lost the race to answer.
                error_class = (RemoteTimeout if isinstance(e, Timeout)
                               else RemoteConnectionError)
                if attempt >= network_attempts:
                    raise error_class(self._exhausted_message(
                        method, url, network_attempts, e,
                        retryable=self.is_retryable(method, kwargs.get('headers')))
                    ) from e
                if not self._sleep_before_retry(attempt):
                    raise error_class(
                        self._out_of_budget_message(method, url, attempt, e)
                    ) from e

            except Exception as e:
                attempt += 1
                if attempt >= network_attempts:
                    raise RemoteConnectionError(
                        f"Unexpected error during request to {method} {url}: {e}"
                    ) from e
                if not self._sleep_before_retry(attempt):
                    raise RemoteConnectionError(
                        self._out_of_budget_message(method, url, attempt, e)
                    ) from e

    def _sleep_before_retry(self, attempt):
        """Back off before the next attempt.

        Returns ``False`` when the deadline leaves no room for one -- sleeping
        out the remainder of a budget only to fail is worse than failing now,
        because the caller could have been doing something else.
        """
        delay = self._retry_delay(attempt)
        remaining = remaining_time()
        if remaining is not None and remaining <= delay:
            return False
        logger.debug("Backing off %.3fs before retry %d", delay, attempt + 1)
        time.sleep(delay)
        return True

    @staticmethod
    def _out_of_budget_message(method, url, attempts, error):
        """Why the retries stopped early. The transport error is still the type.

        Not a `DeadlineExceeded`: something *was* sent, so whether the server
        acted on it is unknown, and that ambiguity is what the connection-error
        family means. `DeadlineExceeded` promises the opposite.
        """
        return (f"Network error on {method} {url} after {attempts} "
                f"attempt(s): {error}. Not retried again: the deadline leaves "
                f"less time than the backoff would take.")

    def _exhausted_message(self, method, url, attempts, error, retryable=False):
        if attempts == 1 and retryable:
            # One attempt because retries are off, not because of the method.
            # Telling someone their GET "is not idempotent" sends them looking
            # for a problem in the wrong place.
            return (f"Network error on {method} {url}: {error}. Not retried: "
                    f"REMOTE_MODEL_MAX_RETRIES is 0.")
        if attempts == 1:
            return (
                f"Network error on {method} {url}: {error}. Not retried: "
                f"{method} is not idempotent, and a network failure does not "
                f"say whether the server processed it. Send an "
                f"'Idempotency-Key' header to make this request retryable."
            )
        return (f"Network error after {attempts} attempts for "
                f"{method} {url}: {error}")
