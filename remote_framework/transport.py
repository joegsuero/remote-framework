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

**Proxied traffic is not pinned**, and does not need to be: the connection is
made to the proxy, the origin name is resolved at the far end, and nothing this
process does to a socket can change that. ``requests`` builds a separate pool
manager for each proxy, so those connections never reach the classes below.
"""

import contextlib
import contextvars

from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import HTTPError

#: The addresses approved for the request being sent, as
#: ``(hostname, (address, ...))``. A ContextVar rather than a thread-local for
#: the same reason as the deadline and the request context: it is ambient state
#: belonging to one logical operation.
_pinned = contextvars.ContextVar('remote_framework.transport.pin', default=None)


@contextlib.contextmanager
def pinned_to(hostname, addresses):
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


def current_pin(hostname):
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


class _PinnedConnection:
    """Mixin: dial the pinned address instead of resolving the hostname.

    ``_dns_host`` is the attribute urllib3 resolves and ``host`` is derived
    from it, so it is swapped for the duration of the connect and put back
    immediately: by the time the TLS handshake reads ``host`` for SNI, and by
    the time the ``Host`` header is built, the name is the caller's again.
    """

    def _new_conn(self):
        addresses = current_pin(self.host)
        if not addresses:
            return super()._new_conn()

        original = self._dns_host
        last_error = None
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

        raise last_error


class _PinnedHTTPConnection(_PinnedConnection, HTTPConnection):
    pass


class _PinnedHTTPSConnection(_PinnedConnection, HTTPSConnection):
    pass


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

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        # Set on the manager instance, never on urllib3's module-level
        # mapping: this library has no business changing how `requests`
        # behaves for the rest of the process.
        self.poolmanager.pool_classes_by_scheme = dict(_POOL_CLASSES)


def install(session):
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
