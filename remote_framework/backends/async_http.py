"""The asynchronous HTTP backend: the same policy, driven over ``httpcore``.

The reason the policy is written as a generator: :class:`AsyncHttpBackend`
is the synchronous backend's configuration, binding and policy, with two things replaced -- the driver,
which awaits the policy's :class:`~remote_framework.pipeline.Send` and
:class:`~remote_framework.pipeline.Sleep` effects instead of blocking on them,
and the transport.

The transport is ``httpcore``, not ``requests`` and not ``httpx``. The policy
needs one thing from it, "send this", and ``httpcore``'s connection pool takes
a network backend of its own, publicly. That is what keeps the two controls
the synchronous transport enforces on ``urllib3``:

- **The address pin.** :class:`_PinnedNetworkBackend` dials the address the
  validator approved for the host, never a second lookup of the name; the name
  still goes to TLS for SNI and for the certificate check.
- **The peer's workload identity.** :class:`_VerifiedStream` checks the SPIFFE
  ID right after the handshake, before a byte of the request is written.

Neither degrades silently: the integration tests run both against real
sockets and real TLS handshakes.

Proxies are never used: there is no environment lookup at all, and a proxy
passed explicitly is refused, since a proxied connection cannot be pinned.
Needs the ``async`` extra (``httpcore[asyncio]``).
"""

from __future__ import annotations

import asyncio
import json
import ssl
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, NoReturn, cast
from urllib.parse import urlencode, urlsplit, urlunsplit

try:
    import httpcore
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.backends.async_http sends requests with httpcore, which "
        "is not installed. Install the async extra: "
        "pip install 'remote-framework[async]'") from error

from requests.utils import requote_uri

from ..binding import rest
from ..binding.rest import HEALTH_PATH
from ..codec import dumps
from ..codec import to_json as json_serializer
from ..exceptions import AsyncOnly, ConfigurationError, RemoteConnectionError
from ..pipeline import (  # noqa: F401 -- drive_async re-exported
    REMOTE_EXCEPTIONS,
    Sleep,
    TransportError,
    TransportTimeout,
    drive_async,
    idempotency_headers,
)
from ..transport import current_peer_verifier, current_pin, peer_must_be, pinned_to
from .http import (
    _COLLECTION,
    AsyncPages,
    HttpBackend,
    _acting,
    _batch_body,
    _batching,
    _errors_of,
    _kept,
    _keyed,
    _on_condition,
    _repeatable,
    logger,
)

if TYPE_CHECKING:
    from ..contract import ActionSpec, ErrorSpec
    from ..pipeline import Effect, Send
    from ..tls import RotationWatcher, TLSConfig

_REDIRECTS = (301, 302, 303, 307, 308)


# --- THE NETWORK: PINNED, AND VERIFIED ---------------------------------------


def _query_string(params: Mapping[str, Any]) -> str:
    """``params`` as requests encodes them: a list value is a repeated parameter."""
    return urlencode([(key, str(item)) for key, value in params.items()
                      for item in (value if isinstance(value, list) else [value])])

class _VerifiedStream(httpcore.AsyncNetworkStream):
    """A stream whose TLS handshake is followed by the workload identity check."""

    def __init__(self, stream: httpcore.AsyncNetworkStream) -> None:
        self._stream = stream

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return await self._stream.read(max_bytes, timeout=timeout)

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        await self._stream.write(buffer, timeout=timeout)

    async def aclose(self) -> None:
        await self._stream.aclose()

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)

    async def start_tls(self, ssl_context: ssl.SSLContext, server_hostname: str | None = None,
                        timeout: float | None = None) -> httpcore.AsyncNetworkStream:
        stream = await self._stream.start_tls(ssl_context, server_hostname=server_hostname,
                                              timeout=timeout)
        verifier = current_peer_verifier()
        if verifier is not None:
            try:
                verifier.verify(stream.get_extra_info('ssl_object'))
            except BaseException:
                # An unacceptable peer is never left holding an open socket,
                # and never sees the request.
                await stream.aclose()
                raise
        return _VerifiedStream(stream)


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Dial the address the validator approved for the host, not the host's name."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                          local_address: str | None = None,
                          socket_options: Iterable[Any] | None = None,
                          ) -> httpcore.AsyncNetworkStream:
        addresses = current_pin(host) or (host,)
        last_error: BaseException | None = None
        for address in addresses:
            # Each address cleared the same policy; trying the next keeps the
            # failover a multi-record name has, as the synchronous pin does.
            try:
                stream = await self._inner.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address,
                    socket_options=socket_options)
                return _VerifiedStream(stream)
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as error:
                last_error = error
        # Never None here: there is always at least one address to try.
        raise cast(BaseException, last_error)

    async def connect_unix_socket(self, path: str, timeout: float | None = None,
                                  socket_options: Iterable[Any] | None = None) -> NoReturn:
        raise httpcore.ConnectError('unix sockets are not part of this transport')

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


