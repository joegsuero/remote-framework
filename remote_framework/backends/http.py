"""The HTTP backend: the REST binding, the request policy, and ``requests``.

What used to be one class doing three jobs is now three pieces:
where an operation goes and how its query travels is
:mod:`remote_framework.binding.rest`; when to retry, back off, cut the circuit
or give up is :mod:`remote_framework.pipeline`; this module builds the backend
from its configuration, maps the CRUD operations onto the binding, and sends
the requests the policy asks for through a ``requests`` session with the
address pinned and the peer verified.
"""

from __future__ import annotations

import builtins
import logging
import threading
import warnings
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

import requests

from remote_framework.backends.exceptions import ConfigurationError

from .. import __version__
from ..binding import rest
from ..binding.rest import HEALTH_PATH
from ..codec import to_json as json_serializer
from ..context import TENANT_HEADER, USER_HEADER
from ..deadlines import DEADLINE_HEADER
from ..exceptions import (
    RemoteAPIError,
    RemoteConnectionError,
    RemoteRateLimited,
    RemoteUnavailable,
    SecurityError,
    exception_for_status,
)
from ..pipeline import (  # noqa: F401 -- re-exported: imported from here before the split
    IDEMPOTENCY_KEY_HEADER,
    IDEMPOTENT_METHODS,
    NON_RETRYABLE_EXCEPTIONS,
    REMOTE_EXCEPTIONS,
    SERVER_ERROR_STATUS,
    RequestPolicy,
    drive,
    idempotency_headers,
    perform_blocking,
)
from ..querystring import MatchesNothing
from ..read_cache import DEFAULT_SIZE, Keep, ReadCache
from ..resilience import NullCircuitBreaker, get_shared_breaker
from ..security import DEFAULT_PROFILE, URLValidator, get_profile, redact_structure
from ..signing import RequestSigner
from ..tls import RotationWatcher, TLSConfig
from ..transport import install as install_pinning
from ..wire import UNCHANGED_HEADER
from .auth.base import raw_setting
from .base import BaseBackend
from .http_transport import REQUESTS_CONNECTION_EXCEPTIONS, RequestsTransport  # noqa: F401

if TYPE_CHECKING:
    from ..contract import ActionSpec, ErrorSpec, ResourceSpec
    from ..resilience import CircuitBreaker
    from .base import SettingsReader
    from .http_transport import Transport

logger = logging.getLogger('remote_framework.http')

#: What :meth:`HttpBackend._build_url` takes in place of a key: no record, the list.
_COLLECTION = object()

#: Longest error-response excerpt copied into an exception message. Bodies end
#: up in logs and in Sentry, and can carry PII or secrets.
MAX_ERROR_BODY_CHARS = 500


_DEPRECATIONS_SEEN: set[str] = set()
_DEPRECATIONS_LOCK = threading.Lock()


def _warn_if_deprecated(response: Any) -> None:
    """Say once per process and host that a service answers as deprecated.

    The server's ``Deprecation`` header is the one way a client in production
    learns that the version it calls is going away; read and dropped, it
    would first be noticed the day ``Sunset`` arrives.
    """
    headers = getattr(response, 'headers', None) or {}
    if not headers.get('deprecation'):
        return
    # Host and port, never the netloc: a URL's userinfo would be logged.
    parts = urlsplit(str(getattr(response, 'url', '')))
    host = (parts.hostname or '') + (f':{parts.port}' if parts.port else '')
    with _DEPRECATIONS_LOCK:
        if host in _DEPRECATIONS_SEEN:
            return
        _DEPRECATIONS_SEEN.add(host)
    sunset = headers.get('sunset')
    message = (f'{host} answers as a deprecated version of its contract'
               + (f', and may stop answering after {sunset}' if sunset else '')
               + '. Move to its successor; the exported contract says which.')
    logger.warning(message)
    warnings.warn(message, DeprecationWarning, stacklevel=3)



def _keyed(idempotency_key: str | None) -> dict[str, dict[str, str]]:
    """``headers=`` for a write the caller keyed, or nothing: a request
    without the header is the same request it always was."""
    return {} if idempotency_key is None else {'headers': idempotency_headers(idempotency_key)}


