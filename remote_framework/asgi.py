"""Serve a contract as an ASGI application: FastAPI, Starlette, Litestar, uvicorn.

::

    from remote_framework.asgi import asgi_app
    from remote_framework.handler import MemoryStore
    from remote_framework.serving import signed

    catalog = asgi_app(Catalog, {'Product': store}, authenticate=signed())
    app.mount('/api', catalog)          # FastAPI or Starlette

The same module has the three middlewares the Django adapter has, as plain
ASGI, for an app's *own* routes: :class:`RemoteSignatureMiddleware`,
:class:`RemoteContextMiddleware` and :class:`RemoteDeadlineMiddleware`. Their
rules are :mod:`remote_framework.inbound`'s, shared with every other framework.

Everything but the protocol is :class:`~remote_framework.serving.ContractApp`.
When the store, the hooks and the actions are all plain functions, each
request runs in one thread (``asyncio.to_thread``, which carries the request's
context with it: the deadline, the correlation id and the trace survive the
hop). When any of them is ``async`` -- a store over asyncpg, an action that
awaits another service -- the request is served on the loop
(:meth:`ContractApp.ahandle`): what is ``async`` is awaited and every plain
call runs in a thread of its own. Pass ``run_sync=`` to run the
plain calls some other way -- Django's ``sync_to_async`` for a
``DjangoStore``, for instance.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, MutableMapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from . import inbound
from .context import calling_as, current_context
from .deadlines import deadline
from .observability import answered, routed
from .serving import (  # noqa: F401
    ContractApp,
    Headers,
    Request,
    Response,
    declared_too_large,
    max_body_size,
    reason,
    too_large,
)
from .signing import request_target

#: Where :class:`RemoteSignatureMiddleware` leaves the key id it verified, in
#: ``scope['state']``. ``remote_caller`` is also what
#: :func:`remote_framework.fastapi.signed` writes and ``contract_router`` reads,
#: so a FastAPI app behind the middleware needs nothing more.
SIGNED_BY_STATE = 'remote_signed_by'
CALLER_STATE = 'remote_caller'

if TYPE_CHECKING:
    from typing import Protocol

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

    class ContractASGIApp(Protocol):
        """What :func:`asgi_app` returns: an ASGI app that keeps its ``ContractApp``."""

        contract_app: ContractApp

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None: ...


def asgi_app(service: Any, stores: Mapping[str, Any],
             authenticate: Callable[[Request], Any] | None = None, anonymous: bool = False,
             run_sync: Callable[..., Awaitable[Any]] | None = None,
             actions: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
             hooks: Mapping[str, Any] | None = None,
             idempotency: Any = True,
             scopes: Mapping[str, Mapping[str, Callable[[], Any]]] | None = None,
             limits: Any = True) -> ContractASGIApp:
    """An ASGI application serving ``service`` over ``stores`` (name -> Store).

    ``actions`` maps a resource name to ``{action: implementation}``.
    ``scopes`` maps a resource name to ``{field: function}``: whose records a
    request may see (:mod:`remote_framework.scopes`).
    ``limits`` is how many requests each caller may make, as
    ``REMOTE_MODEL_RATE_LIMITS`` says by default (:mod:`remote_framework.limits`).
    ``idempotency``: where answers to ``Idempotency-Key`` writes are kept
    (``remote_framework.idempotency``); ``False`` keeps none.
    """
    app = ContractApp(service, stores, authenticate=authenticate, anonymous=anonymous,
                      actions=actions, hooks=hooks, idempotency=idempotency,
                      scopes=scopes, limits=limits)
    run: Callable[..., Awaitable[Any]] = run_sync or (
        lambda function, *args: asyncio.to_thread(function, *args))

    async def application(scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] == 'lifespan':
            await _lifespan(receive, send)
            return
        if scope['type'] != 'http':
            raise ValueError(f"cannot serve an ASGI {scope['type']!r} connection")

        headers = headers_of(scope)
        try:
            body = await read_body(receive, headers)
        except _Disconnected:
            return                      # nobody left to answer
        if body is None:
            await _answer_response(send, too_large(cast(int, max_body_size())))
            return

        root = scope.get('root_path', '') or ''
        path = scope['path']
        # Servers and frameworks disagree on whether `path` includes the mount
        # point; strip it when it is there.
        if root and path.startswith(root):
            path = path[len(root):] or '/'
        server = scope.get('server') or ('localhost', None)
        host = headers.get('host') or (
            f'{server[0]}:{server[1]}' if server[1] else server[0])
        request = Request(method=scope['method'], path=path, root=root,
                          query_string=scope.get('query_string', b'').decode('latin-1'),
                          headers=headers, body=body,
                          scheme=scope.get('scheme', 'http'), host=host,
                          signed_by=(scope.get('state') or {}).get(SIGNED_BY_STATE))

        if app.asynchronous:
            response = await app.ahandle(request, run_sync=run_sync)
        else:
            response = await run(app.handle, request)
        await send({'type': 'http.response.start', 'status': response.status,
                    'headers': [(name.lower().encode('latin-1'), value.encode('latin-1'))
                                for name, value in response.all_headers()]})
        await send({'type': 'http.response.body', 'body': response.body})

    asgi = cast('ContractASGIApp', application)
    asgi.contract_app = app
    return asgi


async def _lifespan(receive: Receive, send: Send) -> None:
    while True:
        message = await receive()
        if message['type'] == 'lifespan.startup':
            await send({'type': 'lifespan.startup.complete'})
        elif message['type'] == 'lifespan.shutdown':
            await send({'type': 'lifespan.shutdown.complete'})
            return


# --- THE MIDDLEWARES -----------------------------------------------------------
#
# Each one is plain ASGI, so it wraps FastAPI, Starlette, Litestar, Quart or a
# bare ASGI callable alike. Only HTTP requests are touched; lifespan and
# websocket connections pass straight through.

def headers_of(scope: Scope) -> Headers:
    """An ASGI scope's headers, looked up without regard to case."""
    return Headers((name.decode('latin-1'), value.decode('latin-1'))
                   for name, value in scope.get('headers', ()))


