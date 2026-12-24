"""FastAPI: serve a contract as an ``APIRouter``, and call one through ``Depends``.

::

    from fastapi import Depends, FastAPI
    from remote_framework.fastapi import contract_router, remote_client

    app = FastAPI()
    app.include_router(
        contract_router(Catalog, {'Product': store}, dependencies=[Depends(api_key)]),
        prefix='/api')

    @app.get('/showcase')
    async def showcase(catalog=Depends(remote_client(Catalog))):
        return [p.name async for p in catalog.Product.objects.filter(active=True)]

The router's routes are FastAPI's own, so ``Depends`` -- authentication,
permissions -- and ``/docs`` work as in any FastAPI app. What each route does
is :class:`~remote_framework.serving.ContractApp`'s, exactly as the ASGI and
WSGI doors do it: one place for the rules, the errors and the context, run in
FastAPI's thread pool with the request's context carried along.

Pydantic validates nothing here: the contract's own handler does, as in every
other server, so a fake, a Django server and a FastAPI one cannot disagree on
what they accept. Each operation is described in ``/docs`` with what
``remote export --openapi`` writes for it, with the schemas inlined.

Authentication is not optional, as with the doors: pass ``dependencies`` that
authenticate, or ``anonymous=True``.
"""

# No `from __future__ import annotations` here: FastAPI reads the endpoint and
# dependency signatures at runtime, so they must stay evaluable.

import copy
from collections.abc import Awaitable, Callable, Mapping, Sequence
from enum import Enum
from typing import TYPE_CHECKING, Any, TypeVar, cast, overload
from urllib.parse import quote, unquote

try:
    from fastapi import APIRouter, Request, Response
    from starlette.concurrency import run_in_threadpool
    from starlette.datastructures import URL
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.fastapi needs FastAPI, which is not installed. Install the "
        "fastapi extra: pip install 'remote-framework[fastapi]'") from error

from .asgi import SIGNED_BY_STATE
from .binding.rest import HEALTH_PATH, READY_PATH
from .contract import ServiceSpec, contract_of
from .exceptions import ConfigurationError
from .openapi import to_openapi
from .serving import ContractApp, Headers
from .serving import Request as ContractRequest

if TYPE_CHECKING:
    from starlette.applications import Starlette

    from .client import ServiceClient
    from .inbound import Refusal
    from .typed import TypedClient

    _C = TypeVar('_C', bound=TypedClient)

_App = TypeVar('_App', bound='Starlette')


def contract_router(service: Any, stores: Mapping[str, Any],
                    dependencies: Sequence[Any] | None = None, anonymous: bool = False,
                    actions: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
                    hooks: Mapping[str, Any] | None = None,
                    tags: list[str | Enum] | None = None,
                    idempotency: Any = True,
                    scopes: Mapping[str, Mapping[str, Callable[[], Any]]] | None = None,
                    limits: Any = True) -> APIRouter:
    """An ``APIRouter`` serving ``service`` over ``stores`` (resource name -> Store).

    ``dependencies`` are FastAPI dependencies run before every route -- where
    authentication goes. Without them, ``anonymous=True`` has to say that the
    router serves anyone. ``actions`` maps a resource name to its action
    implementations.
    ``scopes`` maps a resource name to ``{field: function}``: whose records a
    request may see (:mod:`remote_framework.scopes`).
    ``limits`` is how many requests each caller may make, as
    ``REMOTE_MODEL_RATE_LIMITS`` says by default (:mod:`remote_framework.limits`).
    """
    spec = service if isinstance(service, ServiceSpec) else contract_of(service)
    if not dependencies and not anonymous:
        raise ConfigurationError(
            f'{spec.name} {spec.version}: no dependencies= and no anonymous=True. The '
            f'router serves whoever reaches it, so it has to be given dependencies that '
            f'authenticate the caller, or told anonymous=True in so many words')
    # Authentication is the dependencies' job here; the app is anonymous
    # because by the time it runs, FastAPI has already decided.
    app = ContractApp(spec, stores, anonymous=True, actions=actions, hooks=hooks,
                      idempotency=idempotency, scopes=scopes, limits=limits)
    document = to_openapi(spec)
    # The dependencies go on each contract route and not on the router, so
    # that the liveness route below stays reachable by a probe that cannot
    # authenticate.
    router = APIRouter(tags=tags)
    router.add_api_route(HEALTH_PATH, lambda: app.health(), methods=['GET'],
                         include_in_schema=False)
    router.add_api_route(READY_PATH, _ready_endpoint(app), methods=['GET'],
                         include_in_schema=False)
    for path, item in document['paths'].items():
        for method, operation in item.items():
            if method == 'parameters':
                continue
            router.add_api_route(
                path, _endpoint(app, path), methods=[method.upper()],
                dependencies=list(dependencies or ()),
                operation_id=operation['operationId'], summary=operation.get('summary'),
                tags=operation.get('tags'),
                openapi_extra=_described(operation, item.get('parameters', []), document),
                # Answers are JSON the handler built; FastAPI must not re-encode
                # or validate them.
                response_class=Response, include_in_schema=True)
    return router


