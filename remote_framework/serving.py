"""Serving a contract over HTTP without a web framework: what ASGI and WSGI share.

:mod:`remote_framework.asgi` and :mod:`remote_framework.wsgi` are thin doors:
each turns its protocol's request into a :class:`Request`, hands it to a
:class:`ContractApp`, and writes the :class:`Response` back. Everything else
is here, once:

- **Routing** by the REST binding: ``/v1/products/`` and
  ``/v1/products/{pk}/``; a 405 with ``Allow`` for an operation the contract
  does not declare, a 404 for anything else.
- **Authentication is not optional.** A door serves whoever reaches it, so
  one has to be told how to know who that is (``authenticate=``) or told, in
  so many words, that it serves anyone (``anonymous=True``). A door built
  with neither refuses to start: an unauthenticated service that nobody
  decided should be unauthenticated is the failure this library exists to
  prevent. :func:`signed` builds an ``authenticate`` that checks the HMAC
  signature of :mod:`remote_framework.signing`, with the body in hand.
- **The ambient context** every framework's middlewares install, by the
  same rules (:mod:`remote_framework.inbound`): the deadline (the tighter of
  the caller's and ``REMOTE_MODEL_DEADLINE``), the correlation id (echoed
  back), the caller's trace, and tenant and user from headers only when
  ``REMOTE_MODEL_TRUST_IDENTITY_HEADERS`` says a gateway vouches for them.
- **Behind a signature middleware** (:class:`remote_framework.asgi.RemoteSignatureMiddleware`
  or its WSGI twin), the door takes the key id the middleware verified
  (:attr:`Request.signed_by`) instead of verifying the same request again: a
  second check would find the nonce already spent and refuse it as a replay.

The rules of the resource itself are the
:class:`~remote_framework.handler.ResourceHandler`'s.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import re
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar, cast, overload
from urllib.parse import parse_qsl, urlencode

from . import inbound
from .binding.rest import HEALTH_PATH, READY_PATH, QueryRefused, parse_list
from .config import SETTINGS
from .context import calling_as
from .contract import ServiceSpec, contract_of
from .deadlines import deadline
from .effects import Call, Operation, is_async, run_async, run_blocking
from .exceptions import ConfigurationError, SecurityError
from .handler import (
    ContractViolation,
    HandlerError,
    InvalidInput,
    NotFound,
    ResourceHandler,
    deprecation_headers,
)
from .idempotency import store_for
from .limits import limiter_for
from .observability import REFUSED_METRIC, answered, count
from .openapi import batched, collection_path
from .signing import request_target
from .usage import READS_HEADER, usage_for
from .wire import UNCHANGED_HEADER

if TYPE_CHECKING:
    from .context import RequestContext
    from .effects import RunSync
    from .handler import Store

_T = TypeVar('_T')

logger = logging.getLogger('remote_framework.server')


class Headers(dict[str, str]):
    """Request headers, looked up without regard to case."""

    def __init__(self, pairs: Iterable[tuple[str, str]] = ()) -> None:
        super().__init__((name.lower(), value) for name, value in pairs)

    @overload
    def get(self, name: str, default: None = None) -> str | None: ...

    @overload
    def get(self, name: str, default: str | _T) -> str | _T: ...

    def get(self, name: str, default: object = None) -> object:
        return super().get(name.lower(), default)

    def __getitem__(self, name: str) -> str:
        return super().__getitem__(name.lower())

    # Any, as dict's own takes object: the name is always text.
    def __contains__(self, name: Any) -> bool:
        return super().__contains__(name.lower())


@dataclass
class Request:
    """An HTTP request, as both doors describe it."""

    method: str
    #: The path under the mount point, which is what routing reads.
    path: str
    query_string: str = ''
    headers: Headers = field(default_factory=Headers)
    body: bytes = b''
    scheme: str = 'http'
    host: str = 'localhost'
    #: Where the app is mounted (ASGI ``root_path``, WSGI ``SCRIPT_NAME``).
    root: str = ''
    #: Who :func:`authenticate` said the caller is, once it has.
    identity: object = None
    #: The key id a signature middleware in front of the door already verified,
    #: or ``None``. Set by the door from what the middleware left in the ASGI
    #: scope or the WSGI environ -- never from a header the caller wrote.
    signed_by: object = None

    @property
    def full_path(self) -> str:
        """Mount point, path and query string, encoded: what the caller sent and signed.

        Not the routed path alone. The client signs the URL it requested, and
        a signature checked against the path under the mount point would fail
        for every app that is not mounted at the root.
        """
        return request_target(self.root + self.path, self.query_string)

    def url(self, query_string: str) -> str:
        query = f'?{query_string}' if query_string else ''
        return f'{self.scheme}://{self.host}{self.root}{self.path}{query}'


@dataclass
class Response:
    """What a door writes back: a status, headers, and a JSON body or none."""

    status: int
    data: object = None
    headers: list[tuple[str, str]] = field(default_factory=list)

    @property
    def body(self) -> bytes:
        if self.status == 204 or self.data is None:
            return b''
        return json.dumps(self.data, ensure_ascii=False).encode('utf-8')

    def all_headers(self) -> list[tuple[str, str]]:
        headers = list(self.headers)
        if self.body:
            headers.append(('Content-Type', 'application/json'))
        headers.append(('Content-Length', str(len(self.body))))
        return headers


_REASONS = {200: 'OK', 201: 'Created', 204: 'No Content', 400: 'Bad Request',
            401: 'Unauthorized', 404: 'Not Found', 405: 'Method Not Allowed',
            413: 'Content Too Large', 415: 'Unsupported Media Type',
            500: 'Internal Server Error', 503: 'Service Unavailable'}


def reason(status: int) -> str:
    return _REASONS.get(status, 'Unknown')


def signed(keys: Any = None, max_age: float | None = None,
           nonce_store: Any = None) -> Callable[[Request], object]:
    """An ``authenticate`` that requires a valid HMAC signature on every request.

    ``keys`` defaults to ``REMOTE_MODEL_SIGNING_KEYS``. The caller's identity is
    the key id it signed with. ``nonce_store`` defaults to the one
    ``REMOTE_MODEL_SIGNATURE_NONCE_STORE`` names, else one per process; behind
    several workers, name one they share (``remote_framework.redis``).
    """
    from .config import instance_from_setting
    from .signing import DEFAULT_MAX_AGE, SignatureVerifier
    if nonce_store is None:
        nonce_store = instance_from_setting('REMOTE_MODEL_SIGNATURE_NONCE_STORE')
    verifier = SignatureVerifier(
        keys if keys is not None else SETTINGS.get_raw('REMOTE_MODEL_SIGNING_KEYS'),
        max_age=max_age or SETTINGS.get_value('REMOTE_MODEL_SIGNATURE_MAX_AGE',
                                              DEFAULT_MAX_AGE),
        nonce_store=nonce_store)

    def authenticate(request: Request) -> object:
        if request.signed_by:
            # Verified already, by the signature middleware in front of this
            # door. Verifying again would find the nonce spent and refuse a
            # good request as a replay.
            return request.signed_by
        return verifier.verify(request.method, request.full_path,
                               request.headers, request.body)
    return authenticate


#: The header a client sends a write's key in (draft-ietf-httpapi-idempotency-key-header).
IDEMPOTENCY_HEADER = 'Idempotency-Key'


def _once(request: Request) -> dict[str, Any]:
    """What a write needs to run once: its ``Idempotency-Key``, and who sent it."""
    return {'idempotency_key': request.headers.get(IDEMPOTENCY_HEADER),
            'caller': request.identity}


class ContractApp:
    """A contract, served over a :class:`~remote_framework.handler.Store` per resource.

    ``stores`` maps each resource's name to its store, and is checked as
    ``serve()`` checks its querysets: a resource without one, or one for a
    resource that does not exist, refuses to start.
    """

    def __init__(self, service: Any, stores: Mapping[str, Store],
                 authenticate: Callable[[Request], object] | None = None,
                 anonymous: bool = False,
                 actions: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
                 hooks: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
                 idempotency: Any = True,
                 scopes: Mapping[str, Mapping[str, Callable[[], Any]]] | None = None,
                 limits: Any = True, usage: Any = True) -> None:
        spec = service if isinstance(service, ServiceSpec) else contract_of(service)
        if not isinstance(spec, ServiceSpec):
            raise ConfigurationError(f'{service!r} is a resource; serve the service')
        problems: list[str] = []
        if authenticate is None and not anonymous:
            problems.append(
                'no authenticate= and no anonymous=True. A door serves whoever '
                'reaches it, so it has to be told how to know who that is -- '
                'authenticate=signed() checks request signatures -- or told '
                'that it serves anyone, by passing anonymous=True')
        if authenticate is not None and anonymous:
            problems.append('both authenticate= and anonymous=True; choose one')
        names = [resource.name for resource in spec.resources]
        problems += [f'{name}: no store. Pass {name}=<Store>' for name in names
                     if name not in stores]
        problems += [f'{name}: no resource of {spec.name} {spec.version} has that '
                     f'name. It has {", ".join(names)}'
                     for name in sorted(set(stores) - set(names))]
        # A hook under a misspelt resource name would simply never run.
        # A misspelt scope would limit nothing.
        problems += [f'{what} for {name}: no resource of {spec.name} {spec.version} has '
                     f'that name. It has {", ".join(names)}'
                     for what, given in (('hooks', hooks), ('scopes', scopes))
                     for name in sorted(set(given or {}) - set(names))]
        if problems:
            raise ConfigurationError(
                f'{spec.name} {spec.version} cannot be served: ' + '; '.join(problems))

        self.spec = spec
        self.authenticate = authenticate
        #: How many requests each caller may make, or ``None``.
        self.limiter = limiter_for(spec.name, limits)
        #: What notes who uses what this contract is retiring, or ``None``.
        self.usage = usage_for(spec) if usage is True else usage or None
        self._ready_checks: list[tuple[str, Callable[[], Any]]] | None = None
        #: Resource name -> its handler: what another door (gRPC) serves through.
        self.handlers: dict[str, ResourceHandler] = {}
        self._collections: dict[str, ResourceHandler] = {}
        #: The path of each batch -> its handler and operation, or action.
        self._batches: dict[str, tuple[ResourceHandler, str]] = {}
        self._items: list[tuple[re.Pattern[str], ResourceHandler]] = []
        self._actions: list[tuple[re.Pattern[str], ResourceHandler]] = []
        # One per door, so repeats are recognised whichever resource they hit;
        # the handler scopes each key by resource, operation and caller.
        kept = store_for(idempotency)
        for resource in spec.resources:
            handler = ResourceHandler(resource, stores[resource.name],
                                      actions=(actions or {}).get(resource.name),
                                      hooks=(hooks or {}).get(resource.name),
                                      idempotency=kept,
                                      scope=(scopes or {}).get(resource.name),
                                      usage=self.usage)
            self.handlers[resource.name] = handler
            collection = collection_path(spec, resource)
            self._collections[collection] = handler
            for segment, operation in batched(resource).items():
                self._batches[f'{collection}{segment}/'] = handler, operation
            self._items.append((re.compile(re.escape(collection) + r'([^/]+)/$'),
                                handler))
            self._actions.append((re.compile(re.escape(collection) + r'([^/]+)/([^/]+)/$'),
                                  handler))
        self._asynchronous = [part for handler in self.handlers.values()
                              for part in handler.asynchronous]
        if is_async(authenticate):
            self._asynchronous.insert(0, 'authenticate')
        if self.limiter is not None and self.limiter.asynchronous:
            self._asynchronous.append('the rate limit store')

    # --- the request ---

    def handle(self, request: Request) -> Response:
        """The :class:`Response` to ``request``, in this thread. Never raises.

        Refused, as a :class:`ConfigurationError`, for an app with anything to
        await (:attr:`asynchronous`): serve that one with :meth:`ahandle`.
        """
        if self.asynchronous:
            raise ConfigurationError(self._needs_a_loop('ContractApp.handle()'))
        try:
            return run_blocking(self._handle(request))
        except Exception:
            return self._failed(request)

    def serve(self, request: Request) -> Response:
        """:meth:`handle`, for a door: a request that came from outside, in a
        thread whose Django connections nobody else looks after. A call made in
        process, a fake's, is :meth:`handle`'s: there they are its caller's."""
        with django_connections():
            return self.handle(request)

    async def ahandle(self, request: Request, run_sync: RunSync | None = None) -> Response:
        """The :class:`Response` to ``request``, on the running event loop. Never raises.

        What is ``async`` -- a store method, a hook, an action, the
        idempotency store, ``authenticate`` -- is awaited here; anything plain
        runs in a thread through ``run_sync`` (``asyncio.to_thread`` by
        default), one call at a time, so a Django store or a ``requests``
        call never stops the loop.
        """
        try:
            return await run_async(self._handle(request), run_sync)
        except Exception:
            return self._failed(request)

    def _failed(self, request: Request) -> Response:
        # Logged here and nowhere else; the answer says nothing a caller
        # could use to learn about the server.
        logger.exception('Unhandled error serving %s %s', request.method, request.path)
        return Response(500, {'detail': 'Internal server error.'})

    @property
    def asynchronous(self) -> list[str]:
        """What serving this app means awaiting, by name; empty when nothing does.

        Read once, when the app is built: what a door without an event loop
        (WSGI, Flask, DRF, gRPC) refuses to start with.
        """
        return self._asynchronous

    def _needs_a_loop(self, door: str) -> str:
        return (f'{self.spec.name} {self.spec.version} cannot be served by {door}: '
                f'{", ".join(self._asynchronous)} '
                f'{"is" if len(self._asynchronous) == 1 else "are"} asynchronous, and '
                f'this door has no event loop to await '
                f'{"it" if len(self._asynchronous) == 1 else "them"} on. Serve it with '
                f'asgi_app() or contract_router(), or make '
                f'{"it" if len(self._asynchronous) == 1 else "them"} plain')

    def refuse_without_a_loop(self, door: str) -> None:
        """For a door with no event loop: refuse to start an app it could not serve."""
        if self._asynchronous:
            raise ConfigurationError(self._needs_a_loop(door))

    def health(self) -> dict[str, str]:
        """What ``GET <mount>/_health`` answers: the service is up, and which it is."""
        return {'status': 'ok', 'service': self.spec.name, 'version': self.spec.version}

    # --- readiness -------------

    def ready_checks(self) -> list[tuple[str, Callable[[], Any]]]:
        """``(name, check)`` for each store this service keeps its state in.

        Its own stores, the idempotency store, and the shared nonce store and
        undo journal its settings name -- each one that has a ``ready()``
        method. Never another service: that one's failure would take this
        one, and every service that calls it, out of their load balancers.
        """
        if self._ready_checks is None:
            checks = ReadyChecks()
            for name, handler in self.handlers.items():
                checks.add(f'{name} store', handler.store)
            for handler in self.handlers.values():
                checks.add('idempotency store', handler.idempotency)
            checks.add_shared()
            self._ready_checks = checks.found
        return self._ready_checks

    def _ready(self) -> Operation[Response]:
        return (yield from readiness(self.spec, self.ready_checks()))

    def ready(self) -> Response:
        """``GET <mount>/_ready``'s answer, in this thread (for a door without a loop)."""
        return run_blocking(self._ready())

    async def aready(self, run_sync: RunSync | None = None) -> Response:
        """``GET <mount>/_ready``'s answer, on the running loop: async checks awaited."""
        return await run_async(self._ready(), run_sync)

    def _handle(self, request: Request) -> Operation[Response]:
        # Before authentication: an orchestrator's liveness probe cannot sign,
        # and the answer says nothing the OpenAPI document does not.
        if request.path == HEALTH_PATH and request.method in ('GET', 'HEAD'):
            return Response(200, self.health())
        if request.path == READY_PATH and request.method in ('GET', 'HEAD'):
            return (yield from self._ready())
        if self.authenticate is None and request.identity is None:
            # Anonymous, as far as this door is concerned, but a signature
            # middleware in front may have said who it is.
            request.identity = request.signed_by
        if self.authenticate is not None:
            try:
                request.identity = yield Call(self.authenticate, request)
            except SecurityError as error:
                logger.warning('Refused %s %s: %s', request.method, request.path,
                               error)
                count(REFUSED_METRIC, {'reason': 'authentication'})
                return Response(401, {'detail': str(error)}, challenge_headers(error))
            except HandlerError as error:
                # A shared nonce store that cannot answer: refused, and said
                # so, rather than a 500 or a request served without the check.
                logger.error('Refused %s %s: %s', request.method, request.path, error)
                return refusal(error)

        # The caller a contract's `callers=` is checked against: what this
        # door authenticated, or what the framework in front of it did (a
        # FastAPI dependency) -- never a header.
        with self.ambient(request) as context, calling_as(request.identity):
            if self.usage is not None:
                self.usage.told(request.headers.get(READS_HEADER))
            try:
                # Before the body is parsed or a store asked: what is over the
                # limit has to cost less than what it is there to protect.
                if self.limiter is not None:
                    yield from self.limiter.admit()
            except HandlerError as error:
                response = refusal(error)
            else:
                response = yield from self._route(request)
            answered(response.status)
            if self.usage is not None:
                yield from self.usage.flush()
        header = inbound.correlation_header()
        if header:
            # context_for() always sets one.
            response.headers.append((header, cast(str, context.correlation_id)))
        response.headers.extend(deprecation_headers(self.spec))
        return response

    @contextlib.contextmanager
    def ambient(self, request: Request, route: str | None = None,
                attributes: Mapping[str, Any] | None = None) -> Iterator[RequestContext]:
        """What a call runs under, in any door: the request context (correlation
        id, the authenticated caller, a trusted tenant), the caller's trace, and
        the tighter of its deadline and this service's own. Yields the context.
        """
        # What this process authenticated wins over any header.
        user = request.identity if isinstance(request.identity, str) and request.identity \
            else None
        # The caller, so a list of trusted callers can let it name the end
        # user it is acting for.
        context = inbound.context_for(request.headers, user_id=user,
                                      caller=request.identity)
        with inbound.serving(context, request.headers, method=request.method,
                             route=route or self.route_of(request.path),
                             attributes=attributes):
            budget = inbound.deadline_for(request.headers)
            if budget is None:
                yield context
            else:
                with deadline(budget):
                    yield context

    def route_of(self, path: str) -> str | None:
        """The route ``path`` is served by, as a template: the collection's own
        path, or the item's and the action's with ``{id}`` where the key goes.
        ``None`` for a path this app does not serve. What names the request's
        server span, so it must not carry the id (one operation per record)."""
        if path in self._collections or path in self._batches:
            return path
        for pattern, handler in self._items:
            match = pattern.match(path)
            if match and match.group(1) in _collection_actions(handler):
                return path         # an action on the collection: no id in it
        for pattern, _ in (*self._items, *self._actions):
            match = pattern.match(path)
            if match:
                start, end = match.span(1)
                return f'{path[:start]}{{id}}{path[end:]}'
        return None

    def operation_of(self, method: str, path: str) -> str | None:
        """``Resource.operation`` for a request, the action's name for an
        action; ``None`` for one this app does not serve."""
        if path in self._collections:
            name = {'GET': 'list', 'POST': 'create'}.get(method)
            return f'{self._collections[path].resource.name}.{name}' if name else None
        if method == 'POST' and path in self._batches:
            handler, name = self._batches[path]
            return f'{handler.resource.name}.{name}'
        for pattern, handler in self._items:
            match = pattern.match(path)
            if match and method == 'POST':
                name = match.group(1) if match.group(1) in _collection_actions(handler) else None
            elif match:
                name = {'GET': 'get', 'PUT': 'update', 'PATCH': 'update',
                        'DELETE': 'delete'}.get(method)
            else:
                continue
            return f'{handler.resource.name}.{name}' if name else None
        for pattern, handler in self._actions:
            match = pattern.match(path)
            if match and method == 'POST':
                return f'{handler.resource.name}.{match.group(2)}'
        return None

    def _route(self, request: Request) -> Operation[Response]:
        handler = self._collections.get(request.path)
        if handler is not None:
            allowed = [method for method, operation in
                       (('GET', 'list'), ('POST', 'create'))
                       if operation in handler.resource.operations]
            return (yield from self._call(request, handler, None, allowed))
        if request.method == 'POST' and request.path in self._batches:
            # Any other method is the item's, as with an action on the
            # collection: a text key may be any word.
            return (yield from self._batch(request, *self._batches[request.path]))
        for pattern, handler in self._items:
            match = pattern.match(request.path)
            if match and request.method == 'POST' \
                    and match.group(1) in _collection_actions(handler):
                # An item never takes POST, so .../orders/quote/ is the
                # collection's action and never hides a record's key.
                return (yield from self._act(request, handler, None, match.group(1)))
            if match:
                ops = handler.resource.operations
                allowed = [method for method, operation in
                           (('GET', 'get'), ('PUT', 'update'), ('PATCH', 'update'),
                            ('DELETE', 'delete')) if operation in ops]
                return (yield from self._call(request, handler, match.group(1), allowed))
        for pattern, handler in self._actions:
            match = pattern.match(request.path)
            if match and match.group(2) in {a.name for a in handler.resource.actions
                                             if not a.on_collection}:
                return (yield from self._act(request, handler, match.group(1),
                                             match.group(2)))
        return Response(404, {'detail': 'Not found.'})

    def _act(self, request: Request, handler: ResourceHandler, key: str | None,
             name: str) -> Operation[Response]:
        if request.method != 'POST':
            return Response(405, {'detail': f'Method "{request.method}" not allowed.'},
                            [('Allow', 'POST')])
        body: Any = None
        if request.body:
            body = _json_body(request)
            if isinstance(body, Response):
                return body
        try:
            only_updates(request.headers)
            result = yield from handler._act_once(key, name, body, **_once(request))
        except InvalidInput as error:
            return Response(400, error.errors)
        except NotFound as error:
            return Response(404, {'detail': str(error)})
        except HandlerError as error:
            return refusal(error)
        return Response(204) if result is None else Response(200, result)

    def _batch(self, request: Request, handler: ResourceHandler,
               operation: str) -> Operation[Response]:
        body = _json_body(request)
        if isinstance(body, Response):
            return body
        try:
            only_updates(request.headers)
            answer = yield from handler._batch(operation, body, **_once(request))
        except HandlerError as error:
            return refusal(error)
        if answer is None:
            return Response(204)
        return Response(201 if operation == 'create' else 200, answer)

    def _call(self, request: Request, handler: ResourceHandler, key: str | None,
              allowed: list[str]) -> Operation[Response]:
        if request.method not in allowed:
            return Response(405, {'detail': f'Method "{request.method}" not allowed.'},
                            [('Allow', ', '.join(allowed))])
        try:
            if request.method not in ('PUT', 'PATCH'):
                only_updates(request.headers)
            if request.method == 'GET' and key is None:
                return (yield from self._list(request, handler))
            if request.method == 'GET':
                return Response(200, (yield from handler._get(key)))
            if request.method == 'DELETE':
                yield from handler._delete(key)
                return Response(204)
            body = _json_body(request)
            if isinstance(body, Response):
                return body
            if request.method == 'POST':
                return Response(201, (yield from handler._create_once(body, **_once(request))))
            return Response(200, (yield from handler._update(
                key, body, partial=request.method == 'PATCH',
                if_unchanged=request.headers.get(UNCHANGED_HEADER))))
        except (InvalidInput, QueryRefused) as error:
            return Response(400, error.errors)
        except NotFound as error:
            return Response(404, {'detail': str(error)})
        except ContractViolation as error:
            return Response(500, {'detail': str(error)})
        except HandlerError as error:
            return refusal(error)

    def _list(self, request: Request, handler: ResourceHandler) -> Operation[Response]:
        parameters: dict[str, list[str]] = {}
        for name, value in parse_qsl(request.query_string, keep_blank_values=True):
            parameters.setdefault(name, []).append(value)
        page = yield from handler._list(parse_list(handler.resource,
                                                   list(parameters.items())))
        kept = {name: values[-1] for name, values in parameters.items()
                if name not in ('limit', 'offset', 'cursor')}
        return Response(200, page.body(
            lambda place: request.url(urlencode({**kept, **place}))))


