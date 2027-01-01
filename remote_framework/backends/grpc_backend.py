"""The gRPC backend: the generated client over gRPC, through the same policy.

    REMOTE_SERVICES = {'inventory': {'url': 'grpcs://inventory:9002', ...}}
    inventory = client(Inventory)          # the scheme picks this backend

Everything that makes the HTTP backend safe is reused, not rewritten. It *is*
an ``HttpBackend`` -- the same settings, security profile, TLS material,
auth method, signer and circuit breaker -- whose transport sends a ``Send``
effect as one unary gRPC call. So the policy in ``pipeline.py`` (deadline
clamping, retries with jitter, the breaker, auth refresh, the span and the
metrics) is the one HTTP uses: gRPC's own retries are off,
so the two cannot multiply.

How a call maps onto the policy:

- The operation keeps its HTTP verb (``GET`` for a read, ``PUT``/``PATCH``,
  ``DELETE``, ``POST`` for a create or an action) because the verb is what the
  policy decides retries by; an idempotent action carries an
  ``Idempotency-Key``, as over HTTP. The URL is the method's
  (``https://inventory:9002/inventory.v1.Inventory/GetStock``), so
  the destination is validated, the address pinned and the breaker keyed as
  for any other request.
- The transport signs ``POST`` + that path + the message bytes, which is what
  the gRPC door verifies. Headers become metadata.
- Its answer looks like an HTTP response to the policy: 200 with the message
  bytes, or the gRPC code mapped back to the handler's status with the errors
  by field as a JSON body. ``UNAVAILABLE`` is a network failure (retried only
  if safe), ``DEADLINE_EXCEEDED`` a timeout.

Destination and transport security, each with its equivalent or a refusal:

- ``grpcs://`` is TLS with the configured CA bundle and client certificate
  (mTLS); ``grpc://`` is plaintext, which a profile requiring HTTPS refuses
  exactly as it refuses ``http://``.
- The channel dials the **address the validator approved**, with the name as
  the authority and as the name the server certificate must carry: no second
  resolution for DNS rebinding to win.
- The environment's proxy is ignored where the profile says so (``grpcio``
  reads ``HTTPS_PROXY`` on its own; through a proxy the address is not pinned).
- A SPIFFE identity required of the peer is checked on the handshake of every
  connection, as over HTTP. ``grpcio`` cannot do it, so those connections, and
  only those, do their TLS in :mod:`~remote_framework.backends.grpc_relay`.
- A certificate replaced on disk is presented without a restart: the channels
  are opened again, and the calls underway end on the ones they had.
- TLS verification turned off cannot be honoured: the backend refuses to build.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import threading
import time
import weakref
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, NoReturn, cast
from urllib.parse import SplitResult, urlsplit

try:
    import grpc
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.backends.grpc_backend calls services with grpcio, which is not "
        "installed. Install the grpc extra: pip install 'remote-framework[grpc]'"
    ) from error

from ..binding import rest
from ..binding.protobuf import binding
from ..contract import BATCHED, MessageSpec
from ..exceptions import ConfigurationError, RemoteAPIError, SecurityError
from ..openapi import filter_parameters
from ..pipeline import (
    REMOTE_EXCEPTIONS,
    Sleep,
    TransportError,
    TransportTimeout,
    drive_async,
    idempotency_headers,
)
from ..querystring import MatchesNothing, encode_filters, plain
from ..tls import RotationWatcher, client_context, read_material
from .grpc_relay import TlsRelay
from .grpc_url import http_equivalent, is_grpc_url
from .http import AsyncPages, HttpBackend, _kept, _on_condition, _repeatable

if TYPE_CHECKING:
    from ..contract import ActionSpec, FieldSpec, ResourceSpec, ServiceSpec
    from ..pipeline import Effect, Send

logger = logging.getLogger('remote_framework.grpc')

#: gRPC codes as the handler's statuses: what the policy and the error
#: mapping of the HTTP backend read.
STATUS_FOR_CODE = {
    grpc.StatusCode.INVALID_ARGUMENT: 400,
    grpc.StatusCode.FAILED_PRECONDITION: 400,
    grpc.StatusCode.OUT_OF_RANGE: 400,
    grpc.StatusCode.UNAUTHENTICATED: 401,
    grpc.StatusCode.PERMISSION_DENIED: 403,
    grpc.StatusCode.NOT_FOUND: 404,
    grpc.StatusCode.UNIMPLEMENTED: 405,
    grpc.StatusCode.ALREADY_EXISTS: 409,
    grpc.StatusCode.ABORTED: 409,
    grpc.StatusCode.RESOURCE_EXHAUSTED: 429,
    grpc.StatusCode.CANCELLED: 499,
    grpc.StatusCode.INTERNAL: 500,
    grpc.StatusCode.UNKNOWN: 500,
    grpc.StatusCode.DATA_LOSS: 500,
}

#: Seconds an address that failed is dialled last, doubled each time it fails
#: again: the first and the longest.
SET_ASIDE = (5.0, 60.0)
#: Seconds without a call after which the channel to an address is let go.
CHANNEL_IDLE = 600.0
#: Seconds a connection may leave calls unanswered before it is given up for
#: dead: what gRPC itself waits for the answer to a keepalive ping.
SILENCE = 20.0
#: Seconds between keepalive pings, sent only while a call waits. A server
#: closes the connection of a client that pings more often than it allows, and
#: every gRPC server allows one in five minutes unless told otherwise. The half
#: minute more is for a ping the network delivers early.
KEEPALIVE = 330.0

#: The codes a client of gRPC gives by itself, with nobody at the other end. After
#: an UNAVAILABLE it opens the connection again without being told.
_GRPC_S_OWN = (grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.UNAVAILABLE,
               grpc.StatusCode.CANCELLED)

#: Replaced by tests that do not want to wait.
_now = time.monotonic

ERRORS_METADATA = 'remote-errors'
ERROR_METADATA = 'remote-error'
RETRY_METADATA = 'retry-after'


class GrpcResponse:
    """A gRPC answer, shaped as the policy and the error mapping read a response."""

    is_redirect = False

    def __init__(self, status_code: int, content: bytes = b'',
                 headers: Mapping[str, Any] | None = None, url: str = '',
                 message: Any = None) -> None:
        self.status_code = status_code
        self.content = content
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.url = url
        self.message = message

    @property
    def text(self) -> str:
        return self.content.decode('utf-8', 'replace') if self.status_code >= 400 else ''

    def json(self) -> Any:
        return json.loads(self.content.decode('utf-8'))


class GrpcTransport:
    """Sends a ``Send`` effect as one unary call. One channel per pinned target.

    A name with several addresses is a service with several replicas, and the
    calls go round them. HTTP/2 keeps one connection open for ever, so a
    client that stayed with the first address that answered sent it everything,
    and a replica added later got nothing.
    """

    def __init__(self, backend: GrpcBackend) -> None:
        self.backend = backend
        #: Its own, since a watcher says once that the files changed.
        paths = backend.tls.material_paths()
        self.rotation: RotationWatcher | None = RotationWatcher(paths) if paths else None
        self._material: grpc.ChannelCredentials | None = None
        verifier = backend.tls.spiffe_verifier
        self._relay = TlsRelay(verifier, SILENCE) if verifier is not None else None
        # A grpc.Channel here, a grpc.aio.Channel in AsyncGrpcTransport.
        self._channels: dict[tuple[Any, ...], Any] = {}
        #: When each channel was last asked for.
        self._used: dict[tuple[Any, ...], float] = {}
        #: When each channel last brought an answer, and since when it has
        #: brought none to calls that gave up waiting. By the channel, since a
        #: call may end on one that has already been replaced.
        self._heard: weakref.WeakKeyDictionary[Any, float] = weakref.WeakKeyDictionary()
        self._silent: weakref.WeakKeyDictionary[Any, float] = weakref.WeakKeyDictionary()
        self._lock = threading.Lock()
        #: Calls made so far to each ``host:port``: whose turn it is.
        self._turns: dict[str, int] = {}
        #: The addresses that failed: until when they are dialled last, and
        #: for how long the next time. An address that refuses costs one
        #: failed attempt now and then, not one per call.
        self._aside: dict[tuple[str, str], tuple[float, float]] = {}

    # --- the channel ---

    def addresses(self, effect: Send) -> list[str]:
        """Every approved address, in the order to dial them for this call.

        Each call starts at the next one, and those that failed lately go
        last. Each cleared the same policy, so dialling the next is safe.
        Dialling only the first would drop the failover a name with several
        records has over HTTP -- a headless service with one pod gone, or
        `localhost` resolving to ::1 first for a server on 127.0.0.1.
        """
        parts = urlsplit(effect.url)
        # A validated URL always names a host. In one order, since a DNS
        # server shuffles its answers and the turns would not come round.
        addresses = sorted({str(a) for a in effect.approved}) or [cast(str, parts.hostname)]
        if len(addresses) == 1:
            return addresses
        now = _now()
        with self._lock:
            # From anywhere: a worker of each of forty processes starting at the
            # first would send its first call to one replica.
            turn = self._turns.get(parts.netloc)
            if turn is None:
                turn = random.randrange(len(addresses))
            self._turns[parts.netloc] = turn + 1
            aside = {address for address in addresses
                     if self._aside.get((parts.netloc, address), (0.0, 0.0))[0] > now}
        # The turn goes round those that work: round all of them, the one after
        # a failed address would get its calls as well as its own.
        ready = [address for address in addresses if address not in aside]
        failed = [address for address in addresses if address in aside]
        return [*_from(ready, turn), *_from(failed, turn)]

    def _answered(self, netloc: str, address: str) -> None:
        if (netloc, address) in self._aside:
            with self._lock:
                self._aside.pop((netloc, address), None)

    def _set_aside(self, netloc: str, address: str, error: grpc.RpcError) -> None:
        """Dial ``address`` last for a while, if ``error`` says it does not work.

        A timeout too: an address that drops packets never says anything else.
        One that was only slow gets its calls again in a few seconds.
        """
        if error.code() not in (grpc.StatusCode.UNAVAILABLE,
                                grpc.StatusCode.DEADLINE_EXCEEDED) \
                or _pairs(error.trailing_metadata()).get('x-remote-dependency') == 'failed':
            return
        first, longest = SET_ASIDE
        with self._lock:
            _, pause = self._aside.get((netloc, address), (0.0, first))
            self._aside[netloc, address] = (_now() + pause, min(pause * 2, longest))

    def _target(self, effect: Send,
                address: str | None = None) -> tuple[SplitResult, bool, str, str]:
        parts = urlsplit(effect.url)
        secure = parts.scheme == 'https'
        port = parts.port or (443 if secure else 80)
        if address is None:
            address = self.addresses(effect)[0]
        dialled = f'[{address}]:{port}' if ':' in address else f'{address}:{port}'
        return parts, secure, dialled, f'{parts.hostname}:{port}'

    # --- whether the connection is still there ---

    def _answered_on(self, channel: Any) -> None:
        with self._lock:
            self._heard[channel] = _now()
            self._silent.pop(channel, None)

    def _unanswered_on(self, channel: Any, since: float) -> None:
        """A call sent at ``since`` gave up waiting, and nothing came back for it.

        The server may only be slow. Or the network dropped the connection and
        told nobody -- a balancer that forgot it, a node that went away -- and
        every call on it would wait its whole timeout for as long as the kernel
        goes on sending again, a quarter of an hour on Linux. HTTP opens another
        connection after a timeout. Here the connection is everybody's, so it is
        replaced only after :data:`SILENCE` in which it answered nobody.
        """
        with self._lock:
            if self._heard.get(channel, since) <= since:
                self._silent.setdefault(channel, since)

    def _failed_on(self, channel: Any, since: float, error: grpc.RpcError) -> None:
        if error.initial_metadata() or error.trailing_metadata() \
                or error.code() not in _GRPC_S_OWN:
            self._answered_on(channel)          # somebody at the other end said so
        elif error.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
            self._unanswered_on(channel, since)

    def _options(self, parts: SplitResult, secure: bool,
                 authority: str) -> list[tuple[str, Any]]:
        options: list[tuple[str, Any]] = [('grpc.enable_retries', 0),
                                          ('grpc.default_authority', authority),
                                          # An answer of any size, as over HTTP: at
                                          # gRPC's own 4 MB a page fails for being
                                          # long, whatever the contract allows.
                                          ('grpc.max_receive_message_length', -1),
                                          # A replica that comes back is dialled
                                          # when its turn comes, not up to two
                                          # minutes later.
                                          ('grpc.max_reconnect_backoff_ms',
                                           int(SET_ASIDE[0] * 1000)),
                                          # For a call with a long timeout, or none.
                                          # On Linux it also has the kernel close a
                                          # connection whose packets nobody has
                                          # acknowledged for SILENCE, with no ping.
                                          ('grpc.keepalive_time_ms', int(KEEPALIVE * 1000)),
                                          ('grpc.keepalive_timeout_ms', int(SILENCE * 1000))]
        if secure:
            # The certificate is checked against the name, while the socket
            # goes to the approved address.
            options.append(('grpc.ssl_target_name_override', parts.hostname))
        if not self.backend.trust_env_proxies:
            options.append(('grpc.enable_http_proxy', 0))
        return options

    def _open_channel(self, kind: Any, parts: SplitResult, secure: bool, dialled: str,
                      authority: str, more: list[tuple[str, Any]]) -> Any:
        """A new channel of ``kind``, ``grpc`` or ``grpc.aio``. Under the lock."""
        options = self._options(parts, secure, authority) + more
        if not secure:
            return kind.insecure_channel(dialled, options=options)
        if self._material is None:
            try:
                self._material = self._read_material()
            except OSError as error:
                raise ConfigurationError(
                    f'the TLS files of {self.backend.grpc_url} cannot be used: {error}. A '
                    f'certificate and its key must belong together, in PEM') from error
        if self._relay is None:
            return kind.secure_channel(dialled, self._material, options=options)
        # In the clear as far as the relay, which does the TLS and says who answered.
        return kind.insecure_channel(
            self._relay.target(dialled, authority),
            # Its own connection: the certificate is no part of what gRPC tells two
            # channels apart by here, and one opened after a rotation would share
            # the connection of a call that is still on the old one.
            options=[*options, ('grpc.http2_scheme', 'https'),
                     ('grpc.use_local_subchannel_pool', 1)])

    def _read_material(self) -> grpc.ChannelCredentials:
        """What the connections from now on are made with, or :class:`OSError`."""
        tls = self.backend.tls
        certificate, key, ca = read_material(tls.client_cert, tls.client_key, tls.ca_bundle)
        if self._relay is not None:
            self._relay.use(client_context(tls))
        return grpc.ssl_channel_credentials(root_certificates=ca, private_key=key,
                                            certificate_chain=certificate)

    def _reopen_if_rotated(self) -> None:
        """Let go of the channels when the certificate on disk has been replaced.

        A connection presents the certificate it was opened with, and a server goes
        on taking it until it asks again: at the next connection, which then fails.
        """
        if self.rotation is None or not self.rotation.rotated():
            return
        with self._lock:
            if self._material is None:
                return                  # nothing was opened with the old ones
            try:
                self._material = self._read_material()
            except OSError as error:
                # Half replaced, most likely. The channels there are go on working
                # with what they were opened with.
                logger.warning('TLS material rotated, but it cannot be used yet: %s', error)
                self.rotation.again()
                return
            # Forgotten, not closed: the calls on them end where they are.
            self._channels.clear()
            self._used.clear()
        logger.info('TLS material rotated; opening gRPC connections again so the new '
                    'certificate is presented.')

    def _why(self, effect: Send, address: str) -> Exception | None:
        """What the relay knows of a connection that could not be made."""
        if self._relay is None:
            return None
        _, _, dialled, authority = self._target(effect, address)
        reason = self._relay.refused(dialled, authority)
        if isinstance(reason, SecurityError):
            # As over HTTP: whoever answers there is not who it has to be, and
            # the next address is not asked instead.
            raise SecurityError(str(reason)) from reason
        return reason

    def channel(self, effect: Send, address: str | None = None) -> grpc.Channel:
        parts, secure, dialled, authority = self._target(effect, address)
        key: tuple[Any, ...] = (dialled, authority, secure)
        with self._lock:
            channel, replaces = self._channel(key)
            if channel is None:
                channel = self._channels[key] = self._open_channel(
                    grpc, parts, secure, dialled, authority, replaces)
        return channel

    def _channel(self, key: tuple[Any, ...]) -> tuple[Any, list[tuple[str, Any]]]:
        """The channel already open for ``key``, or ``None`` and the options of
        the one to open, having let go of those of addresses no call has gone to
        in a while: every deploy gives the replicas new ones. Under the lock."""
        now = _now()
        self._used[key] = now
        if key not in self._channels:
            for idle in [k for k, used in self._used.items() if now - used > CHANNEL_IDLE]:
                # Forgotten, not closed: a call still running on it holds it,
                # and the last one to let go closes it.
                del self._used[idle]
                self._channels.pop(idle, None)
                if self._relay is not None and not any(k[:2] == idle[:2] for k in self._used):
                    self._relay.forget(*idle[:2])
        channel = self._channels.get(key)
        if channel is not None and now - self._silent.get(channel, now) >= SILENCE:
            logger.warning(
                'The gRPC connection to %s has answered no call for %.0f s; opening another',
                key[0], now - self._silent[channel])
            # Forgotten, not closed, as above. gRPC hands a new channel the
            # connection another one of the process has to the same address,
            # which is the one being left: this one is to open its own.
            del self._channels[key]
            return None, [('grpc.use_local_subchannel_pool', 1)]
        return channel, []

    # --- the call ---

    def metadata(self, effect: Send, path: str, body: bytes) -> tuple[tuple[str, str], ...]:
        headers = dict(effect.kwargs.get('headers') or {})
        signer = self.backend.signer
        if signer is not None:
            # POST and the method's path, as the door verifies: the verb the
            # policy used is about retrying, not about what was called.
            headers.update(signer.headers_for('POST', path, body, headers))
        return tuple((str(k).lower(), str(v)) for k, v in headers.items()
                     if str(k).lower() not in ('content-type', 'user-agent', 'host'))

    # The loop cannot fall through: the last address always returns or raises.
    def send(self, effect: Send) -> GrpcResponse:  # type: ignore[return]
        self._reopen_if_rotated()
        parts = urlsplit(effect.url)
        path = parts.path
        body = effect.kwargs.get('data') or b''
        metadata = self.metadata(effect, path, body)
        addresses = self.addresses(effect)
        for address in addresses:
            channel = self.channel(effect, address)
            call = channel.unary_unary(
                path, request_serializer=None, response_deserializer=None)
            sent = _now()
            try:
                answer, outcome = call.with_call(body, timeout=_seconds(effect.timeout),
                                                 metadata=metadata)
            except grpc.RpcError as error:
                self._set_aside(parts.netloc, address, error)
                self._failed_on(channel, sent, error)
                if _never_connected(error):
                    reason = self._why(effect, address)
                    if address != addresses[-1]:
                        continue
                    if reason is not None:
                        raise TransportError(reason) from error
                return _failed(error, effect.url)
            self._answered(parts.netloc, address)
            self._answered_on(channel)
            return GrpcResponse(200, answer, _pairs(outcome.initial_metadata()),
                                effect.url)

    def close(self) -> None:
        with self._lock:
            channels, self._channels = self._channels, {}
        for channel in channels.values():
            channel.close()
        if self._relay is not None:
            self._relay.close()


class AsyncGrpcTransport(GrpcTransport):
    """The same, over ``grpc.aio``: one channel per target and event loop."""

    def channel(self, effect: Send, address: str | None = None) -> grpc.aio.Channel:
        parts, secure, dialled, authority = self._target(effect, address)
        key = (dialled, authority, secure, id(asyncio.get_running_loop()))
        with self._lock:
            channel, replaces = self._channel(key)
            if channel is None:
                channel = self._channels[key] = self._open_channel(
                    grpc.aio, parts, secure, dialled, authority, replaces)
        return channel

    # Async where GrpcTransport.send is not: this transport is only ever driven by
    # drive_async. The loop cannot fall through, as in GrpcTransport.send.
    async def send(self, effect: Send) -> GrpcResponse:  # type: ignore[override, return]
        self._reopen_if_rotated()
        parts = urlsplit(effect.url)
        path = parts.path
        body = effect.kwargs.get('data') or b''
        metadata = self.metadata(effect, path, body)
        addresses = self.addresses(effect)
        for address in addresses:
            channel = self.channel(effect, address)
            call = channel.unary_unary(
                path, request_serializer=None, response_deserializer=None)
            sent = _now()
            try:
                pending = call(body, timeout=_seconds(effect.timeout), metadata=metadata)
                answer = await pending
                initial = await pending.initial_metadata()
            except asyncio.CancelledError:
                # asyncio.timeout() around the call: the caller's way to give up.
                self._unanswered_on(channel, sent)
                raise
            except grpc.RpcError as error:
                self._set_aside(parts.netloc, address, error)
                self._failed_on(channel, sent, error)
                if _never_connected(error):
                    reason = self._why(effect, address)
                    if address != addresses[-1]:
                        continue
                    if reason is not None:
                        raise TransportError(reason) from error
                return _failed(error, effect.url)
            self._answered(parts.netloc, address)
            self._answered_on(channel)
            return GrpcResponse(200, answer, _pairs(initial), effect.url)

    async def aclose(self) -> None:
        with self._lock:
            channels, self._channels = self._channels, {}
        for channel in channels.values():
            await channel.close()
        if self._relay is not None:
            self._relay.close()


def _from(addresses: list[str], turn: int) -> list[str]:
    """``addresses`` starting at the ``turn``-th, going round."""
    start = turn % len(addresses) if addresses else 0
    return addresses[start:] + addresses[:start]


def _pairs(metadata: Any) -> dict[str, Any]:
    """What a call's metadata says, by name.

    Taken pair by pair: ``dict()`` of a ``grpc.aio.Metadata`` asks for its
    ``keys()``, which in older versions of grpcio are the pairs themselves.
    """
    return dict(tuple(metadata or ()))


def _seconds(timeout: float | tuple[float | None, ...] | None) -> float | None:
    if isinstance(timeout, tuple):       # (connect, read): a call has one budget
        timeout = max(t for t in timeout if t is not None) if any(timeout) else None
    return timeout


def _never_connected(error: grpc.RpcError) -> bool:
    """Whether the call failed before any connection to the address was made.

    Only then was nothing sent, and only then may the next approved address
    be dialled, for a write as much as a read: like a refused TCP connect on
    the HTTP side. gRPC says so in the status's details when no subchannel
    could connect; an UNAVAILABLE after the request left is not this.
    """
    return (error.code() == grpc.StatusCode.UNAVAILABLE
            and 'failed to connect to all addresses' in (error.details() or ''))


def _business_answer(text: Any, detail: str) -> tuple[int, bytes] | None:
    """A declared business error as the HTTP door answers it, or ``None``: its
    status comes in the metadata, since several share one gRPC code."""
    try:
        sent = json.loads(text)
        status = sent['status']
        if not isinstance(status, int) or not 400 <= status < 500:
            return None
        return status, json.dumps({'detail': detail, 'code': sent['code'],
                                   'data': sent.get('data')}).encode('utf-8')
    except (TypeError, ValueError, KeyError):
        return None


#: How gRPC (its core, Go; Java) words the refusal of a message for its size.
_TOO_LARGE = ('larger than max', 'exceeds maximum size')


def _too_large(error: grpc.RpcError, trailing: Mapping[str, Any]) -> bool:
    """Whether a RESOURCE_EXHAUSTED is about the size of a message, not a rate.

    gRPC has one code for both, and only its words tell them apart. A server
    that says when to come back is limiting, whatever its words.
    """
    detail = error.details() or ''
    return (error.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
            and RETRY_METADATA not in trailing
            and any(words in detail for words in _TOO_LARGE))


def _failed(error: grpc.RpcError, url: str) -> GrpcResponse:
    code = error.code()
    trailing = _pairs(error.trailing_metadata())
    wait = ({RETRY_METADATA: trailing[RETRY_METADATA]} if RETRY_METADATA in trailing else {})
    if trailing.get('x-remote-dependency') == 'failed':
        # The service answered: a dependency of its own failed. An
        # answer, like the HTTP 503 with the same mark, not a broken channel.
        status = {grpc.StatusCode.UNAVAILABLE: 503, grpc.StatusCode.DEADLINE_EXCEEDED: 504}.get(
            code, STATUS_FOR_CODE.get(code, 502))
        return GrpcResponse(status,
                            json.dumps({'detail': error.details() or code.name}).encode(),
                            {'X-Remote-Dependency': 'failed', **wait}, url)
    if code == grpc.StatusCode.UNAVAILABLE:
        raise TransportError(error)
    if code == grpc.StatusCode.DEADLINE_EXCEEDED:
        raise TransportTimeout(error)
    detail = error.details() or code.name
    business = _business_answer(trailing.get(ERROR_METADATA), detail)
    if business is not None:
        status, content = business
        return GrpcResponse(status, content, _pairs(error.initial_metadata()), url)
    body = trailing.get(ERRORS_METADATA)
    if body is None:
        body = json.dumps({'detail': detail})
    headers = {**_pairs(error.initial_metadata()), **wait}
    # 413, as the HTTP doors answer it: a RemoteRateLimited would send whoever
    # reads it to look for a limit on requests, and waiting would not help.
    status = 413 if _too_large(error, trailing) else STATUS_FOR_CODE.get(code, 502)
    return GrpcResponse(status, body.encode('utf-8'), headers, url)


class GrpcBackend(AsyncPages, HttpBackend):
    """The generated client's backend over gRPC. ``service`` is the contract.

    ``base_url`` (or the section's ``url``) is ``grpcs://host:port`` or
    ``grpc://host:port``. ``lock`` is the protobuf lock, by default the file
    committed next to the contract.
    """

    # ``base_url`` is the one positional after ``service``, as it is
    # HttpBackend's first: the rest of HttpBackend's positionals would shift
    # by one here, so they are keyword-only rather than silently misplaced.
    def __init__(self, service: ServiceSpec | type[Any], base_url: str | None = None, *,
                 lock: Mapping[str, Any] | str | os.PathLike[str] | None = None,
                 **kwargs: Any) -> None:
        config = kwargs.get('config')
        url = base_url
        if url is None and config is not None:
            url = config.get_value('REMOTE_MODEL_BASE_URL')
        if not is_grpc_url(url):
            raise ConfigurationError(
                f'a gRPC backend needs a grpcs:// or grpc:// URL, not {url!r}')
        self.grpc_url = url.rstrip('/')
        super().__init__(base_url=http_equivalent(self.grpc_url), **kwargs)
        if self.security_profile.require_https and not self.grpc_url.startswith('grpcs://'):
            # Said here, in gRPC's words: the check every request makes
            # would only speak of an 'http' URL nobody wrote.
            raise SecurityError(
                f"{self.grpc_url} is plaintext gRPC, and the {self.security_profile.name!r} "
                f"profile requires TLS: anyone on the path could read and rewrite every "
                f"call. Use grpcs://, or the 'internal' profile inside a mesh that "
                f"encrypts for you")
        if not self.tls.verify:
            raise ConfigurationError(
                'TLS verification cannot be turned off for gRPC: grpcio has no such '
                'switch, and pretending would hide that every certificate is checked')
        if self.tls.ca_bundle and os.path.isdir(self.tls.ca_bundle):
            raise ConfigurationError(
                'gRPC takes a CA bundle file, not a directory of certificates: point '
                'REMOTE_MODEL_TLS_CA_BUNDLE at one PEM file')
        self.protobuf = binding(service, lock)
        self.transport = GrpcTransport(self)
        self.async_transport = AsyncGrpcTransport(self)

    # --- one call through the policy ---

    def _url(self, rpc: str) -> str:
        return f'{self.base_url.rstrip("/")}{self.protobuf.path(rpc)}'

    def _prepare(self, resource: ResourceSpec, operation: str | tuple[str, str], message: Any,
                 verb: str, idempotent: bool,
                 key: str | None = None,
                 if_unchanged: str | None = None) -> tuple[str, str, dict[str, Any]]:
        rpc = self.protobuf.rpc_for(resource, operation)
        headers = {**idempotency_headers(key, idempotent),
                   **_on_condition(if_unchanged).get('headers', {})}
        return rpc, self._url(rpc), {'data': message.SerializeToString(), 'headers': headers}

    def _answer(self, rpc: str, response: Any, resource: ResourceSpec,
                operation: str | tuple[str, str]) -> Any:
        if 400 <= response.status_code:
            raise self._api_error(response, rpc, resource.errors_for(
                operation if isinstance(operation, str) else resource.batch_of(operation[1])
                if operation[0] == 'batch' else resource.action(operation[1])))
        _, _, _, response_name = self.protobuf.methods[rpc]
        from .http import _warn_if_deprecated
        _warn_if_deprecated(response)
        return self.protobuf.message(response_name).FromString(response.content)

    def _call(self, resource: ResourceSpec, operation: str | tuple[str, str], message: Any,
              verb: str, idempotent: bool = False, key: str | None = None,
              if_unchanged: str | None = None, **keep: Any) -> Any:
        rpc, url, kwargs = self._prepare(resource, operation, message, verb, idempotent, key,
                                         if_unchanged)
        try:
            response = self._request_with_retry(verb, url, **kwargs, **keep)
        except REMOTE_EXCEPTIONS:
            raise
        return self._answer(rpc, response, resource, operation)

    async def _acall(self, resource: ResourceSpec, operation: str | tuple[str, str],
                     message: Any, verb: str, idempotent: bool = False,
                     key: str | None = None, if_unchanged: str | None = None,
                     **keep: Any) -> Any:
        rpc, url, kwargs = self._prepare(resource, operation, message, verb, idempotent, key,
                                         if_unchanged)

        async def perform(effect: Effect) -> Any:
            if isinstance(effect, Sleep):
                await asyncio.sleep(effect.seconds)
                return None
            return await self.async_transport.send(effect)
        response = await drive_async(self._policy(verb, url, **kwargs, **keep), perform)
        return self._answer(rpc, response, resource, operation)

    # --- the requests ---

    def _list_request(self, resource: ResourceSpec, filters: Mapping[str, Any] | None,
                      ordering: Sequence[str] | None) -> dict[str, Any]:
        declared = filter_parameters(resource)
        values: dict[str, Any] = {}
        for name, value in encode_filters(dict(filters or {}), repeat=True).items():
            if name == 'search':
                values['search'] = value
                continue
            field, lookup, _ = declared[name]       # the client checked it is declared
            if lookup == 'in':
                # A list already holds one member each (a member with a comma).
                members = value if isinstance(value, list) else str(value).split(',')
                values[name] = [_typed(field, part) for part in members]
            elif lookup == 'isnull':
                values[name] = str(value).lower() == 'true'
            else:
                values[name] = _typed(field, value)
        if ordering:
            values['ordering'] = list(ordering)
        return values

    def _page_request(self, resource: ResourceSpec, paging: rest.Paging,
                      base: Mapping[str, Any]) -> Any:
        asked = {name: value for name, value in paging.ask().items() if value is not None}
        return self.protobuf.to_message(f'List{resource.name}Request', {**base, **asked})

    def _page_answer(self, resource: ResourceSpec, paging: rest.Paging,
                     page: Any) -> Sequence[Any]:
        records = [self.protobuf.record_values(resource, r) for r in page.results]
        # Unset is no count past a cursor, and the 0 protobuf leaves out before one.
        total = page.count if page.HasField('count') or paging.cursor is None else None
        cursor = page.next_cursor if page.HasField('next_cursor') else None
        # There is no `next` here: a page by offset ends by its count, and one
        # by cursor by bringing no other.
        more = cursor is not None or (
            total is not None and (paging.offset or 0) + len(records) < total)
        return paging.take(records, total, more, cursor)

    def _each_page(self, model: type[Any], paging: rest.Paging,
                   filters: Mapping[str, Any] | None,
                   ordering: Sequence[str] | None, **keep: Any) -> Iterator[Sequence[Any]]:
        resource = model.resource
        try:
            base = self._list_request(resource, filters, ordering)
        except MatchesNothing:
            paging.total = 0
            return
        while not paging.done:
            message = self._page_request(resource, paging, base)
            yield self._page_answer(resource, paging,
                                    self._call(resource, 'list', message, 'GET', **keep))

    async def _aeach_page(self, model: type[Any], paging: rest.Paging,
                          filters: Mapping[str, Any] | None,
                          ordering: Sequence[str] | None,
                          **keep: Any) -> AsyncIterator[Sequence[Any]]:
        resource = model.resource
        try:
            base = self._list_request(resource, filters, ordering)
        except MatchesNothing:
            paging.total = 0
            return
        while not paging.done:
            message = self._page_request(resource, paging, base)
            yield self._page_answer(resource, paging,
                                    await self._acall(resource, 'list', message, 'GET',
                                                      **keep))

    def count(self, model: type[Any], filters: Mapping[str, Any] | None = None) -> int:
        return self.list(model, filters=filters, limit=0)['count']

    def _key(self, resource: ResourceSpec, pk: Any) -> dict[str, Any]:
        return {'pk': plain(pk)}

    def _record(self, model: type[Any], message: Any) -> Any:
        return model(**self.protobuf.record_values(model.resource, message))

    def get(self, model: type[Any], remote_id: Any, fresh: bool = False) -> Any:
        r = model.resource
        message = self.protobuf.to_message(f'Get{r.name}Request', self._key(r, remote_id))
        return self._record(model, self._call(r, 'get', message, 'GET',
                                              **_kept(model, fresh)))

    async def aget(self, model: type[Any], remote_id: Any, fresh: bool = False) -> Any:
        r = model.resource
        message = self.protobuf.to_message(f'Get{r.name}Request', self._key(r, remote_id))
        return self._record(model, await self._acall(r, 'get', message, 'GET',
                                                     **_kept(model, fresh)))

    def _write(self, resource: ResourceSpec, name: str, data: Mapping[str, Any],
               **extra: Any) -> Any:
        from ..handler import to_wire
        wire = {key: to_wire(resource.field(key), value) for key, value in data.items()}
        message = self.protobuf.to_message(name, extra)
        message.values.CopyFrom(self.protobuf.to_message(f'{resource.name}Input', wire))
        message.fields.extend(data)
        return message

    def create(self, model: type[Any], data: Mapping[str, Any],
               idempotency_key: str | None = None) -> Any:
        r = model.resource
        message = self._write(r, f'Create{r.name}Request', data)
        return self._record(model, self._call(r, 'create', message, 'POST',
                                              key=idempotency_key))

    async def acreate(self, model: type[Any], data: Mapping[str, Any],
                      idempotency_key: str | None = None) -> Any:
        r = model.resource
        message = self._write(r, f'Create{r.name}Request', data)
        return self._record(model, await self._acall(r, 'create', message, 'POST',
                                                     key=idempotency_key))

    def update(self, model: type[Any], remote_id: Any, data: Mapping[str, Any]) -> Any:
        r = model.resource
        message = self._write(r, f'Update{r.name}Request', data, pk=plain(remote_id), partial=False)
        return self._record(model, self._call(r, 'update', message, 'PUT'))

    def patch(self, model: type[Any], remote_id: Any, data: Mapping[str, Any],
              if_unchanged: str | None = None) -> Any:
        r = model.resource
        message = self._write(r, f'Update{r.name}Request', data, pk=plain(remote_id), partial=True)
        return self._record(model, self._call(r, 'update', message, 'PATCH',
                                              if_unchanged=if_unchanged))

    async def aupdate(self, model: type[Any], remote_id: Any, data: Mapping[str, Any]) -> Any:
        r = model.resource
        message = self._write(r, f'Update{r.name}Request', data, pk=plain(remote_id), partial=False)
        return self._record(model, await self._acall(r, 'update', message, 'PUT'))

    async def apatch(self, model: type[Any], remote_id: Any, data: Mapping[str, Any],
                     if_unchanged: str | None = None) -> Any:
        r = model.resource
        message = self._write(r, f'Update{r.name}Request', data, pk=plain(remote_id), partial=True)
        return self._record(model, await self._acall(r, 'update', message, 'PATCH',
                                                     if_unchanged=if_unchanged))

    def delete(self, model: type[Any], remote_id: Any, get_instance: bool = False) -> bool:
        r = model.resource
        message = self.protobuf.to_message(f'Delete{r.name}Request', self._key(r, remote_id))
        self._call(r, 'delete', message, 'DELETE')
        return True

    async def adelete(self, model: type[Any], remote_id: Any) -> bool:
        r = model.resource
        message = self.protobuf.to_message(f'Delete{r.name}Request', self._key(r, remote_id))
        await self._acall(r, 'delete', message, 'DELETE')
        return True

    def _batch_message(self, resource: ResourceSpec, operation: str,
                       items: Sequence[Any]) -> Any:
        if operation not in BATCHED:
            act, key = resource.action(operation), resource.pk.name
            request = self.protobuf.methods[
                self.protobuf.rpc_for(resource, ('batch', operation))][2]
            return self.protobuf.to_message(request, {'records': [
                self._parameters(act, item, item[key]) for item in items]})
        name = f'{operation.capitalize()}{resource.name}'
        if operation == 'delete':
            return self.protobuf.to_message(f'Batch{name}Request',
                                            {'pks': [plain(key) for key in items]})
        message = self.protobuf.to_message(f'Batch{name}Request', {})
        for item in items:
            if operation == 'create':
                message.records.append(self._write(resource, f'{name}Request', item))
                continue
            key = resource.pk.name
            message.records.append(self._write(
                resource, f'{name}Request',
                {field: value for field, value in item.items() if field != key},
                pk=plain(item[key]), partial=True))
        return message

    def _batch_answer(self, resource: ResourceSpec, operation: str, message: Any) -> Any:
        returns: Any = 'record' if operation == 'create' else 'count'
        if operation not in BATCHED:
            returns = resource.action(operation).returns
        if returns == 'nothing':
            return None
        if isinstance(returns, MessageSpec):
            return {'answers': [self.protobuf.from_message(one, returns.fields)
                                for one in message.answers]}
        if returns == 'record':
            return {'records': [self.protobuf.record_values(resource, record)
                                for record in message.records]}
        return {'count': message.count}

    def batch(self, model: type[Any], operation: str, items: Sequence[Any],
              idempotency_key: str | None = None) -> Any:
        r = model.resource
        return self._batch_answer(r, operation, self._call(
            r, ('batch', operation), self._batch_message(r, operation, items), 'POST',
            idempotent=_repeatable(r, operation), key=idempotency_key))

    async def abatch(self, model: type[Any], operation: str, items: Sequence[Any],
                     idempotency_key: str | None = None) -> Any:
        r = model.resource
        return self._batch_answer(r, operation, await self._acall(
            r, ('batch', operation), self._batch_message(r, operation, items), 'POST',
            idempotent=_repeatable(r, operation), key=idempotency_key))

    def _action_message(self, model: type[Any], remote_id: Any, action: ActionSpec,
                        params: Mapping[str, Any]) -> Any:
        r = model.resource
        return self.protobuf.to_message(
            f'{"".join(x[:1].upper() + x[1:] for x in action.name.split("_"))}'
            f'{r.name}Request', self._parameters(action, params, remote_id))

    def _parameters(self, action: ActionSpec, params: Mapping[str, Any],
                    remote_id: Any) -> dict[str, Any]:
        from ..handler import to_wire
        wire = {p.name: to_wire(p, params[p.name]) for p in action.params if p.name in params}
        return wire if action.on_collection else dict(wire, pk=plain(remote_id))

    def _acted(self, model: type[Any], action: ActionSpec, message: Any) -> Any:
        if action.returns == 'nothing':
            return None
        if action.message is not None:
            return self.protobuf.from_message(message, action.message.fields)
        return self.protobuf.record_values(model.resource, message)

    def act(self, model: type[Any], remote_id: Any, action: ActionSpec,
            params: Mapping[str, Any], idempotency_key: str | None = None) -> Any:
        message = self._action_message(model, remote_id, action, params)
        answer = self._call(model.resource, ('act', action.name), message, 'POST',
                            idempotent=action.idempotent, key=idempotency_key)
        return self._acted(model, action, answer)

    async def aact(self, model: type[Any], remote_id: Any, action: ActionSpec,
                   params: Mapping[str, Any], idempotency_key: str | None = None) -> Any:
        message = self._action_message(model, remote_id, action, params)
        answer = await self._acall(model.resource, ('act', action.name), message, 'POST',
                                   idempotent=action.idempotent, key=idempotency_key)
        return self._acted(model, action, answer)

    # --- health, by the standard protocol ---

    def _health_effect(self) -> tuple[str, dict[str, Any]]:
        from ..grpc_server import HEALTH_METHOD, health_messages
        request_class, _ = health_messages()
        return (f'{self.base_url.rstrip("/")}{HEALTH_METHOD}',
                {'data': request_class(service=self.protobuf.service).SerializeToString()})

    def _health_answer(self, response: Any) -> dict[str, Any]:
        from ..grpc_server import health_messages
        if response.status_code >= 400:
            raise self._api_error(response, 'grpc.health.v1.Health/Check')
        # By the service's name, so that a URL leading to another service's port
        # is an error. The status that name gets is about its stores, and what
        # is asked here is /_health's question, whether the service is up: an
        # answer, either way, says that it is.
        _, response_class = health_messages()
        status = response_class.FromString(response.content).status
        return {'status': 'ok' if status in (1, 2) else 'not serving',
                'service': self.protobuf.spec.name, 'version': self.protobuf.spec.version}

    def health(self) -> dict[str, Any]:
        url, kwargs = self._health_effect()
        return self._health_answer(self._request_with_retry('GET', url, **kwargs))

    async def ahealth(self) -> dict[str, Any]:
        url, kwargs = self._health_effect()

        async def perform(effect: Effect) -> Any:
            if isinstance(effect, Sleep):
                await asyncio.sleep(effect.seconds)
                return None
            return await self.async_transport.send(effect)
        return self._health_answer(await drive_async(self._policy('GET', url, **kwargs),
                                                     perform))

    def request(self, method: str, url: str, **kwargs: Any) -> NoReturn:
        raise RemoteAPIError(
            'a gRPC backend has no raw requests: every call is a method of the contract',
            status_code=None)

    def close(self) -> None:
        self.transport.close()

    async def aclose(self) -> None:
        await self.async_transport.aclose()


def _typed(field: FieldSpec, text: Any) -> Any:
    """A filter value back from its query-string text to what the message holds."""
    import datetime

    from ..binding.rest import parse_value
    if field.type is str:
        return text
    if field.type is bool:
        return str(text).lower() in ('true', '1')
    value = parse_value(field, str(text))
    if field.type in (int, float, datetime.datetime):
        return value
    from ..handler import to_wire
    return to_wire(field, value)


__all__ = ['GrpcBackend', 'GrpcTransport', 'http_equivalent', 'is_grpc_url']