def _ready_endpoint(app: ContractApp) -> Callable[[], Awaitable[Response]]:
    """``GET <prefix>/_ready``: the stores' checks, each plain one in a thread."""
    async def ready() -> Response:
        answer = await app.aready(run_sync=run_in_threadpool)
        return Response(content=answer.body, status_code=answer.status,
                        headers=dict(answer.all_headers()))
    return ready


async def limited_body(request: Request) -> bytes | None:
    """The request's body, or None when it is over ``REMOTE_MODEL_MAX_BODY_SIZE``.

    Read from the stream, so a chunked body is refused once it passes the
    limit rather than after it has all arrived. What was read is
    kept where Starlette keeps the body, so ``await request.body()`` after
    this -- in a route of the app's own -- gets the same bytes.
    """
    from .serving import declared_too_large, max_body_size
    if hasattr(request, '_body'):
        body: bytes = request._body
        limit = max_body_size()
        return None if limit is not None and len(body) > limit else body
    limit = max_body_size()
    if declared_too_large(request.headers.get('content-length'), limit):
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if limit is not None and size > limit:
            return None
        chunks.append(chunk)
    request._body = b''.join(chunks)
    return request._body


def _too_large() -> Response:
    from .serving import max_body_size, too_large
    answer = too_large(cast(int, max_body_size()))
    return Response(content=answer.body, status_code=answer.status,
                    headers=dict(answer.all_headers()))


def _path(request: Request) -> str:
    """The path that was asked for, mount point included, decoded.

    ``request.url`` knows what the mount point adds in each version of
    Starlette, but pastes the decoded path into a URL and takes it apart
    again: a key with a ``?`` or a ``#`` in it ended the path there. So it is
    given the path encoded.
    """
    scope = {**request.scope, 'path': quote(request.scope['path'])}
    return unquote(URL(scope=scope).path)


def _endpoint(app: ContractApp, template: str) -> Callable[[Request], Awaitable[Response]]:
    async def endpoint(request: Request) -> Response:
        body = await limited_body(request)
        if body is None:
            return _too_large()
        full = _path(request)
        # The root is whatever the route was mounted under -- a router
        # prefix, a mounted sub-app, a proxy's root_path -- and the contract's
        # path is the URL's last segments, as many as the template declares:
        # a path parameter never spans a '/'. Counted from the end rather
        # than searched for '/v1/', which a prefix or a key could also hold.
        at = len(full)
        for _ in range(template.count('/')):
            at = full.rindex('/', 0, at)
        contract_request = ContractRequest(
            method=request.method, path=full[at:], root=full[:at],
            query_string=request.scope['query_string'].decode('utf-8', 'replace'),
            headers=Headers(request.headers.items()),
            body=body, scheme=request.url.scheme,
            host=request.headers.get('host', 'localhost'),
            # Whoever the router's dependencies authenticated: signed() leaves
            # the key id here, and so may any dependency of the project's own.
            identity=getattr(request.state, 'remote_caller', None))
        if app.asynchronous:
            # Awaited here, each plain call in Starlette's own threads.
            answer = await app.ahandle(contract_request, run_sync=run_in_threadpool)
        else:
            answer = await run_in_threadpool(app.handle, contract_request)
        return Response(content=answer.body, status_code=answer.status,
                        headers=dict(answer.all_headers()))
    return endpoint