# --- helpers -----------------------------------------------------------------

def only_updates(headers: Mapping[str, str]) -> None:
    """Refuse the condition of an update on what is not one: ignored, a caller
    would delete a record believing it was as they read it."""
    if headers.get(UNCHANGED_HEADER) is not None:
        raise InvalidInput({UNCHANGED_HEADER: ['only an update takes a condition']})


def refresh_connection(connection: Any) -> None:
    """Close a Django connection that died, or that outlived ``CONN_MAX_AGE``.

    Not inside a transaction: closing it there would throw the transaction
    away, and a test in a ``TestCase`` is always in one.

    Django's ``close_if_unusable_or_obsolete()`` is called only when there is
    something for it to look into. It begins by making sure there is a connection,
    which pytest-django refuses to a test that did not ask for the database, and
    a test that calls a door in its own thread need not have.
    """
    if connection.connection is None or connection.in_atomic_block:
        return
    if connection.close_at is not None and time.monotonic() >= connection.close_at:
        connection.close()
    elif connection.errors_occurred \
            or connection.autocommit != connection.settings_dict['AUTOCOMMIT']:
        connection.close_if_unusable_or_obsolete()
    else:
        # The next query asks whether it works, under CONN_HEALTH_CHECKS.
        connection.health_check_done = False