def _route_of(scope: Scope) -> str | None:
    """The route template that served the request, where the app left one.

    Starlette's router puts the matched route in ``scope['route']``; its
    ``path_format`` is the template (``/api/v1/orders/{id}``) a server span is
    named by. Anything else -- no router, a bare ASGI app -- names nothing.
    """
    route = scope.get('route')
    template = getattr(route, 'path_format', None) or getattr(route, 'path', None)
    return template if isinstance(template, str) and template.startswith('/') else None


def _paths(scope: Scope) -> tuple[str, str]:
    """``(path, request target)``: what is routed, and what the caller signed.

    The mount point is part of what the caller signed. Servers disagree on
    whether ``path`` already includes ``root_path``; add it when it does not.
    """
    root = scope.get('root_path', '') or ''
    path = scope['path']
    if root and not path.startswith(root):
        path = root + path
    return path, request_target(path, scope.get('query_string', b'').decode('latin-1'))


class _Disconnected(Exception):
    """The client went away before its body arrived."""


async def read_body(receive: Receive, headers: Headers) -> bytes | None:
    """The request's body, or ``None`` when it is over ``REMOTE_MODEL_MAX_BODY_SIZE``.

    A ``Content-Length`` over the limit is refused before a byte is read; a
    body without one (chunked) is refused as soon as it passes the limit,
    with the rest left unread. Raises :class:`_Disconnected` when
    the client leaves first.
    """
    limit = max_body_size()
    if declared_too_large(headers.get('content-length'), limit):
        return None
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message['type'] == 'http.disconnect':
            raise _Disconnected
        chunk = message.get('body', b'')
        size += len(chunk)
        if limit is not None and size > limit:
            return None
        chunks.append(chunk)
        if not message.get('more_body', False):
            return b''.join(chunks)