def _described(operation: Mapping[str, Any], path_parameters: Sequence[Any],
               document: Mapping[str, Any]) -> dict[str, Any]:
    """The operation as ``remote export`` writes it, with every ``$ref`` inlined.

    Inlined because a router has no say over the app's ``components``, and a
    reference to a schema the document does not hold is an invalid document.
    """
    described: dict[str, Any] = {
        'parameters': list(path_parameters) + list(operation.get('parameters', [])),
        'responses': operation['responses'],
    }
    if 'requestBody' in operation:
        described['requestBody'] = operation['requestBody']
    for key in ('x-remote-idempotent',):
        if key in operation:
            described[key] = operation[key]
    return _inline(copy.deepcopy(described), document['components']['schemas'])


def _inline(value: Any, schemas: Mapping[str, Any]) -> Any:
    if isinstance(value, dict):
        reference = value.get('$ref')
        if isinstance(reference, str) and reference.startswith('#/components/schemas/'):
            return _inline(copy.deepcopy(schemas[reference.rsplit('/', 1)[-1]]), schemas)
        return {key: _inline(item, schemas) for key, item in value.items()}
    if isinstance(value, list):
        return [_inline(item, schemas) for item in value]
    return value


# --- WHO IS CALLING --------------------------------------------------------------

def signed(keys: Any = None, max_age: float | None = None,
           nonce_store: Any = None) -> Callable[[Request], Awaitable[str | None]]:
    """A dependency that requires the framework's HMAC signature, as ``serving.signed()``.

    ``contract_router(Inventory, stores, dependencies=[Depends(signed())])``,
    or on any route of the app. ``keys`` defaults to
    ``REMOTE_MODEL_SIGNING_KEYS``; the caller -- the key id it signed with --
    is left in ``request.state.remote_caller``. A missing or bad signature is
    a 401. The ASGI and WSGI doors had this and FastAPI did not, so every
    FastAPI service wrote its own, reading the body by hand.
    """
    from fastapi import HTTPException, Request

    from .exceptions import SecurityError
    from .handler import HandlerError
    from .serving import signed as door_signed
    authenticate = door_signed(keys=keys, max_age=max_age, nonce_store=nonce_store)

    async def dependency(request: Request) -> str | None:
        body = await limited_body(request)     # kept for the route, as Starlette does
        if body is None:
            from .serving import max_body_size
            raise HTTPException(status_code=413, detail=(
                f'The request body is larger than {max_body_size()} bytes, the most this '
                f'service reads.'))
        try:
            request.state.remote_caller = authenticate(ContractRequest(
                method=request.method, path=_path(request),
                # As it arrived: request.url.query ends at a "#", and the
                # route's own request.query_params does not.
                query_string=request.scope['query_string'].decode('latin-1'),
                headers=Headers(request.headers.items()), body=body,
                # Verified already by the ASGI signature middleware in front of
                # the app: checking again would find the nonce spent and refuse
                # a good request as a replay, as soon as both share a nonce
                # store -- the one the guide asks for behind several workers.
                signed_by=getattr(request.state, SIGNED_BY_STATE, None)))
        except SecurityError as error:
            from .observability import REFUSED_METRIC, count
            count(REFUSED_METRIC, {'reason': 'signature'})
            raise HTTPException(status_code=401, detail=str(error))
        except HandlerError as error:       # the shared nonce store did not answer
            from .serving import refusal_headers
            raise HTTPException(status_code=error.status, detail=str(error),
                                headers=dict(refusal_headers(error)))
        return request.state.remote_caller
    return dependency