@contextlib.contextmanager
def django_connections() -> Iterator[None]:
    """What Django does with its connections around a request, for one it did not serve.

    Django lets go of them when a request of its own starts and ends, and
    these doors are not one. The thread of a gRPC server kept its connection for
    ever: once the database had restarted, every call it served was a 500 until
    the process did too. For any code that uses the ORM: a ``DjangoStore``, a store
    of your own, a hook. Nothing happens where Django is not in use.
    """
    _refresh_connections()
    try:
        yield
    finally:
        _refresh_connections()


def _refresh_connections() -> None:
    # Looked up, never imported: a service without Django must not load it.
    database = sys.modules.get('django.db')
    conf = sys.modules.get('django.conf')
    if database is None or conf is None or not conf.settings.configured:
        return
    for connection in database.connections.all(initialized_only=True):
        refresh_connection(connection)


#: Sent with a 5xx that a dependency of the answering service caused, so the
#: caller's breaker does not count it against a service that is up.
DEPENDENCY_HEADER = 'X-Remote-Dependency'
DEPENDENCY_FAILED = 'failed'


# --- readiness -----------------------------------------------------------------------

class ReadyChecks:
    """The ``ready()`` checks of a service's stores, each store once."""

    def __init__(self) -> None:
        self.found: list[tuple[str, Callable[[], Any]]] = []
        self._seen: set[int] = set()

    def add(self, name: str, target: Any) -> None:
        """``target.ready`` under ``name``, if it has one and was not added."""
        check = getattr(target, 'ready', None)
        if target is None or id(target) in self._seen or not callable(check):
            return
        self._seen.add(id(target))
        self.found.append((name, check))

    def add_shared(self) -> None:
        """The nonce store and the undo journal the settings name, when they do."""
        from .config import instance_from_setting
        self.add('nonce store', instance_from_setting('REMOTE_MODEL_SIGNATURE_NONCE_STORE'))
        if SETTINGS.get_value('REMOTE_MODEL_UNDO_JOURNAL', None):
            from .saga import journal
            self.add('undo journal', journal())