def _on_condition(if_unchanged: str | None) -> dict[str, dict[str, str]]:
    """``headers=`` for an update on a condition, or nothing."""
    return {} if if_unchanged is None else {'headers': {UNCHANGED_HEADER: if_unchanged}}


def _errors_of(model: type[Any], operation: str | ActionSpec) -> tuple[ErrorSpec, ...]:
    """The business errors the contract of ``model`` lists for ``operation``; none
    for a model written by hand, which has no contract."""
    resource: ResourceSpec | None = getattr(model, 'resource', None)
    return () if resource is None else resource.errors_for(operation)


def _kept(model: type[Any], fresh: bool) -> dict[str, Any]:
    """``keep=`` for a read of ``model``, if its contract says how long one is good."""
    seconds = getattr(getattr(model, 'resource', None), 'cache', None)
    return {} if seconds is None else {'keep': Keep(seconds, fresh)}


def _acting(model: type[Any], remote_id: Any, action: ActionSpec) -> str:
    """How an action is named in the message of an error."""
    return f'{model.__name__}.{action.name}' + ('' if action.on_collection else f' {remote_id}')


def _batch_body(operation: str, items: Sequence[Any]) -> dict[str, Any]:
    return {'keys' if operation == 'delete' else 'records': list(items)}


def _repeatable(resource: ResourceSpec, operation: str) -> bool:
    """Whether a batch of ``operation`` is sent under a key of its own, to be retried."""
    what = resource.batch_of(operation)
    return not isinstance(what, str) and what.idempotent


def _batching(model: type[Any], operation: str) -> str:
    return f'{operation.upper()} several {model.__name__}'


class AsyncPages:
    """``alist`` and ``apages`` over a backend's own ``_aeach_page``."""

    def _aeach_page(self, model: type[Any], paging: rest.Paging,
                    filters: Mapping[str, Any] | None,
                    ordering: Sequence[str] | None,
                    **keep: Any) -> AsyncIterator[Sequence[Any]]:
        raise NotImplementedError  # pragma: no cover - each backend's

    async def alist(self, model: type[Any], filters: Mapping[str, Any] | None = None,
                    limit: int | None = None, offset: int | None = None,
                    ordering: Sequence[str] | None = None,
                    fresh: bool = False) -> dict[str, Any]:
        """:meth:`HttpBackend.list`, following pages the same way."""
        paging = rest.Paging(limit, offset)
        items = [item async for page in self._aeach_page(model, paging, filters, ordering,
                                                         **_kept(model, fresh))
                 for item in page]
        return {'results': items, 'count': paging.total}

    def apages(self, model: type[Any], filters: Mapping[str, Any] | None = None,
               limit: int | None = None, offset: int | None = None,
               ordering: Sequence[str] | None = None,
               size: int | None = None) -> AsyncIterator[Sequence[Any]]:
        """:meth:`HttpBackend.pages`, awaited."""
        return self._aeach_page(model, rest.Paging(limit, offset, size), filters, ordering)