async def _answer_response(send: Send, response: Response) -> None:
    await send({'type': 'http.response.start', 'status': response.status,
                'headers': [(name.lower().encode('latin-1'), value.encode('latin-1'))
                            for name, value in response.all_headers()]})
    await send({'type': 'http.response.body', 'body': response.body})


async def _answer(send: Send, status: int, data: Any,
                  headers: Sequence[tuple[str, str]] = ()) -> None:
    body = json.dumps(data).encode('utf-8')
    await send({'type': 'http.response.start', 'status': status,
                'headers': [(b'content-type', b'application/json'),
                            (b'content-length', str(len(body)).encode('latin-1')),
                            *((name.lower().encode('latin-1'), value.encode('latin-1'))
                              for name, value in headers)]})
    await send({'type': 'http.response.body', 'body': body})


class _HTTPMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        await self.handle(scope, receive, send)

    if TYPE_CHECKING:
        async def handle(self, scope: Scope, receive: Receive, send: Send) -> None: ...


class RemoteDeadlineMiddleware(_HTTPMiddleware):
    """Run each request under the tighter of the caller's budget and ``REMOTE_MODEL_DEADLINE``.

    Every call this service makes while serving the request inherits what is
    left, instead of starting a fresh budget. With no header and no
    ``REMOTE_MODEL_DEADLINE``, it does nothing. The budget bounds the calls
    the request makes; it does not cancel the request itself.
    """

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        budget = inbound.deadline_for(headers_of(scope))
        if budget is None:
            await self.app(scope, receive, send)
            return
        with deadline(budget):
            await self.app(scope, receive, send)


class RemoteContextMiddleware(_HTTPMiddleware):
    """Populate the request context from the inbound request, and echo the correlation id.

    What it adopts, by :mod:`remote_framework.inbound`'s rules: the
    correlation id (generated when absent); the caller's trace; and user and
    tenant -- the user is the key id :class:`RemoteSignatureMiddleware`
    verified, when it runs in front of this one, and each comes from its
    header only when ``REMOTE_MODEL_TRUST_IDENTITY_HEADERS`` says a gateway
    vouches for it.

    Subclass and override :meth:`get_user_id`, :meth:`get_tenant` or
    :meth:`get_backend_overrides` to read them from wherever the app keeps
    them -- ``scope['user']`` under Starlette's ``AuthenticationMiddleware``,
    say.
    """

    def get_user_id(self, scope: Scope) -> str | None:
        """The authenticated user, as a string, or ``None``."""
        signed_by = (scope.get('state') or {}).get(SIGNED_BY_STATE)
        caller = signed_by if isinstance(signed_by, str) and signed_by else None
        # Under a list of trusted callers, the user a signer names wins over
        # the signer itself; otherwise the signer does, as it always has.
        return inbound.user_for(headers_of(scope), caller, caller=caller)

    def get_tenant(self, scope: Scope) -> str | None:
        """The tenant being served, or ``None``: its header, when trusted."""
        signed_by = (scope.get('state') or {}).get(SIGNED_BY_STATE)
        return inbound.trusted_tenant(headers_of(scope), caller=signed_by)

    def get_backend_overrides(self, scope: Scope) -> Mapping[str, Any]:
        """Backend arguments this request needs, e.g. a per-tenant base URL.

        Empty by default. Whatever this returns keys the backend cache, so
        anything unbounded here -- a per-user URL, say -- will churn
        connection pools.
        """
        return {}

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = headers_of(scope)
        context = current_context().merge(
            tenant=self.get_tenant(scope),
            user_id=self.get_user_id(scope),
            correlation_id=inbound.correlation_id_for(headers),
            backend=self.get_backend_overrides(scope) or None,
        )
        header = inbound.correlation_header()
        name = header.lower().encode('latin-1') if header else None

        async def send_with_correlation_id(message: Message) -> None:
            if message['type'] == 'http.response.start':
                answered(int(message['status']))
            if name and message['type'] == 'http.response.start':
                # Echoed back so the caller can quote it in a bug report;
                # replacing, not adding, as Django's response[header] = does.
                kept = [(key, value) for key, value in message.get('headers', ())
                        if key.lower() != name]
                # Set: correlation_id_for never answers None.
                kept.append((name, cast(str, context.correlation_id).encode('latin-1')))
                message = {**message, 'headers': kept}
            await send(message)

        method = scope.get('method', 'GET')
        with inbound.serving(context, headers, method=method):
            try:
                await self.app(scope, receive, send_with_correlation_id)
            finally:
                # Starlette and FastAPI leave the route that served the
                # request in the scope; the span takes its name from it, as
                # Django's middleware takes it from the resolver.
                route = _route_of(scope)
                if route:
                    routed(method, route)