def bearer(*, issuer: str, audience: Any, jwks_url: str | None = None,
           secret: Any = None, algorithms: Any = None, leeway: float | None = None,
           subject: str = 'sub', **key_set_options: Any,
           ) -> Callable[[Request], Awaitable[str]]:
    """A dependency that requires a bearer token from ``issuer``.

    ``app.include_router(router, dependencies=[Depends(bearer(issuer=...,
    audience=..., jwks_url=...))])``, or on any route. The caller -- a
    :class:`~remote_framework.bearer.Principal`, the token's subject with its
    claims -- is left in ``request.state.remote_caller``. A missing or bad
    token is a 401 with ``WWW-Authenticate``; an identity provider whose keys
    cannot be fetched, a 503. What the shop's gateway wrote by hand.
    """
    from fastapi import HTTPException, Request

    from .bearer import DEFAULT_LEEWAY, BearerVerifier
    from .exceptions import SecurityError
    from .handler import HandlerError
    from .serving import challenge_headers, refusal_headers
    verifier = BearerVerifier(issuer=issuer, audience=audience, jwks_url=jwks_url,
                              secret=secret, algorithms=algorithms,
                              leeway=DEFAULT_LEEWAY if leeway is None else leeway,
                              subject=subject, **key_set_options)

    def dependency(request: Request) -> str:
        # Not async: fetching the key set blocks, and FastAPI runs a plain
        # dependency in its thread pool rather than on the loop.
        try:
            request.state.remote_caller = verifier.verify(
                request.headers.get('authorization'))
        except SecurityError as error:
            from .observability import REFUSED_METRIC, count
            count(REFUSED_METRIC, {'reason': 'authentication'})
            raise HTTPException(status_code=401, detail=str(error),
                                headers=dict(challenge_headers(error)))
        except HandlerError as error:       # the identity provider did not answer
            raise HTTPException(status_code=error.status, detail=str(error),
                                headers=dict(refusal_headers(error)))
        caller: str = request.state.remote_caller
        return caller
    return dependency       # type: ignore[return-value]


# --- ANSWERING FOR ANOTHER SERVICE -------------------------------------------------

def install_error_handlers(app: _App) -> _App:
    """Answer the generated client's errors from the app's own routes.

    A route that calls another service and lets its error escape gets a 500
    from FastAPI. With these handlers: the other service's 400 is a 400 with
    its errors by field, its 404 a 404, its 409 a 409; down, out of time,
    cut by the breaker or over its rate limit, a 503 or 504; anything else -- it refused this
    service's credentials -- a 502. What every route of the shop's front
    wrote by hand. The contract's own routes need none of
    this: a hook or an action's dependency errors are answered by the handler.
    """
    from fastapi.responses import JSONResponse

    from .inbound import remote_error_answer, remote_error_kinds

    async def handler(request: Request, error: Exception) -> JSONResponse:
        # Registered only for the kinds remote_error_answer answers.
        status, body, headers = cast('Refusal', remote_error_answer(error))
        return JSONResponse(status_code=status, content=body, headers=dict(headers))

    for kind in remote_error_kinds():
        app.add_exception_handler(kind, handler)
    return app


# --- CALLING A CONTRACT FROM A ROUTE --------------------------------------------

_CLIENTS: dict[ServiceSpec, Any] = {}


@overload
def remote_client(service: 'type[_C]', backend: Any = None) -> 'Callable[[], _C]': ...  # type: ignore[overload-overlap]  # typed: first
@overload
def remote_client(service: type | ServiceSpec,
                  backend: Any = None) -> 'Callable[[], ServiceClient]': ...
def remote_client(service: Any, backend: Any = None) -> Callable[[], Any]:
    """A FastAPI dependency giving the service's generated client, async.

    With the typed client ``remote export --client`` wrote instead of the
    service, ``remote_client(CatalogClient)``, the route's parameter has its types.

    One client per service and process, over the awaitable backend
    ``REMOTE_SERVICES[<name>]`` asks for -- ``AsyncHttpBackend``, or the gRPC
    one for a ``grpc(s)://`` url -- unless ``backend`` is given.
    Close them on shutdown with :func:`close_clients`.
    """
    spec = service if isinstance(service, ServiceSpec) else contract_of(service)

    def dependency() -> Any:
        client = _CLIENTS.get(spec)
        if client is None:
            # HTTP or gRPC, as REMOTE_SERVICES says.
            from .client import backend_for
            from .client import client as make_client
            chosen = backend if backend is not None else backend_for(
                service, asynchronous=True)
            client = _CLIENTS.setdefault(spec, make_client(service, backend=chosen))
        return client
    return dependency


async def close_clients() -> None:
    """Close every client :func:`remote_client` opened. Call it from the app's lifespan."""
    while _CLIENTS:
        _, client = _CLIENTS.popitem()
        close = getattr(client.backend, 'aclose', None)
        if close is not None:
            await close()


__all__ = ['bearer', 'close_clients', 'contract_router', 'install_error_handlers',
           'remote_client', 'signed']
