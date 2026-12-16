"""Connecting to the address that was validated, and to no other.

Checking a hostname and then handing that same hostname to the socket layer
leaves a window open, because the two lookups need not return the same answer.
An attacker who controls DNS for a name they persuaded this service to fetch
answers the first query with a public address that passes every check, and the
second -- milliseconds later -- with ``169.254.169.254``. Validation passes;
the connection lands on the cloud metadata service. That is DNS rebinding, and
no amount of validating the *name* closes it. The fix is structural: resolve
once, and connect to the address that was approved.

So :meth:`~remote_framework.security.URLValidator.approve` hands back the
addresses it cleared, :func:`pinned_to` puts them where the connection layer
can see them, and :class:`PinnedHTTPAdapter` supplies connections that use them
instead of resolving again.

**The hostname survives the substitution.** Only the TCP destination changes:
``Host``, TLS SNI and certificate verification all still use the name the
caller asked for. A pin that verified the certificate against an IP address
would trade one hole for a worse one.

This module also owns the other question asked at connection time: **what the
peer has to prove**. A workload identity is checked once, on the handshake that
opens the connection, and refusing it has to close the socket rather than let
the request through -- so it belongs next to the connection classes, not to the
request path. What counts as an acceptable peer is
:mod:`remote_framework.tls`'s business; this module only asks.

**Proxied traffic is not pinned**, and does not need to be: the connection is
made to the proxy, the origin name is resolved at the far end, and nothing this
process does to a socket can change that. ``requests`` builds a separate pool
manager for each proxy, so those connections never reach the classes below.
"""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any, cast

from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import HTTPError

if TYPE_CHECKING:
    import socket
    from typing import Protocol

    # The mixin below only ever sits in front of urllib3's connection classes.
    from urllib3.connection import HTTPConnection as _ConnectionBase

    class PeerVerifier(Protocol):
        """What :func:`peer_must_be` takes: :class:`remote_framework.tls.SpiffeVerifier`."""

        @property
        def replaces_hostname_check(self) -> bool: ...

        def verify(self, sock: Any) -> None: ...
else:
    _ConnectionBase = object

#: The addresses approved for the request being sent, as
#: ``(hostname, (address, ...))``. A ContextVar rather than a thread-local for
#: the same reason as the deadline and the request context: it is ambient state
#: belonging to one logical operation.
_pinned: contextvars.ContextVar[tuple[str, tuple[str, ...]] | None] = contextvars.ContextVar(
    'remote_framework.transport.pin', default=None)

#: What the peer must prove on the next handshake, or ``None``. Anything with
#: a ``verify(sock)`` method and a ``replaces_hostname_check`` flag will do;
#: :class:`remote_framework.tls.SpiffeVerifier` is the one implementation.
_peer: contextvars.ContextVar[PeerVerifier | None] = contextvars.ContextVar(
    'remote_framework.transport.peer', default=None)


@contextlib.contextmanager
def pinned_to(hostname: str | None,
              addresses: Iterable[object] | None) -> Iterator[tuple[str, ...]]:
    """Connect to ``addresses`` for any request to ``hostname`` in this block.

    An empty ``addresses`` is not an error and not a failure: it means there
    was nothing to pin -- an unresolvable name under the `dev` profile, an
    explicitly disabled resolver -- and the connection proceeds the ordinary
    way. Pinning hardens a check that already happened; it is not the check.
    """
    if not hostname or not addresses:
        yield ()
        return

    pin = (hostname.lower().rstrip('.'),
           tuple(str(address) for address in addresses))
    token = _pinned.set(pin)
    try:
        yield pin[1]
    finally:
        _pinned.reset(token)


def current_pin(hostname: str | None) -> tuple[str, ...]:
    """The addresses pinned for ``hostname``, or ``()`` if none are.

    The hostname is part of the answer on purpose. A pin is approved for one
    destination, and handing it to a connection bound for a different host
    would send that host's traffic somewhere nobody validated -- the exact
    failure this module exists to prevent, only self-inflicted.
    """
    pin = _pinned.get()
    if pin is None or not hostname:
        return ()
    host, addresses = pin
    if hostname.lower().rstrip('.') != host:
        return ()
    return addresses