def readiness(spec: ServiceSpec,
              checks: Iterable[tuple[str, Callable[[], Any]]]) -> Operation[Response]:
    """What ``GET <mount>/_ready`` answers: 200, or 503 naming what failed.

    A check fails by raising or by answering ``False``. The answer names the
    store, never the error: a connection error can repeat the URL, and the
    password in it, that it failed to reach. The class of the error is logged.
    """
    failing: list[str] = []
    for name, check in checks:
        try:
            answer = yield Call(check)
        except Exception as error:
            logger.warning('Not ready: %s failed its check (%s)', name, type(error).__name__)
            failing.append(name)
            continue
        if answer is False:
            logger.warning('Not ready: %s answered that it is not', name)
            failing.append(name)
    data: dict[str, Any] = {'status': 'not ready' if failing else 'ready',
                            'service': spec.name, 'version': spec.version}
    if failing:
        data['failing'] = failing
    return Response(503 if failing else 200, data)


# --- the size of a body -------------------------------------------------------------

def max_body_size() -> int | None:
    """``REMOTE_MODEL_MAX_BODY_SIZE``: the largest body a door reads, or ``None``."""
    limit = SETTINGS.get_value('REMOTE_MODEL_MAX_BODY_SIZE', 1048576)
    if limit is None or limit == '':
        return None
    limit = int(limit)
    return limit if limit > 0 else None