class HttpBackend(RequestPolicy, BaseBackend):

    def __init__(self, base_url: str | None = None, auth_method: str | None = None,
                 auth_config: Mapping[str, Any] | None = None, timeout: float | None = None,
                 max_retries: int | None = None, config: SettingsReader | None = None,
                 circuit_breaker: CircuitBreaker | NullCircuitBreaker | None = None,
                 tls: TLSConfig | None = None, signer: RequestSigner | None = None,
                 **kwargs: Any) -> None:

        super().__init__(
            config=config,
            timeout=timeout,
            max_retries=max_retries,
            **kwargs
        )

        self.base_url: str = self._get_config_value(
            'REMOTE_MODEL_BASE_URL', base_url, default='')
        self.auth_method: str = self._get_config_value(
            'REMOTE_MODEL_AUTH_METHOD', auth_method, default='none')
        # As written: a secret reference in it stays one, so the auth method
        # resolves it per request and a rotated credential needs no restart.
        self.auth_config: Mapping[str, Any] = (auth_config if auth_config is not None
                            else raw_setting(self.config, 'REMOTE_MODEL_AUTH_CONFIG', {}))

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
        self.trust_env_proxies: bool = (self.security_profile.trust_env_proxies
                                  if explicit is None else bool(explicit))
        self.circuit_breaker: CircuitBreaker | NullCircuitBreaker = (
            self._build_circuit_breaker(circuit_breaker))
        self.tls: TLSConfig = tls if tls is not None else self._build_tls_config()
        self.signer: RequestSigner | None = (
            signer if signer is not None else self._build_signer())
        size = int(self._get_config_value('REMOTE_MODEL_READ_CACHE_SIZE',
                                          default=DEFAULT_SIZE) or 0)
        self.read_cache = ReadCache(size) if size > 0 else None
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

    def _build_circuit_breaker(
            self, provided: CircuitBreaker | NullCircuitBreaker | None,
    ) -> CircuitBreaker | NullCircuitBreaker:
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

    def _build_tls_config(self) -> TLSConfig:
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

    def _build_signer(self) -> RequestSigner | None:
        """The HMAC signer, when a signing key is configured.

        Read raw: a secret reference goes to the signer as a reference, so a
        rotated key reaches the next request. Resolving it here would freeze
        the value for the life of the backend.
        """
        get_raw = getattr(self.config, 'get_raw', self.config.get_value)
        secret = get_raw('REMOTE_MODEL_SIGNING_KEY')
        if not secret:
            return None
        # The identity headers under the names this service sends them by,
        # so the signature vouches for what actually goes out.
        identity = (self._get_config_value('REMOTE_MODEL_USER_HEADER') or USER_HEADER,
                    self._get_config_value('REMOTE_MODEL_TENANT_HEADER') or TENANT_HEADER)
        return RequestSigner(
            secret,
            key_id=self._get_config_value('REMOTE_MODEL_SIGNING_KEY_ID'),
            identity_headers=identity)

    def _setup_backend(self, **kwargs: Any) -> None:
        """Set up the HTTP session and the authentication."""

        if not self.base_url:
            raise ConfigurationError(
                "HttpBackend requires a base_url (via settings or __init__).")

        self._check_identity_requirement()
        self._session = requests.Session()
        self._configure_auth()

    def _check_identity_requirement(self) -> None:
        """Refuse anonymous traffic where the profile demands an identity.

        On a private network the transport is trusted to the mesh, so the
        caller's identity is the only thing left distinguishing a legitimate
        request from anything else that reached the pod network.

        A client certificate satisfies this, and does it better than a header:
        it proves possession of a private key that never leaves the process,
        where a bearer token only proves that someone once obtained it.

        So does request signing, for the same reason: the signature names its
        key and proves possession of it on this request, with this method,
        path and body, once (the nonce). It is what `serving.signed()` accepts
        on the other side, so refusing it here forced a signed service to add
        a bearer token -- the weaker credential -- just to start.
        """
        if not self.security_profile.require_identity:
            return
        if self.auth_method and self.auth_method != 'none':
            return
        if self.tls.presents_identity:
            return
        if self.signer is not None:
            return

        raise SecurityError(
            f"Security profile '{self.security_profile.name}' requires an "
            f"authenticated identity, but REMOTE_MODEL_AUTH_METHOD is 'none', "
            f"no client certificate is configured and requests are not "
            f"signed. Private-network "
            f"traffic carries no transport identity, so the request must "
            f"carry one. Configure an auth method, set "
            f"REMOTE_MODEL_TLS_CLIENT_CERT for mTLS, set "
            f"REMOTE_MODEL_SIGNING_KEY to sign requests, or use the 'dev' profile "
            f"for local development."
        )

    def _configure_auth(self) -> None:
        """Apply the authentication that ``self.auth_method`` names."""

        from .auth import get_auth_method
        self.auth = get_auth_method(self.auth_method, settings=self.config,
                                    **self.auth_config)
        self.session: Any = self.auth.get_session() or requests.Session()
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
        self.transport: Transport = RequestsTransport(
            self.session, self.tls,
            trust_env_proxies=self.trust_env_proxies,
            profile_name=self.security_profile.name,
            rotation=self.__dict__.pop('_rotation_before_transport', None))

    def _apply_tls(self, session: Any) -> None:
        """Put the client certificate and the trust store on the session."""
        if not hasattr(session, 'mount'):
            return
        if self.tls.requests_cert is not None:
            session.cert = self.tls.requests_cert
        session.verify = self.tls.requests_verify

    def _setup_session_headers(self) -> None:
        """Configure default session headers"""
        default_headers = {
            'Content-Type': 'application/json',
            'User-Agent': f'remote-framework/{__version__}'
        }

        # Merge authentication headers
        default_headers.update(self.auth.get_headers())
        self.session.headers.update(default_headers)

    # --- CORE CRUD OPERATIONS ---

    def list(self, model: type[Any], filters: Mapping[str, Any] | None = None,
             limit: int | None = None, offset: int | None = None,
             ordering: Sequence[str] | None = None,
             fresh: bool = False) -> dict[str, Any]:
        """List resources, following the server's pages until the answer is whole.

        A server that pages (the generated one always does) answers at most a
        page per request and says there is more with ``next``. Taking the
        first page for the whole answer would truncate silently, so pages are
        fetched until ``limit`` is reached, the server says there is no more,
        or ``count`` rows have been seen.

        ``next`` is read as a signal, never followed as a URL: the next page is
        asked for with this request's own parameters and the ``next_cursor`` of
        the last, or a larger offset if it had none. A
        URL the server chose could point anywhere -- at an internal host the
        validator would only see after the fact -- and following it would
        hand a compromised service a way to make this one fetch for it.

        A resource with ``cache=`` in its contract is answered from what was
        read, page by page, unless ``fresh``.
        """
        paging = rest.Paging(limit, offset)
        items = [item for page in self._each_page(model, paging, filters, ordering,
                                                  **_kept(model, fresh))
                 for item in page]
        return {'results': items, 'count': paging.total}

    def pages(self, model: type[Any], filters: Mapping[str, Any] | None = None,
              limit: int | None = None, offset: int | None = None,
              ordering: Sequence[str] | None = None,
              size: int | None = None) -> Iterator[Sequence[Any]]:
        """The rows of :meth:`list`, a page at a time as each is asked for.

        Never kept: it is for a list too long to hold.
        """
        return self._each_page(model, rest.Paging(limit, offset, size), filters, ordering)

    def _each_page(self, model: type[Any], paging: rest.Paging,
                   filters: Mapping[str, Any] | None,
                   ordering: Sequence[str] | None, **keep: Any) -> Iterator[Sequence[Any]]:
        try:
            query = self._list_query(model, filters, ordering)
            if query is None:
                paging.total = 0
                return
            url = self._build_url(model)
            while not paging.done:
                response = self._request_with_retry(
                    'GET', url, params=rest.list_params(**paging.ask(), **query), **keep)
                page = self._read_page(paging, self._handle_response(
                    response, f"LIST {model.__name__}"))
                yield page
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during list operation: {e}")

    def _list_query(self, model: type[Any], filters: Mapping[str, Any] | None,
                    ordering: Sequence[str] | None) -> dict[str, Any] | None:
        """What every page of a list is asked for with; ``None`` if nothing can match."""
        # A model generated from a contract talks to a server that reads a
        # repeated `in`; a hand-written one may not.
        repeat = getattr(model, 'resource', None) is not None
        try:
            rest.list_params(filters, repeat=repeat)
        except MatchesNothing:
            return None
        return {'filters': filters, 'ordering': ordering, 'repeat': repeat}

    def _read_page(self, paging: rest.Paging, data: Any) -> Sequence[Any]:
        items, total = self._extract_list_data(data)
        envelope = data if isinstance(data, dict) else {}
        return paging.take(items, total, bool(envelope.get('next')),
                           envelope.get('next_cursor'))

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        """Execute a raw request to a specific URL."""
        # Prepend base_url if it's a relative path
        if not url.startswith(('http://', 'https://')):
            url = urljoin(f"{self.base_url.rstrip('/')}/", url.lstrip('/'))

        # Validate URL security
        self._url_validator.precheck(url)

        response = self._request_with_retry(method, url, **kwargs)
        return self._handle_response(response, f"RAW {method} {url}")

    def act(self, model: type[Any], remote_id: Any, action: ActionSpec,
            params: Mapping[str, Any], idempotency_key: str | None = None) -> Any:
        """Run ``action`` (an ``ActionSpec``) on record ``remote_id``: its JSON answer.

        The binding of an action lives here and not in the generated client,
        so a backend on another transport implements this one method instead
        of pretending to have URLs. An idempotent action carries an
        ``Idempotency-Key``, one per call and the same across its retries:
        it is what lets the policy retry a POST. Any action takes
        the caller's own ``idempotency_key``, and is then retried as safely:
        the server answers a repeat without running it again.
        """
        url = f'{self._build_url(model, _COLLECTION if action.on_collection else remote_id)}{action.name}/'
        headers = idempotency_headers(idempotency_key, action.idempotent)
        response = self._request_with_retry('POST', url, json=json_serializer(params),
                                            headers=headers)
        return self._handle_response(response, _acting(model, remote_id, action),
                                     _errors_of(model, action))

    def health(self) -> Any:
        """The service's ``GET /_health`` answer, under the base URL."""
        return self.request('GET', HEALTH_PATH.lstrip('/'))

    def get(self, model: type[Any], remote_id: Any, fresh: bool = False) -> Any:
        """Retrieve specific resource by ID; what was read of it before, unless
        ``fresh``, for as long as its contract's ``cache=`` says."""
        try:
            url = self._build_url(model, remote_id)
            response = self._request_with_retry('GET', url, **_kept(model, fresh))
            data = self._handle_response(
                response, f"GET {model.__name__} {remote_id}")
            return model(**data)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during get operation: {e}")

    def create(self, model: type[Any], data: Mapping[str, Any],
               idempotency_key: str | None = None) -> Any:
        """Create new resource (POST); with ``idempotency_key``, retried safely."""
        try:
            url = self._build_url(model)
            serialized_data = json_serializer(data)
            response = self._request_with_retry(
                'POST', url, json=serialized_data, **_keyed(idempotency_key))
            result = self._handle_response(
                response, f"CREATE {model.__name__}",
                _errors_of(model, 'create'))
            return model(**result)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during create operation: {e}")

    def update(self, model: type[Any], remote_id: Any, data: Mapping[str, Any]) -> Any:
        """Full resource update (PUT)."""
        try:
            url = self._build_url(model, remote_id)
            serialized_data = json_serializer(data)
            response = self._request_with_retry(
                'PUT', url, json=serialized_data)
            result = self._handle_response(
                response, f"UPDATE {model.__name__} {remote_id}",
                _errors_of(model, 'update'))
            return model(**result)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during update operation: {e}")

    def patch(self, model: type[Any], remote_id: Any, data: Mapping[str, Any],
              if_unchanged: str | None = None) -> Any:
        """Partial resource update (PATCH). Overrides BaseBackend."""
        try:
            url = self._build_url(model, remote_id)
            serialized_data = json_serializer(data)
            response = self._request_with_retry(
                'PATCH', url, json=serialized_data, **_on_condition(if_unchanged))
            result = self._handle_response(
                response, f"PATCH {model.__name__} {remote_id}",
                _errors_of(model, 'update'))
            return model(**result)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during patch operation: {e}")

    def delete(self, model: type[Any], remote_id: Any, get_instance: bool = False) -> Any:
        """Delete resource."""
        try:
            url = self._build_url(model, remote_id)
            params = {'get_instance': True} if get_instance else {}
            response = self._request_with_retry('DELETE', url, params=params)
            result = self._handle_response(
                response, f"DELETE {model.__name__} {remote_id}",
                _errors_of(model, 'delete'))

            # Return model instance if data is returned, otherwise return result (True or None)
            if isinstance(result, dict):
                return model(**result)
            return result
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as e:
            raise RemoteConnectionError(
                f"Unexpected error during delete operation: {e}")

    def batch(self, model: type[Any], operation: str, items: Sequence[Any],
              idempotency_key: str | None = None) -> Any:
        """Create, update or delete ``items`` in one request, or run on each the
        action called ``operation``, all or none: the answer as it came,
        ``{'records': [...]}``, ``{'count': n}``, the ``{'answers': [...]}`` of
        an action that answers a message, or ``None``.

        ``items`` are the values of each record, or the action's parameters,
        with its key unless it is a create; or the keys to delete.
        """
        response = self._request_with_retry(
            'POST', self._batch_url(model, operation),
            json=json_serializer(_batch_body(operation, items)),
            headers=idempotency_headers(idempotency_key,
                                        _repeatable(model.resource, operation)))
        return self._handle_response(response, _batching(model, operation),
                                     _errors_of(model, model.resource.batch_of(operation)))

    def _batch_url(self, model: type[Any], operation: str) -> str:
        return f'{self._build_url(model)}_batch_{operation}/'

    # --- URL & PARAMETER BUILDING ---

    def _build_url(self, model: type[Any], resource_id: Any = _COLLECTION) -> str:
        """Build complete URL for endpoint with security validation."""
        self._validate_model_config(model)

        endpoint = model.get_remote_endpoint()
        base_url = model.get_remote_base_url() or self.base_url
        # Not None for the collection: None is what a record that was never
        # saved has for a key, and its URL is not the list's.
        url = (rest.collection_url(base_url, endpoint) if resource_id is _COLLECTION
               else rest.item_url(base_url, endpoint, resource_id))

        # Validate URL against security policies
        self._url_validator.precheck(url)

        return url

    def _extract_list_data(self, data: Any) -> tuple[builtins.list[Any], int | None]:
        """``(items, total)`` from a list response. See :func:`rest.page`."""
        return rest.page(data)

    def _validate_model_config(self, model: type[Any]) -> None:
        """Ensure the model has a remote endpoint configured."""
        endpoint = model.get_remote_endpoint()
        if not endpoint:
            raise ConfigurationError(
                f"Model {model.__name__} must have remote_endpoint configured or return a value from get_remote_endpoint()"
            )

    # --- REQUEST & RESPONSE HANDLING ---

    @staticmethod
    def _error_excerpt(response: Any) -> str:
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
    def _error_payload(response: Any) -> Any:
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

    def _api_error(self, response: Any, operation: str,
                   errors: Sequence[ErrorSpec] = ()) -> RemoteAPIError:
        """Build the most specific exception for an error response: one of the
        business errors the operation declares, else the one its status names."""
        status = response.status_code
        if errors:
            from ..client import business_error
            try:
                body = response.json()
            except ValueError:
                body = None
            declared = business_error(errors, status, body)
            if declared is not None:
                return declared
        error_class = exception_for_status(status)
        message = (f"Error in {operation}: {status} - "
                   f"{self._error_excerpt(response)}")
        kwargs: dict[str, Any] = {
            'status_code': status,
            'response_data': self._error_payload(response),
        }
        if issubclass(error_class, (RemoteRateLimited, RemoteUnavailable)):
            kwargs['retry_after'] = self._retry_after_seconds(response)
        return error_class(message, **kwargs)

    def _handle_response(self, response: Any, operation: str,
                         errors: Sequence[ErrorSpec] = ()) -> Any:
        """Handle HTTP response with proper error handling."""
        _warn_if_deprecated(response)

        if response.status_code == 204:
            return True  # No Content, success

        # Compared directly rather than with requests' raise_for_status(),
        # which is the only part of this method another transport's response
        # would lack.
        if 400 <= response.status_code < 600:
            raise self._api_error(response, operation, errors)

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

    def _request_with_retry(self, method: str, url: str, **kwargs: Any) -> Any:
        """One logical request: the policy, driven over this backend's transport."""
        return drive(self._policy(method, url, **kwargs),
                     perform_blocking(self.transport.send))

    @property
    def _rotation(self) -> RotationWatcher | None:
        """The certificate watcher, which the transport owns once it exists."""
        transport = self.__dict__.get('transport')
        if transport is not None:
            return transport.rotation
        return self.__dict__.get('_rotation_before_transport')

    @_rotation.setter
    def _rotation(self, watcher: RotationWatcher | None) -> None:
        transport = self.__dict__.get('transport')
        if transport is not None:
            transport.rotation = watcher
        else:
            self.__dict__['_rotation_before_transport'] = watcher
