"""Serving a contract over HTTP without a web framework: what ASGI and WSGI share.

:mod:`remote_framework.asgi` and :mod:`remote_framework.wsgi` are thin doors:
each turns its protocol's request into a :class:`Request`, hands it to a
:class:`ContractApp`, and writes the :class:`Response` back. Everything else
is here, once:

- **Routing** by the REST binding (ADR-005): ``/v1/productos/`` and
  ``/v1/productos/{pk}/``; a 405 with ``Allow`` for an operation the contract
  does not declare, a 404 for anything else.
- **Authentication is not optional.** A door serves whoever reaches it, so
  one has to be told how to know who that is (``authenticate=``) or told, in
  so many words, that it serves anyone (``anonymous=True``). A door built
  with neither refuses to start: an unauthenticated service that nobody
  decided should be unauthenticated is the failure this library exists to
  prevent. :func:`signed` builds an ``authenticate`` that checks the HMAC
  signature of :mod:`remote_framework.signing`, with the body in hand.
- **The ambient context** the Django middlewares install: the deadline (the
  tighter of the caller's and ``REMOTE_MODEL_DEADLINE``), the correlation id
  (echoed back), the caller's trace, and tenant and user from headers only
  when ``REMOTE_MODEL_TRUST_IDENTITY_HEADERS`` says a gateway vouches for
  them.

The rules of the resource itself are the
:class:`~remote_framework.handler.ResourceHandler`'s (ADR-013). ADR-014 has the
reasoning for this module.
"""

import contextlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode

from .binding.rest import HEALTH_PATH, QueryRefused, parse_list
from .config import SETTINGS
from .context import (
    CORRELATION_HEADER,
    TENANT_HEADER,
    USER_HEADER,
    calling_as,
    current_context,
    reset_context,
    set_context,
)
from .contract import ServiceSpec, contract_of
from .deadlines import DEADLINE_HEADER, Deadline, deadline, parse_deadline_header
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
from .observability import get_instrumentation
from .openapi import collection_path

logger = logging.getLogger('remote_framework.server')


class Headers(dict):
    """Request headers, looked up without regard to case."""

    def __init__(self, pairs=()):
        super().__init__((name.lower(), value) for name, value in pairs)

    def get(self, name, default=None):
        return super().get(name.lower(), default)

    def __getitem__(self, name):
        return super().__getitem__(name.lower())

    def __contains__(self, name):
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

    @property
    def full_path(self):
        """Mount point, path and query string: what the caller sent and signed.

        Not the routed path alone. The client signs the URL it requested, and
        a signature checked against the path under the mount point would fail
        for every app that is not mounted at the root.
        """
        path = self.root + self.path
        return f'{path}?{self.query_string}' if self.query_string else path

    def url(self, query_string):
        query = f'?{query_string}' if query_string else ''
        return f'{self.scheme}://{self.host}{self.root}{self.path}{query}'


@dataclass
class Response:
    """What a door writes back: a status, headers, and a JSON body or none."""

    status: int
    data: object = None
    headers: list = field(default_factory=list)

    @property
    def body(self):
        if self.status == 204 or self.data is None:
            return b''
        return json.dumps(self.data, ensure_ascii=False).encode('utf-8')

    def all_headers(self):
        headers = list(self.headers)
        if self.body:
            headers.append(('Content-Type', 'application/json'))
        headers.append(('Content-Length', str(len(self.body))))
        return headers


_REASONS = {200: 'OK', 201: 'Created', 204: 'No Content', 400: 'Bad Request',
            401: 'Unauthorized', 404: 'Not Found', 405: 'Method Not Allowed',
            415: 'Unsupported Media Type', 500: 'Internal Server Error'}


def reason(status):
    return _REASONS.get(status, 'Unknown')


def signed(keys=None, max_age=None, nonce_store=None):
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

    def authenticate(request):
        return verifier.verify(request.method, request.full_path,
                               request.headers, request.body)
    return authenticate


#: The header a client sends a write's key in (draft-ietf-httpapi-idempotency-key-header).
IDEMPOTENCY_HEADER = 'Idempotency-Key'


def _once(request):
    """What a write needs to run once: its ``Idempotency-Key``, and who sent it."""
    return {'idempotency_key': request.headers.get(IDEMPOTENCY_HEADER),
            'caller': request.identity}