# --- THE RESPONSE THE POLICY READS -------------------------------------------

class AsyncResponse:
    """The part of a response the policy and the backend read."""

    def __init__(self, status: int, headers: Iterable[tuple[bytes, bytes]], content: bytes,
                 url: str) -> None:
        self.status_code = status
        self.headers = {name.decode('latin-1').lower(): value.decode('latin-1')
                        for name, value in headers}
        self.content = content
        self.url = url
        self.is_redirect = status in _REDIRECTS and 'location' in self.headers

    @property
    def text(self) -> str:
        return self.content.decode('utf-8', errors='replace')

    def json(self) -> Any:
        return json.loads(self.content.decode('utf-8'))


# --- THE TRANSPORT ------------------------------------------------------------

def _ssl_context(tls: TLSConfig) -> ssl.SSLContext:
    """The TLS posture of a :class:`~remote_framework.tls.TLSConfig`, as a context."""
    verify = tls.requests_verify
    if verify is False:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    elif isinstance(verify, str):
        context = ssl.create_default_context(cafile=None if _is_dir(verify) else verify,
                                             capath=verify if _is_dir(verify) else None)
    else:
        import certifi
        context = ssl.create_default_context(cafile=certifi.where())
    if tls.client_cert:
        context.load_cert_chain(tls.client_cert, tls.client_key)
    verifier = tls.spiffe_verifier
    if verifier is not None and verifier.replaces_hostname_check and verify is not False:
        # A workload certificate usually has no DNS SAN; the SPIFFE check in
        # _VerifiedStream replaces the hostname match, never just drops it.
        context.check_hostname = False
    return context


def _is_dir(path: str) -> bool:
    import os
    return os.path.isdir(path)


