"""The TLS of a gRPC connection, where the peer has to prove a SPIFFE identity.

``grpcio`` matches the server's certificate against a DNS name and nothing else:
it has no hook to read the certificate, so it cannot ask for a SPIFFE ID, and it
refuses a workload certificate, which usually names no host. Asking afterwards
would be asking too late, since by then the peer has the request.

So for these connections, and only these, TLS is the standard library's. gRPC
speaks HTTP/2 in the clear to a Unix socket of this process, and :class:`TlsRelay`
carries the bytes over a TLS connection it opens to the address the validator
approved. The context and the :class:`~remote_framework.tls.SpiffeVerifier` are
the ones HTTP uses, asked at the same moment: after the handshake, before a byte
is passed on. gRPC opens a connection of its own whenever it wants to, and every
one of them comes through here.

The socket is in a directory only this user can enter. Another process of the same
user could use it, as it could read the private key itself. A proxy of the environment
is not used, as in the asynchronous HTTP backend: it would resolve the name itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import shutil
import socket
import ssl
import tempfile
import threading
import weakref
from typing import TYPE_CHECKING, Any, cast

from ..exceptions import ConfigurationError, SecurityError

if TYPE_CHECKING:
    from ..tls import SpiffeVerifier

#: Bytes read at a time.
_CHUNK = 64 * 1024


class TlsRelay:
    """Carries gRPC connections over TLS, to peers whose identity was checked.

    ``silence`` is the seconds a connection may go unacknowledged, as the option
    of the same use in the channels that do their own TLS.
    """

    def __init__(self, verifier: SpiffeVerifier, silence: float) -> None:
        if not hasattr(socket, 'AF_UNIX') or not hasattr(asyncio, 'start_unix_server'):
            raise ConfigurationError(
                'a SPIFFE identity required of the peer is checked over gRPC through a '
                'Unix socket, which this system does not have: any other way would let '
                'other users of the machine call as this service. Use https:// for '
                'this service here')
        self.verifier = verifier
        self.silence = silence
        self.context: ssl.SSLContext | None = None
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._directory = ''
        #: The socket for each peer, which is the ``host:port`` to dial and the
        #: one the service is called by.
        self._sockets: dict[tuple[str, str], tuple[str, asyncio.AbstractServer]] = {}
        self._numbers = itertools.count()
        #: Why the last connection to each peer was closed, until one is made.
        self._refused: dict[tuple[str, str], Exception] = {}

    def use(self, context: ssl.SSLContext) -> None:
        """Open connections with ``context`` from now on."""
        context.set_alpn_protocols(['h2'])
        self.context = context

    def target(self, dialled: str, authority: str) -> str:
        """What gRPC dials to reach ``dialled``, as its own target."""
        peer = (dialled, authority)
        with self._lock:
            if self._loop is None:
                self._start()
            if peer not in self._sockets:
                path = os.path.join(self._directory, str(next(self._numbers)))
                # Weakly: the loop would otherwise keep the relay, and its thread,
                # of a client nobody has any more.
                relay = weakref.ref(self)

                async def carry(reader: asyncio.StreamReader,
                                writer: asyncio.StreamWriter) -> None:
                    try:
                        me = relay()
                        if me is not None:
                            await me._carry(peer, reader, writer)
                    finally:
                        writer.transport.abort()
                self._sockets[peer] = path, asyncio.run_coroutine_threadsafe(
                    asyncio.start_unix_server(carry, path),
                    cast(asyncio.AbstractEventLoop, self._loop)).result()
            return f'unix:{self._sockets[peer][0]}'

    def forget(self, dialled: str, authority: str) -> None:
        """Take no more connections to ``dialled``. Those it has go on."""
        with self._lock:
            path, server = self._sockets.pop((dialled, authority), ('', None))
            self._refused.pop((dialled, authority), None)
            if server is not None and self._loop is not None:
                self._loop.call_soon_threadsafe(server.close)
                with contextlib.suppress(OSError):
                    os.unlink(path)

    def refused(self, dialled: str, authority: str) -> Exception | None:
        """Why there is no connection to ``dialled``. gRPC only knows that it was closed."""
        return self._refused.get((dialled, authority))

    def _start(self) -> None:
        # Only this user can enter it: that is how mkdtemp makes one.
        self._directory = tempfile.mkdtemp(prefix='remote-grpc-')
        self._loop = loop = asyncio.new_event_loop()
        threading.Thread(target=_run, args=(loop,), name='remote-grpc-tls', daemon=True).start()
        self._sockets = {}
        self._stop = weakref.finalize(self, _stop, loop, self._directory, self._sockets)

    def close(self) -> None:
        with self._lock:
            if self._loop is not None:
                self._stop()
                self._loop = None

    # --- one connection ---

    async def _carry(self, peer: tuple[str, str], reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter) -> None:
        try:
            far_reader, far_writer = await self._open(*peer)
        except (OSError, SecurityError, asyncio.TimeoutError) as error:
            self._refused[peer] = error
            return
        self._refused.pop(peer, None)
        sending = asyncio.ensure_future(_pass_on(reader, far_writer))
        receiving = asyncio.ensure_future(_pass_on(far_reader, writer))
        try:
            # Either end closing closes both: HTTP/2 has no use for half of one.
            await asyncio.wait((sending, receiving), return_when=asyncio.FIRST_COMPLETED)
            # A server that refuses this side's certificate says so here: in TLS 1.3
            # the client has finished the handshake by then.
            if receiving.done() and receiving.result() is not None:
                self._refused[peer] = cast(Exception, receiving.result())
        finally:
            sending.cancel(), receiving.cancel()
            far_writer.transport.abort()

    async def _open(self, dialled: str, authority: str
                    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        address, _, port = dialled.rpartition(':')
        reader, writer = await asyncio.wait_for(asyncio.open_connection(
            address.strip('[]'), int(port), ssl=self.context,
            server_hostname=authority.rpartition(':')[0]), self.silence)
        try:
            connection = writer.get_extra_info('ssl_object')
            self.verifier.verify(connection)
            if connection.selected_alpn_protocol() != 'h2':
                raise ssl.SSLError('the server does not speak HTTP/2, which gRPC needs')
            option = getattr(socket, 'TCP_USER_TIMEOUT', None)
            if option is not None:
                writer.get_extra_info('socket').setsockopt(
                    socket.IPPROTO_TCP, option, int(self.silence * 1000))
        except BaseException:
            # An unacceptable peer is not left holding a connection, and has been
            # sent nothing.
            writer.transport.abort()
            raise
        return reader, writer


async def _pass_on(reader: asyncio.StreamReader,
                   writer: asyncio.StreamWriter) -> Exception | None:
    """Until ``reader`` ends: the error that ended it, if one did."""
    try:
        while data := await reader.read(_CHUNK):
            writer.write(data)
            await writer.drain()
    except OSError as error:
        return error
    return None


def _run(loop: asyncio.AbstractEventLoop) -> None:
    try:
        loop.run_forever()
    finally:
        loop.close()


def _stop(loop: asyncio.AbstractEventLoop, directory: str,
          sockets: dict[tuple[str, str], tuple[str, asyncio.AbstractServer]]) -> None:
    # Not a method, nor does it hold one: it runs when nobody has the relay.
    async def stop() -> None:
        for _, server in sockets.values():
            server.close()
        others = asyncio.all_tasks() - {cast('asyncio.Task[Any]', asyncio.current_task())}
        for task in others:
            task.cancel()
        await asyncio.gather(*others, return_exceptions=True)
        loop.call_soon(loop.stop)           # once their connections are closed
    if not loop.is_closed():
        asyncio.run_coroutine_threadsafe(stop(), loop)
    shutil.rmtree(directory, ignore_errors=True)


__all__ = ['TlsRelay']