@contextlib.contextmanager
def peer_must_be(verifier: PeerVerifier | None) -> Iterator[PeerVerifier | None]:
    """Require the peer to satisfy ``verifier`` for connections in this block.

    ``None`` is the ordinary case and costs nothing: TLS still verifies the
    chain and the hostname the way it always did.
    """
    if verifier is None:
        yield None
        return

    token = _peer.set(verifier)
    try:
        yield verifier
    finally:
        _peer.reset(token)


def current_peer_verifier() -> PeerVerifier | None:
    """What the peer must prove on the next handshake, or ``None``."""
    return _peer.get()


class _PinnedConnection(_ConnectionBase):
    """Mixin: dial the pinned address instead of resolving the hostname.

    ``_dns_host`` is the attribute urllib3 resolves and ``host`` is derived
    from it, so it is swapped for the duration of the connect and put back
    immediately: by the time the TLS handshake reads ``host`` for SNI, and by
    the time the ``Host`` header is built, the name is the caller's again.
    """

    _dns_host: str

    def _new_conn(self) -> socket.socket:
        addresses = current_pin(self.host)
        if not addresses:
            return super()._new_conn()

        original = self._dns_host
        last_error: BaseException | None = None
        for address in addresses:
            # Every address here cleared the same policy, so trying the next
            # one is safe. Without this loop, pinning would silently remove
            # the failover a multi-record name has today -- which is how a
            # Kubernetes headless service is normally addressed.
            try:
                self._dns_host = address
                return super()._new_conn()
            except (OSError, HTTPError) as e:
                last_error = e
            finally:
                self._dns_host = original

        # Never None here: ``addresses`` is not empty, so the loop ran.
        raise cast(BaseException, last_error)


class _PinnedHTTPConnection(_PinnedConnection, HTTPConnection):
    pass


class _PinnedHTTPSConnection(_PinnedConnection, HTTPSConnection):
    """HTTPS with the pin, and with whatever the peer has to prove."""

    def connect(self) -> None:
        verifier = current_peer_verifier()
        if verifier is not None and verifier.replaces_hostname_check:
            # Not a relaxation. A workload certificate usually carries no DNS
            # SAN at all, so the hostname match cannot succeed and cannot be
            # the check; the identity check below stands in its place and asks
            # a stricter question. Dropping one without adding the other would
            # be a downgrade, so the two are set here together.
            self.assert_hostname = False

        super().connect()

        if verifier is not None:
            try:
                verifier.verify(self.sock)
            except BaseException:
                # An unacceptable peer must not be left holding an open
                # socket, and must never see the request body.
                self.close()
                raise


class _PinnedHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _PinnedHTTPConnection


class _PinnedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PinnedHTTPSConnection


_POOL_CLASSES = {
    'http': _PinnedHTTPConnectionPool,
    'https': _PinnedHTTPSConnectionPool,
}


class PinnedHTTPAdapter(HTTPAdapter):
    """A ``requests`` adapter whose connections honour :func:`pinned_to`."""

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        # Set on the manager instance, never on urllib3's module-level
        # mapping: this library has no business changing how `requests`
        # behaves for the rest of the process.
        self.poolmanager.pool_classes_by_scheme = dict(_POOL_CLASSES)


def install(session: Any) -> bool:
    """Mount :class:`PinnedHTTPAdapter` on ``session`` for http and https.

    Returns whether it was mounted. Anything that is not a ``requests``
    session is left alone rather than raising: pinning is a hardening measure,
    and refusing to build a backend over it would be a poor trade.
    """
    if not hasattr(session, 'mount'):
        return False
    adapter = PinnedHTTPAdapter()
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    return True