class HttpcoreTransport:
    """Performs each :class:`~remote_framework.pipeline.Send`, asynchronously."""

    def __init__(self, backend: AsyncHttpBackend) -> None:
        self.backend = backend
        self.rotation: RotationWatcher | None = backend.transport.rotation
        self._pool: httpcore.AsyncConnectionPool | None = None

    def _connection_pool(self) -> httpcore.AsyncConnectionPool:
        if self._pool is None:
            self._pool = httpcore.AsyncConnectionPool(
                ssl_context=_ssl_context(self.backend.tls),
                network_backend=_PinnedNetworkBackend())
        return self._pool

    async def _drop_pool_if_rotated(self) -> None:
        if self.rotation is not None and self.rotation.rotated() and self._pool is not None:
            logger.info('TLS material rotated; reopening connections so the new '
                        'certificate is presented.')
            pool, self._pool = self._pool, None
            await pool.aclose()

    async def send(self, effect: Send) -> AsyncResponse:
        if effect.kwargs.get('proxies'):
            raise ConfigurationError(
                'A proxy is configured for this request, and the asynchronous '
                'transport never uses one: the proxy would resolve the name itself, '
                'so the address this process validated would not be the one reached.')
        await self._drop_pool_if_rotated()
        url, body, headers = self._prepare(effect)
        target = urlsplit(url)
        timeout = effect.timeout
        extensions = {} if timeout is None else {'timeout': {
            'connect': timeout, 'read': timeout, 'write': timeout, 'pool': timeout}}
        try:
            with pinned_to(target.hostname, effect.approved), \
                    peer_must_be(self.backend.tls.spiffe_verifier):
                response = await self._connection_pool().request(
                    effect.method, url, headers=list(headers.items()), content=body,
                    extensions=extensions)
        except httpcore.TimeoutException as error:
            raise TransportTimeout(error) from error
        except (httpcore.NetworkError, httpcore.ProtocolError, httpcore.ConnectError,
                httpcore.UnsupportedProtocol, ssl.SSLError, OSError) as error:
            raise TransportError(error) from error
        return AsyncResponse(response.status, response.headers, response.content, url)

    def _prepare(self, effect: Send) -> tuple[str, bytes, dict[str, str]]:
        """URL with its query string, body bytes and headers, as requests would build them."""
        kwargs = effect.kwargs
        target = urlsplit(effect.url)
        params = kwargs.get('params') or {}
        query = _query_string(params) if params else target.query
        # Encoded as requests does it: a key with a space or an accent in it
        # is not a path httpcore can send.
        url = requote_uri(urlunsplit((target.scheme, target.netloc, target.path or '/',
                                      query, '')))
        headers = {**self.backend.session.headers, **(kwargs.get('headers') or {})}
        # requests asks for gzip and decompresses; httpcore does neither, so
        # an encoded answer would reach the JSON parser compressed.
        headers.pop('Accept-Encoding', None)
        headers.setdefault('Host', target.netloc)
        body = b''
        if kwargs.get('json') is not None:
            body = dumps(kwargs['json']).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        elif kwargs.get('data') is not None:
            body = kwargs['data'] if isinstance(kwargs['data'], bytes) \
                else str(kwargs['data']).encode('utf-8')
        if body:
            headers['Content-Length'] = str(len(body))
        signer = self.backend.signer
        if signer is not None:
            sent = urlsplit(url)
            path = sent.path + (f'?{sent.query}' if sent.query else '')
            headers.update(signer.headers_for(effect.method, path, body, headers))
        return url, body, {k: str(v) for k, v in headers.items()}

    async def aclose(self) -> None:
        if self._pool is not None:
            pool, self._pool = self._pool, None
            await pool.aclose()


# drive_async lives in pipeline.py, next to drive(): a gRPC backend awaits it too.


# --- THE BACKEND ---------------------------------------------------------------