class ContractApp:
    """A contract, served over a :class:`~remote_framework.handler.Store` per resource.

    ``stores`` maps each resource's name to its store, and is checked as
    ``serve()`` checks its querysets: a resource without one, or one for a
    resource that does not exist, refuses to start.
    """

    def __init__(self, service, stores, authenticate=None, anonymous=False, actions=None,
                 hooks=None, idempotency=True):
        spec = service if isinstance(service, ServiceSpec) else contract_of(service)
        if not isinstance(spec, ServiceSpec):
            raise ConfigurationError(f'{service!r} is a resource; serve the service')
        problems = []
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
        problems += [f'hooks for {name}: no resource of {spec.name} {spec.version} has '
                     f'that name. It has {", ".join(names)}'
                     for name in sorted(set(hooks or {}) - set(names))]
        if problems:
            raise ConfigurationError(
                f'{spec.name} {spec.version} cannot be served: ' + '; '.join(problems))

        self.spec = spec
        self.authenticate = authenticate
        #: Resource name -> its handler: what another door (gRPC) serves through.
        self.handlers = {}
        self._collections, self._items, self._actions = {}, [], []
        # One per door, so repeats are recognised whichever resource they hit;
        # the handler scopes each key by resource, operation and caller.
        kept = store_for(idempotency)
        for resource in spec.resources:
            handler = ResourceHandler(resource, stores[resource.name],
                                      actions=(actions or {}).get(resource.name),
                                      hooks=(hooks or {}).get(resource.name),
                                      idempotency=kept)
            self.handlers[resource.name] = handler
            collection = collection_path(spec, resource)
            self._collections[collection] = handler
            self._items.append((re.compile(re.escape(collection) + r'([^/]+)/$'),
                                handler))
            self._actions.append((re.compile(re.escape(collection) + r'([^/]+)/([^/]+)/$'),
                                  handler))

    # --- the request ---

    def handle(self, request):
        """The :class:`Response` to ``request``. Never raises."""
        try:
            return self._handle(request)
        except Exception:
            # Logged here and nowhere else; the answer says nothing a caller
            # could use to learn about the server.
            logger.exception('Unhandled error serving %s %s', request.method,
                             request.path)
            return Response(500, {'detail': 'Internal server error.'})

    def health(self):
        """What ``GET <mount>/_health`` answers: the service is up, and which it is."""
        return {'status': 'ok', 'service': self.spec.name, 'version': self.spec.version}

    def _handle(self, request):
        # Before authentication: an orchestrator's liveness probe cannot sign,
        # and the answer says nothing the OpenAPI document does not.
        if request.path == HEALTH_PATH and request.method in ('GET', 'HEAD'):
            return Response(200, self.health())
        if self.authenticate is not None:
            try:
                request.identity = self.authenticate(request)
            except SecurityError as error:
                logger.warning('Refused %s %s: %s', request.method, request.path,
                               error)
                return Response(401, {'detail': str(error)})
            except HandlerError as error:
                # A shared nonce store that cannot answer: refused, and said
                # so, rather than a 500 or a request served without the check.
                logger.error('Refused %s %s: %s', request.method, request.path, error)
                return Response(error.status, {'detail': str(error)})

        # The caller a contract's `callers=` is checked against: what this
        # door authenticated, or what the framework in front of it did (a
        # FastAPI dependency) -- never a header.
        with self.ambient(request) as context, calling_as(request.identity):
            response = self._route(request)
        header = _setting('REMOTE_MODEL_CORRELATION_HEADER', CORRELATION_HEADER)
        if header:
            response.headers.append((header, context.correlation_id))
        response.headers.extend(deprecation_headers(self.spec))
        return response

    @contextlib.contextmanager
    def ambient(self, request):
        """What a call runs under, in any door: the request context (correlation
        id, the authenticated caller, a trusted tenant), the caller's trace, and
        the tighter of its deadline and this service's own. Yields the context.
        """
        context = current_context().merge(
            correlation_id=(request.headers.get(_setting(
                'REMOTE_MODEL_CORRELATION_HEADER', CORRELATION_HEADER))
                or uuid.uuid4().hex),
            user_id=_user(request), tenant=_tenant(request))
        token = set_context(context)
        try:
            with get_instrumentation().extract(request.headers):
                budget = _deadline(request)
                if budget is None:
                    yield context
                else:
                    with deadline(budget):
                        yield context
        finally:
            reset_context(token)

    def _route(self, request):
        handler = self._collections.get(request.path)
        if handler is not None:
            allowed = [method for method, operation in
                       (('GET', 'list'), ('POST', 'create'))
                       if operation in handler.resource.operations]
            return self._call(request, handler, None, allowed)
        for pattern, handler in self._items:
            match = pattern.match(request.path)
            if match:
                ops = handler.resource.operations
                allowed = [method for method, operation in
                           (('GET', 'get'), ('PUT', 'update'), ('PATCH', 'update'),
                            ('DELETE', 'delete')) if operation in ops]
                return self._call(request, handler, match.group(1), allowed)
        for pattern, handler in self._actions:
            match = pattern.match(request.path)
            if match and match.group(2) in {a.name for a in handler.resource.actions}:
                return self._act(request, handler, match.group(1), match.group(2))
        return Response(404, {'detail': 'Not found.'})

    def _act(self, request, handler, key, name):
        if request.method != 'POST':
            return Response(405, {'detail': f'Method "{request.method}" not allowed.'},
                            [('Allow', 'POST')])
        body = None
        if request.body:
            body = _json_body(request)
            if isinstance(body, Response):
                return body
        try:
            result = handler.act(key, name, body, **_once(request))
        except InvalidInput as error:
            return Response(400, error.errors)
        except NotFound as error:
            return Response(404, {'detail': str(error)})
        except HandlerError as error:
            return Response(error.status, {'detail': str(error)})
        return Response(204) if result is None else Response(200, result)

    def _call(self, request, handler, key, allowed):
        if request.method not in allowed:
            return Response(405, {'detail': f'Method "{request.method}" not allowed.'},
                            [('Allow', ', '.join(allowed))])
        try:
            if request.method == 'GET' and key is None:
                return self._list(request, handler)
            if request.method == 'GET':
                return Response(200, handler.get(key))
            if request.method == 'DELETE':
                handler.delete(key)
                return Response(204)
            body = _json_body(request)
            if isinstance(body, Response):
                return body
            if request.method == 'POST':
                return Response(201, handler.create(body, **_once(request)))
            return Response(200, handler.update(key, body,
                                                partial=request.method == 'PATCH'))
        except (InvalidInput, QueryRefused) as error:
            return Response(400, error.errors)
        except NotFound as error:
            return Response(404, {'detail': str(error)})
        except ContractViolation as error:
            return Response(500, {'detail': str(error)})
        except HandlerError as error:
            return Response(error.status, {'detail': str(error)})

    def _list(self, request, handler):
        parameters = {}
        for name, value in parse_qsl(request.query_string, keep_blank_values=True):
            parameters.setdefault(name, []).append(value)
        page = handler.list(parse_list(handler.resource, list(parameters.items())))
        return Response(200, {
            'count': page.count,
            'next': _link(request, parameters, page.limit, page.offset + page.limit)
            if page.has_next else None,
            'previous': _link(request, parameters, page.limit, page.offset - page.limit)
            if page.has_previous else None,
            'results': page.records,
        })


