"""FastAPI: serve a contract as an ``APIRouter``, and call one through ``Depends``.

::

    from fastapi import Depends, FastAPI
    from remote_framework.fastapi import contract_router, remote_client

    app = FastAPI()
    app.include_router(
        contract_router(Catalogo, {'Producto': store}, dependencies=[Depends(api_key)]),
        prefix='/api')

    @app.get('/escaparate')
    async def escaparate(catalogo=Depends(remote_client(Catalogo))):
        return [p.nombre async for p in catalogo.Producto.objects.filter(activo=True)]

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
authenticate, or ``anonymous=True``. ADR-023 has the reasoning.
"""

import copy

try:
    from fastapi import APIRouter, Request, Response
    from starlette.concurrency import run_in_threadpool
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.fastapi needs FastAPI, which is not installed. Install the "
        "fastapi extra: pip install 'remote-framework[fastapi]'") from error

from .binding.rest import HEALTH_PATH
from .contract import ServiceSpec, contract_of
from .exceptions import ConfigurationError
from .openapi import to_openapi
from .serving import ContractApp, Headers
from .serving import Request as ContractRequest


def contract_router(service, stores, dependencies=None, anonymous=False, actions=None, hooks=None,
                    tags=None, idempotency=True):
    """An ``APIRouter`` serving ``service`` over ``stores`` (resource name -> Store).

    ``dependencies`` are FastAPI dependencies run before every route -- where
    authentication goes. Without them, ``anonymous=True`` has to say that the
    router serves anyone. ``actions`` maps a resource name to its action
    implementations (ADR-018).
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
                      idempotency=idempotency)
    document = to_openapi(spec)
    # The dependencies go on each contract route and not on the router, so
    # that the liveness route below stays reachable by a probe that cannot
    # authenticate.
    router = APIRouter(tags=tags)
    router.add_api_route(HEALTH_PATH, lambda: app.health(), methods=['GET'],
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


def _endpoint(app, template):
    async def endpoint(request: Request):
        full = request.url.path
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
            query_string=request.url.query, headers=Headers(request.headers.items()),
            body=await request.body(), scheme=request.url.scheme,
            host=request.headers.get('host', 'localhost'),
            # Whoever the router's dependencies authenticated: signed() leaves
            # the key id here, and so may any dependency of the project's own.
            identity=getattr(request.state, 'remote_caller', None))
        answer = await run_in_threadpool(app.handle, contract_request)
        return Response(content=answer.body, status_code=answer.status,
                        headers=dict(answer.all_headers()))
    return endpoint


def _described(operation, path_parameters, document):
    """The operation as ``remote export`` writes it, with every ``$ref`` inlined.

    Inlined because a router has no say over the app's ``components``, and a
    reference to a schema the document does not hold is an invalid document.
    """
    described = {
        'parameters': list(path_parameters) + list(operation.get('parameters', [])),
        'responses': operation['responses'],
    }
    if 'requestBody' in operation:
        described['requestBody'] = operation['requestBody']
    for key in ('x-remote-idempotent',):
        if key in operation:
            described[key] = operation[key]
    return _inline(copy.deepcopy(described), document['components']['schemas'])


def _inline(value, schemas):
    if isinstance(value, dict):
        reference = value.get('$ref')
        if isinstance(reference, str) and reference.startswith('#/components/schemas/'):
            return _inline(copy.deepcopy(schemas[reference.rsplit('/', 1)[-1]]), schemas)
        return {key: _inline(item, schemas) for key, item in value.items()}
    if isinstance(value, list):
        return [_inline(item, schemas) for item in value]
    return value


# --- WHO IS CALLING --------------------------------------------------------------

def signed(keys=None, max_age=None, nonce_store=None):
    """A dependency that requires the framework's HMAC signature, as ``serving.signed()``.

    ``contract_router(Inventario, stores, dependencies=[Depends(signed())])``,
    or on any route of the app. ``keys`` defaults to
    ``REMOTE_MODEL_SIGNING_KEYS``; the caller -- the key id it signed with --
    is left in ``request.state.remote_caller``. A missing or bad signature is
    a 401. The ASGI and WSGI doors had this and FastAPI did not, so every
    FastAPI service wrote its own, reading the body by hand (HALLAZGOS H-07).
    """
    from fastapi import HTTPException, Request

    from .exceptions import SecurityError
    from .handler import HandlerError
    from .serving import signed as door_signed
    authenticate = door_signed(keys=keys, max_age=max_age, nonce_store=nonce_store)

    async def dependency(request: Request):
        body = await request.body()        # Starlette keeps it for the route
        try:
            request.state.remote_caller = authenticate(ContractRequest(
                method=request.method, path=request.url.path,
                query_string=request.url.query,
                headers=Headers(request.headers.items()), body=body))
        except SecurityError as error:
            raise HTTPException(status_code=401, detail=str(error))
        except HandlerError as error:       # the shared nonce store did not answer
            raise HTTPException(status_code=error.status, detail=str(error))
        return request.state.remote_caller
    return dependency


# --- ANSWERING FOR ANOTHER SERVICE -------------------------------------------------

def install_error_handlers(app):
    """Answer the generated client's errors from the app's own routes.

    A route that calls another service and lets its error escape gets a 500
    from FastAPI. With these handlers: the other service's 400 is a 400 with
    its errors by field, its 404 a 404, its 409 a 409; down, out of time or
    cut by the breaker, a 503 or 504; anything else -- it refused this
    service's credentials -- a 502. What every route of the shop's front
    wrote by hand (HALLAZGOS H-18). The contract's own routes need none of
    this: a hook or an action's dependency errors are answered by the handler.
    """
    from fastapi.responses import JSONResponse

    from .deadlines import DeadlineExceeded
    from .exceptions import (
        RemoteAPIError,
        RemoteConflict,
        RemoteConnectionError,
        RemoteNotFound,
        RemoteServerError,
        RemoteTimeout,
        RemoteValidationError,
    )
    from .resilience import CircuitOpen

    def answer(status, detail):
        async def handler(request, error):
            body = detail(error) if callable(detail) else {'detail': detail}
            return JSONResponse(status_code=status, content=body)
        return handler

    def by_field(error):
        errors = error.error_dict
        return {'detail': errors if isinstance(errors, dict) and errors else str(error)}

    for kind, status, detail in (
            (RemoteValidationError, 400, by_field),
            (RemoteNotFound, 404, 'Not found.'),
            (RemoteConflict, 409, lambda e: {'detail': str(e)}),
            (RemoteTimeout, 504, 'A service this one depends on did not answer in time.'),
            (DeadlineExceeded, 504, 'The request ran out of time.'),
            (RemoteConnectionError, 503, 'A service this one depends on is unavailable.'),
            (RemoteServerError, 503, 'A service this one depends on is unavailable.'),
            (CircuitOpen, 503, 'A service this one depends on is unavailable.'),
            (RemoteAPIError, 502, 'A service this one depends on refused the request.')):
        app.add_exception_handler(kind, answer(status, detail))
    return app


# --- CALLING A CONTRACT FROM A ROUTE --------------------------------------------

_CLIENTS = {}


def remote_client(service, backend=None):
    """A FastAPI dependency giving the service's generated client, async.

    One client per service and process, over the awaitable backend
    ``REMOTE_SERVICES[<name>]`` asks for -- ``AsyncHttpBackend``, or the gRPC
    one for a ``grpc(s)://`` url -- unless ``backend`` is given.
    Close them on shutdown with :func:`close_clients`.
    """
    spec = service if isinstance(service, ServiceSpec) else contract_of(service)

    def dependency():
        client = _CLIENTS.get(spec)
        if client is None:
            # HTTP or gRPC, as REMOTE_SERVICES says (ADR-025).
            from .client import backend_for
            from .client import client as make_client
            chosen = backend if backend is not None else backend_for(
                service, asynchronous=True)
            client = _CLIENTS.setdefault(spec, make_client(service, backend=chosen))
        return client
    return dependency


async def close_clients():
    """Close every client :func:`remote_client` opened. Call it from the app's lifespan."""
    while _CLIENTS:
        _, client = _CLIENTS.popitem()
        close = getattr(client.backend, 'aclose', None)
        if close is not None:
            await close()


__all__ = ['close_clients', 'contract_router', 'install_error_handlers', 'remote_client',
           'signed']