class AsyncHttpBackend(AsyncPages, HttpBackend):
    """``HttpBackend``'s configuration and policy, awaited.

    Built exactly as the synchronous backend is -- settings, security
    profile, TLS, auth, signing, the circuit breaker -- and used through the
    ``a``-prefixed methods: ``alist``, ``aget``, ``acreate``, ``aupdate``,
    ``apatch``, ``adelete``, ``arequest``. Close it with :meth:`aclose`.

    The auth refresh of ``jwt`` and ``oauth2`` still makes its own blocking
    request inside the policy; with those methods, prefer the synchronous
    backend or a token source (``service_token``).
    """

    #: Read by the queryset, which says "iterate with async for" instead of
    #: calling the refused synchronous list().
    async_only = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.async_transport = HttpcoreTransport(self)

    async def _arequest_with_retry(self, method: str, url: str, **kwargs: Any) -> Any:
        async def perform(effect: Effect) -> Any:
            if isinstance(effect, Sleep):
                await asyncio.sleep(effect.seconds)
                return None
            return await self.async_transport.send(effect)
        return await drive_async(self._policy(method, url, **kwargs), perform)

    async def _call(self, operation: str, method: str, url: str,
                    errors: Sequence[ErrorSpec] = (), **kwargs: Any) -> Any:
        try:
            response = await self._arequest_with_retry(method, url, **kwargs)
            return self._handle_response(response, operation, errors)
        except REMOTE_EXCEPTIONS:
            raise
        except Exception as error:
            raise RemoteConnectionError(f'Unexpected error during {operation}: {error}')

    async def _aeach_page(self, model: type[Any], paging: rest.Paging,
                          filters: Mapping[str, Any] | None,
                          ordering: Sequence[str] | None,
                          **keep: Any) -> AsyncIterator[Sequence[Any]]:
        query = self._list_query(model, filters, ordering)
        if query is None:
            paging.total = 0
            return
        url = self._build_url(model)
        while not paging.done:
            yield self._read_page(paging, await self._call(
                f'LIST {model.__name__}', 'GET', url,
                params=rest.list_params(**paging.ask(), **query), **keep))

    async def aget(self, model: type[Any], remote_id: Any, fresh: bool = False) -> Any:
        data = await self._call(f'GET {model.__name__} {remote_id}', 'GET',
                                self._build_url(model, remote_id), **_kept(model, fresh))
        return model(**data)

    async def acreate(self, model: type[Any], data: Mapping[str, Any],
                      idempotency_key: str | None = None) -> Any:
        result = await self._call(f'CREATE {model.__name__}', 'POST', self._build_url(model),
                                  json=data, **_keyed(idempotency_key),
                                  errors=_errors_of(model, 'create'))
        return model(**result)

    async def aupdate(self, model: type[Any], remote_id: Any, data: Mapping[str, Any]) -> Any:
        result = await self._call(f'UPDATE {model.__name__} {remote_id}', 'PUT',
                                  self._build_url(model, remote_id), json=data,
                                  errors=_errors_of(model, 'update'))
        return model(**result)

    async def apatch(self, model: type[Any], remote_id: Any, data: Mapping[str, Any],
                     if_unchanged: str | None = None) -> Any:
        result = await self._call(f'PATCH {model.__name__} {remote_id}', 'PATCH',
                                  self._build_url(model, remote_id), json=data,
                                  errors=_errors_of(model, 'update'),
                                  **_on_condition(if_unchanged))
        return model(**result)

    async def adelete(self, model: type[Any], remote_id: Any) -> Any:
        return await self._call(f'DELETE {model.__name__} {remote_id}', 'DELETE',
                                self._build_url(model, remote_id),
                                  errors=_errors_of(model, 'delete'))

    async def aact(self, model: type[Any], remote_id: Any, action: ActionSpec,
                   params: Mapping[str, Any], idempotency_key: str | None = None) -> Any:
        """:meth:`HttpBackend.act`, awaited."""
        url = f'{self._build_url(model, _COLLECTION if action.on_collection else remote_id)}{action.name}/'
        headers = idempotency_headers(idempotency_key, action.idempotent)
        return await self._call(_acting(model, remote_id, action), 'POST', url,
                                json=json_serializer(params), headers=headers,
                                errors=_errors_of(model, action))

    async def abatch(self, model: type[Any], operation: str, items: Sequence[Any],
                     idempotency_key: str | None = None) -> Any:
        """:meth:`HttpBackend.batch`, awaited."""
        return await self._call(_batching(model, operation), 'POST',
                                self._batch_url(model, operation),
                                json=json_serializer(_batch_body(operation, items)),
                                headers=idempotency_headers(idempotency_key, _repeatable(
                                    model.resource, operation)),
                                errors=_errors_of(model, model.resource.batch_of(operation)))

    async def ahealth(self) -> Any:
        """:meth:`HttpBackend.health`, awaited."""
        return await self.arequest('GET', HEALTH_PATH.lstrip('/'))

    async def arequest(self, method: str, url: str, **kwargs: Any) -> Any:
        if not url.startswith(('http://', 'https://')):
            from urllib.parse import urljoin
            url = urljoin(f"{self.base_url.rstrip('/')}/", url.lstrip('/'))
        self._url_validator.precheck(url)
        return await self._call(f'RAW {method} {url}', method, url, **kwargs)

    async def aclose(self) -> None:
        await self.async_transport.aclose()


def _async_only(name: str) -> Callable[..., NoReturn]:
    def refuse(self: Any, *args: Any, **kwargs: Any) -> NoReturn:
        raise AsyncOnly(
            f'AsyncHttpBackend.{name}() is the synchronous method, inherited from '
            f'HttpBackend: it would block the event loop on a separate requests '
            f'session, outside the async transport (and, in a fake, reach the real '
            f'network). Await a{name}() instead, or use an HttpBackend.')
    refuse.__name__ = name
    return refuse


# Inherited, these ran: a generated client's update() or action on an async
# backend went out through `requests`, blocking the loop, and a fake's async
# client sent them to the network instead of to the fake.
for _name in ('list', 'get', 'create', 'update', 'patch', 'delete', 'request', 'act',
              'health', 'batch'):
    setattr(AsyncHttpBackend, _name, _async_only(_name))
del _name