# --- helpers -----------------------------------------------------------------

def _setting(name, default):
    return SETTINGS.get_value(name, default=default)


def _trusted(request, setting, default):
    if not _setting('REMOTE_MODEL_TRUST_IDENTITY_HEADERS', False):
        return None
    return request.headers.get(_setting(setting, default)) or None


def _user(request):
    # What this process authenticated wins over any header.
    if isinstance(request.identity, str) and request.identity:
        return request.identity
    return _trusted(request, 'REMOTE_MODEL_USER_HEADER', USER_HEADER)


def _tenant(request):
    return _trusted(request, 'REMOTE_MODEL_TENANT_HEADER', TENANT_HEADER)


def _deadline(request):
    """The tighter of the caller's budget and this service's own, or ``None``."""
    inbound = parse_deadline_header(request.headers.get(
        _setting('REMOTE_MODEL_DEADLINE_HEADER', DEADLINE_HEADER)))
    local = _setting('REMOTE_MODEL_DEADLINE', None)
    if inbound is None:
        return None if local is None else Deadline.after(float(local))
    if local is None:
        return inbound
    return min((inbound, Deadline.after(float(local))), key=lambda d: d.remaining())


def _json_body(request):
    content_type = request.headers.get('content-type', '').split(';')[0].strip().lower()
    if content_type != 'application/json':
        return Response(415, {'detail': f'Unsupported media type "{content_type}" in '
                                        f'request. The binding is JSON.'})
    try:
        return json.loads(request.body.decode('utf-8') or 'null')
    except (UnicodeDecodeError, ValueError) as error:
        return Response(400, {'detail': f'JSON parse error - {error}'})


def _link(request, parameters, limit, offset):
    query = {name: values[-1] for name, values in parameters.items()}
    query['limit'] = str(limit)
    if offset > 0:
        query['offset'] = str(offset)
    else:
        query.pop('offset', None)
    return request.url(urlencode(query))


__all__ = ['ContractApp', 'Headers', 'Request', 'Response', 'signed']