def declared_too_large(length: Any, limit: int | None) -> bool:
    """Whether a ``Content-Length`` already says the body is over ``limit``.

    Asked before reading anything, so a door answers 413 without taking the
    body in. A length that is not a number is left to the read itself.
    """
    if limit is None or length in (None, ''):
        return False
    try:
        return int(length) > limit
    except (TypeError, ValueError):
        return False


def too_large(limit: int) -> Response:
    """The answer to a body over ``limit`` bytes: 413, with the limit named."""
    return Response(413, {'detail': f'The request body is larger than {limit} bytes, the '
                                    f'most this service reads.'},
                    headers=[('Connection', 'close')])


def challenge_headers(error: Exception) -> list[tuple[str, str]]:
    """``WWW-Authenticate`` for a refusal that names one (a bearer token's, RFC 6750)."""
    challenge = getattr(error, 'challenge', None)
    return [('WWW-Authenticate', challenge)] if isinstance(challenge, str) else []


def refusal(error: HandlerError) -> Response:
    """The answer to a :class:`HandlerError`: its status, its message, and
    ``Retry-After`` when waiting is what makes it go away (``KeyInUse``)."""
    headers = refusal_headers(error)
    return Response(error.status, error.body(), headers)


def refusal_headers(error: HandlerError) -> list[tuple[str, str]]:
    """``Retry-After`` in whole seconds, rounded up, for an error that has one,
    and :data:`DEPENDENCY_HEADER` for one a dependency caused."""
    headers = []
    if error.retry_after is not None:
        headers.append(('Retry-After', retry_after_seconds(error.retry_after)))
    if error.dependency:
        headers.append((DEPENDENCY_HEADER, DEPENDENCY_FAILED))
    return headers


def retry_after_seconds(wait: float) -> str:
    """``wait`` as ``Retry-After`` takes it: whole seconds, rounded up."""
    return str(max(1, math.ceil(wait)))


def _json_body(request: Request) -> Any:
    content_type = request.headers.get('content-type', '').split(';')[0].strip().lower()
    if content_type != 'application/json':
        return Response(415, {'detail': f'Unsupported media type "{content_type}" in '
                                        f'request. The binding is JSON.'})
    try:
        return json.loads(request.body.decode('utf-8') or 'null')
    except (UnicodeDecodeError, ValueError) as error:
        return Response(400, {'detail': f'JSON parse error - {error}'})


__all__ = ['ContractApp', 'Headers', 'Request', 'Response', 'signed']


def _collection_actions(handler: ResourceHandler) -> set[str]:
    """The names of the actions ``handler``'s resource runs on the collection."""
    return {a.name for a in handler.resource.actions if a.on_collection}