class RemoteSignatureMiddleware(_HTTPMiddleware):
    """Refuse requests that are not signed, stale, or already seen.

    For the paths ``REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES`` names (every
    path when unset), with the keys of ``REMOTE_MODEL_SIGNING_KEYS``. Built
    with no keys, it refuses to start: a signature check that silently does
    not run is worse than none.

    Put it **outermost**: it reads the whole body to check it, then hands the
    same bytes to the app. The key id that signed the request is the current
    caller (:func:`~remote_framework.context.current_caller`) while the app
    serves it, and is left in ``scope['state']`` -- FastAPI's and Starlette's
    ``request.state.remote_caller`` -- so a contract door or a
    ``contract_router`` behind it takes that caller rather than checking the
    signature a second time.
    """

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)
        self.gate = inbound.SignatureGate('RemoteSignatureMiddleware')

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        path, full_path = _paths(scope)
        if not self.gate.applies_to(path):
            await self.app(scope, receive, send)
            return

        try:
            body = await read_body(receive, headers_of(scope))
        except _Disconnected:
            return                      # nobody left to answer
        if body is None:
            await _answer_response(send, too_large(cast(int, max_body_size())))
            return

        # The nonce store may be Redis: its round trip must not block the loop.
        signed_by, refusal = await asyncio.to_thread(
            self.gate.check, scope['method'], path, full_path, headers_of(scope), body)
        if refusal is not None:
            await _answer(send, *refusal)
            return

        delivered = False

        async def replay() -> Message:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {'type': 'http.request', 'body': body, 'more_body': False}
            return await receive()

        state = {**(scope.get('state') or {}),
                 SIGNED_BY_STATE: signed_by, CALLER_STATE: signed_by}
        with calling_as(signed_by):
            await self.app({**scope, 'state': state}, replay, send)


class RemoteErrorMiddleware(_HTTPMiddleware):
    """Answer another service's error that escapes the app's own routes.

    A route that calls another service with the generated client and lets its
    error out gets a 500 from the server. Behind this middleware it is
    answered by whose fault it is, by the rules FastAPI's and Flask's
    ``install_error_handlers`` answer with: the other service's 400 or 422 is
    the same, with its errors by field, its 404 a 404, its 409 a 409; down,
    out of time or cut by the breaker, a 503 or 504 with
    ``X-Remote-Dependency: failed``; anything else a 502. What the other
    service said goes to the log, not to the caller.

    Any other error is left to the server, as is one raised after the
    response started: the status is on the wire by then.
    """

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        from .inbound import remote_error_answer
        started = False

        async def tracking(message: Message) -> None:
            nonlocal started
            if message['type'] == 'http.response.start':
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking)
        except Exception as error:
            answer = None if started else remote_error_answer(error)
            if answer is None:
                raise
            status, data, headers = answer
            answered(status)
            await _answer(send, status, data, headers)


__all__ = ['RemoteContextMiddleware', 'RemoteDeadlineMiddleware', 'RemoteErrorMiddleware',
           'RemoteSignatureMiddleware',
           'asgi_app', 'headers_of']
