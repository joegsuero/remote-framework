"""The gRPC door: a contract served over gRPC, from the same stores.

    server = grpc_server(Inventory, {'Stock': store}, '0.0.0.0:9002',
                         authenticate=signed(), actions=ACTIONS)

or, into a ``grpc.Server`` of your own, ``server.add_generic_rpc_handlers(
grpc_handlers(...))``. With ``grpc.aio``, give the server a
``migration_thread_pool``: the handlers are synchronous, as the stores are.

Nothing about a resource is decided here. The door builds the same
:class:`~remote_framework.serving.ContractApp` the HTTP doors build -- with its
refusal to start undecided about authentication, or with a store missing --
and serves each method through its ``ResourceHandler``. A list is read with
the REST binding's own ``parse_list``: the request's filter fields become the
query string a client would have sent, and are checked identically. So the
two transports cannot disagree about what a contract allows.

- **Authentication** is ``authenticate(request)``, as at the HTTP doors, with a
  request whose method is ``POST``, whose path is the method's
  (``/inventory.v1.Inventory/ReserveStock``) and whose body is the
  message's bytes. ``serving.signed()`` works unchanged, and the signature
  covers the method called and the message.
- **Context, trace, deadline**: the call runs under ``ContractApp.ambient``.
  The deadline is the tightest of gRPC's own timeout, the framework's header
  and ``REMOTE_MODEL_DEADLINE``.
- **Errors**: 404 -> ``NOT_FOUND``; 400 -> ``INVALID_ARGUMENT``, with the
  errors by field as JSON in the ``remote-errors`` trailing metadata, and as the
  ``google.rpc.BadRequest`` that clients of other libraries read; 409 -> ``ABORTED``; any other status by the table below; a contract violation or an
  unexpected error -> ``INTERNAL``, whose detail says nothing more.
- **Health**: ``grpc.health.v1.Health/Check``, the standard protocol, answered
  without authentication -- what Kubernetes' native gRPC probes call. With no
  service name it says the process is up, as ``/_health`` does, for a liveness
  probe; with the service's (``inventory.v1.Inventory``) it says whether its
  stores answer, as ``/_ready`` does, for a readiness probe. Neither waits for
  a thread of the pool the calls run in.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Callable, Mapping
from concurrent import futures
from typing import TYPE_CHECKING, Any, cast

try:
    import grpc
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.grpc_server serves contracts with grpcio, which is not "
        "installed. Install the grpc extra: pip install 'remote-framework[grpc]'"
    ) from error

from .binding import standard
from .binding.protobuf import binding
from .binding.rest import QueryRefused, parse_list
from .config import SETTINGS
from .context import CORRELATION_HEADER, calling_as
from .contract import BATCHED
from .deadlines import DEADLINE_HEADER
from .effects import run_blocking
from .exceptions import ConfigurationError, SecurityError
from .handler import BusinessError, HandlerError, InvalidInput, NotFound, deprecation_headers
from .observability import current_server_span
from .openapi import filter_parameters
from .serving import (
    ContractApp,
    Headers,
    Request,
    _once,
    django_connections,
    only_updates,
    retry_after_seconds,
)
from .tls import RotationWatcher, read_material
from .usage import READS_HEADER
from .wire import UNCHANGED_HEADER

if TYPE_CHECKING:
    from .binding.protobuf import ProtobufBinding
    from .contract import ActionSpec, ResourceSpec
    from .handler import ResourceHandler

    class GrpcServer(grpc.Server):
        """What :func:`grpc_server` returns: a started ``grpc.Server`` that knows its port."""

        port: int

logger = logging.getLogger(__name__)

#: Trailing metadata holding the errors by field of an INVALID_ARGUMENT, as JSON.
ERRORS_METADATA = 'remote-errors'

#: Trailing metadata holding a declared business error, as JSON: its status,
#: code and values. The gRPC code says the family; this says which error it is.
ERROR_METADATA = 'remote-error'

#: The handler's HTTP statuses, as gRPC codes; and back, in the backend.
CODE_FOR_STATUS: dict[int, grpc.StatusCode] = {
    400: grpc.StatusCode.INVALID_ARGUMENT,
    422: grpc.StatusCode.FAILED_PRECONDITION,
    401: grpc.StatusCode.UNAUTHENTICATED,
    403: grpc.StatusCode.PERMISSION_DENIED,
    404: grpc.StatusCode.NOT_FOUND,
    405: grpc.StatusCode.UNIMPLEMENTED,
    409: grpc.StatusCode.ABORTED,
    429: grpc.StatusCode.RESOURCE_EXHAUSTED,
    500: grpc.StatusCode.INTERNAL,
    503: grpc.StatusCode.UNAVAILABLE,
    504: grpc.StatusCode.DEADLINE_EXCEEDED,
}


#: The status codes OpenTelemetry's gRPC conventions count as the server's fault.
_SERVER_FAULTS = frozenset({
    grpc.StatusCode.UNKNOWN, grpc.StatusCode.DEADLINE_EXCEEDED,
    grpc.StatusCode.UNIMPLEMENTED, grpc.StatusCode.INTERNAL,
    grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DATA_LOSS,
})


def _business_code(status: int) -> grpc.StatusCode:
    """The gRPC code of a business error: FAILED_PRECONDITION -- do not retry until
    something changes -- where ABORTED, a 409's, would invite a retry."""
    return {403: grpc.StatusCode.PERMISSION_DENIED, 404: grpc.StatusCode.NOT_FOUND,
            410: grpc.StatusCode.NOT_FOUND}.get(status, grpc.StatusCode.FAILED_PRECONDITION)


def answered_rpc(code: grpc.StatusCode) -> None:
    """Record the code a refused call was answered with, on its server span."""
    span = current_server_span()
    if span is None:
        return
    span.set_attribute('rpc.grpc.status_code', code.value[0])
    if code in _SERVER_FAULTS:
        span.set_error(code.name)


#: Trailing metadata on a refusal a dependency of this service caused:
#: the gRPC form of ``X-Remote-Dependency: failed``.
DEPENDENCY_METADATA = 'x-remote-dependency'

#: Trailing metadata on a refusal that goes away by waiting, in seconds: the
#: gRPC form of ``Retry-After``.
RETRY_METADATA = 'retry-after'


class _Refused(Exception):
    def __init__(self, code: grpc.StatusCode, detail: str, errors: Any = None,
                 dependency: bool = False, business: BusinessError | None = None,
                 retry_after: float | None = None) -> None:
        super().__init__(detail)
        self.code, self.detail, self.errors = code, detail, errors
        self.business = business
        self.dependency = dependency
        self.retry_after = retry_after


#: Bytes of trailing metadata that reach any client. Past 8 KB, gRPC's own limit in C
#: and in Java, the client drops the answer and reports RESOURCE_EXHAUSTED instead, as
#: if it had called too often. The rest of them is for the names and the status.
METADATA_ROOM = 7 * 1024
#: Of which, the most for the errors by field in the library's own metadata, and for
#: the text of the status when it is the same errors in a sentence.
ERRORS_ROOM = 4 * 1024
TEXT_ROOM = 512


def _told(refused: _Refused, package: str) -> tuple[str, tuple[tuple[str, Any], ...]]:
    """What a refusal says: the text of the status, and the trailing metadata.

    Each thing twice, in the metadata the clients of this library read and in the
    ``google.rpc.Status`` that the others do.
    """
    trailing: list[tuple[str, Any]] = []
    details: list[Any] = []
    errors, business = refused.errors, refused.business
    text = _cut(refused.detail, TEXT_ROOM if errors is not None else ERRORS_ROOM)
    if errors is not None:
        trailing.append((ERRORS_METADATA, json.dumps(
            _first(errors, ERRORS_ROOM, lambda some: len(json.dumps(some, default=str))),
            default=str)))
    if business is not None:
        trailing.append((ERROR_METADATA, json.dumps(
            {'status': business.status, 'code': business.code, 'data': business.data})))
        details.append(standard.error_info(business.code, package, business.data))
    if refused.dependency:
        trailing.append((DEPENDENCY_METADATA, 'failed'))
    if refused.retry_after is not None:
        trailing.append((RETRY_METADATA, retry_after_seconds(refused.retry_after)))
        details.append(standard.retry_info(float(retry_after_seconds(refused.retry_after))))
    room = METADATA_ROOM - _sent(text) - sum(len(value) for _, value in trailing)
    if errors is not None:
        # Binary metadata travels in base64, and the status repeats its text.
        details.append(standard.bad_request(_first(
            errors, room * 3 // 4 - len(text.encode()) - 64,
            lambda some: standard.bad_request(some).ByteSize())))
    if details:
        status = standard.status(refused.code.value[0], text, details)
        if len(status) * 4 // 3 <= room:
            trailing.append((standard.DETAILS_METADATA, status))
    return text, tuple(trailing)


def _sent(text: str) -> int:
    """The bytes the text of a status takes, in which gRPC escapes what is not ASCII."""
    return sum(1 if 32 <= byte < 127 and byte != 37 else 3 for byte in text.encode())


def _cut(text: str, room: int) -> str:
    if _sent(text) <= room:
        return text
    while _sent(text) > room - 3:
        text = text[:len(text) * 9 // 10]
    return text + '...'


def _first(errors: Any, room: int, size: Callable[[Any], int]) -> Any:
    """Those of ``errors`` that fit in ``room``, and how many did not."""
    if not isinstance(errors, Mapping) or size(errors) <= room:
        return errors
    kept: dict[str, Any] = {}
    room -= 100                         # for the line that counts the others
    for field, texts in errors.items():
        room -= size({field: texts})
        if room < 0:
            break
        kept[field] = texts
    more = f'and {len(errors) - len(kept)} more, left out of an answer too long for gRPC'
    kept['non_field_errors'] = [*kept.get('non_field_errors', []), more]
    return kept


def grpc_handlers(service: Any, stores: Mapping[str, Any],
                  authenticate: Callable[[Request], Any] | None = None, anonymous: bool = False,
                  actions: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
                  hooks: Mapping[str, Any] | None = None, lock: Any = None,
                  health: bool = True,
                  idempotency: Any = True,
                  scopes: Mapping[str, Mapping[str, Callable[[], Any]]] | None = None,
                  limits: Any = True, reflection: bool = False) -> tuple[grpc.GenericRpcHandler, ...]:
    """The ``GenericRpcHandler``s serving ``service``: its methods, and health.

    ``reflection=True`` also tells whoever reaches the port what the contract is, for
    ``grpcurl`` and its like (:mod:`~remote_framework.grpc_reflection`).
    """
    app = ContractApp(service, stores, authenticate=authenticate, anonymous=anonymous,
                      actions=actions, hooks=hooks, idempotency=idempotency, scopes=scopes,
                      limits=limits)
    # grpcio's server runs each call in a thread of its pool, with no loop.
    app.refuse_without_a_loop('grpc_server()')
    door = _Door(app, binding(service, lock))
    handlers = [door.handler()]
    if health:
        handlers.append(_health_handler(door.binding.service, _Readiness(app)))
    if reflection:
        from .grpc_reflection import reflection_handlers
        handlers.extend(reflection_handlers(door.binding, health))
    return tuple(handlers)


def grpc_server(service: Any, stores: Mapping[str, Any], address: str,
                credentials: grpc.ServerCredentials | None = None, max_workers: int = 16,
                **options: Any) -> GrpcServer:
    """A started ``grpc.Server`` serving ``service`` at ``address``.

    ``credentials``: :func:`server_credentials` for TLS and mTLS from files, or
    any ``grpc.ServerCredentials``. Without it the port is plaintext,
    which only the ``dev`` profile and a mesh that encrypts for you
    (``internal``) should use; under ``public`` this refuses.
    """
    from .security import get_profile
    profile = get_profile(SETTINGS.get_value('REMOTE_MODEL_SECURITY_PROFILE', 'public'))
    if credentials is None and profile.require_https:
        raise SecurityError(
            f"the '{profile.name}' profile requires encryption and the gRPC port would be "
            f"plaintext: anybody on the path reads and rewrites every message. Pass "
            f"credentials=server_credentials(certificate, key), or use the 'internal' "
            f"profile behind a mesh that encrypts")
    server = cast('GrpcServer', grpc.server(futures.ThreadPoolExecutor(max_workers=max_workers),
                                            options=[('grpc.so_reuseport', 0)]))
    server.add_generic_rpc_handlers(grpc_handlers(service, stores, **options))
    port = (server.add_secure_port(address, credentials) if credentials is not None
            else server.add_insecure_port(address))
    if port == 0:
        raise OSError(f'gRPC could not listen on {address}')
    server.start()
    server.port = port
    return server


def server_credentials(certificate: str, key: str | None = None,
                       client_ca: str | None = None) -> grpc.ServerCredentials:
    """The ``credentials`` of :func:`grpc_server`, from files replaced while it runs.

    ``grpc.ssl_server_credentials`` takes the bytes, and presents them until the
    process ends: a certificate that lasts an hour is no use to it. These read the
    files again when they change, and present the new ones from the next connection
    on. ``key`` may be inside ``certificate``. With ``client_ca`` a caller has to
    present a certificate that it signed (mTLS).

    Files that do not belong together stop the service from starting. Later, when
    they are most likely being replaced, what they were before is kept, and the log
    says so.
    """
    watcher = RotationWatcher([path for path in (certificate, key, client_ca) if path])

    def read() -> grpc.ServerCertificateConfiguration:
        chain, private, ca = read_material(certificate, key, client_ca)
        return grpc.ssl_server_certificate_configuration([(private, chain)],
                                                         root_certificates=ca)

    def newer() -> grpc.ServerCertificateConfiguration | None:
        if not watcher.rotated():
            return None
        try:
            fresh = read()
        except OSError as error:
            logger.warning('The certificate of the gRPC port rotated, but it cannot be used '
                           'yet: %s', error)
            watcher.again()
            return None
        logger.info('The certificate of the gRPC port rotated; the next connections get it.')
        return fresh

    try:
        first = read()
    except OSError as error:
        raise ConfigurationError(
            f'the gRPC port cannot be served with {certificate}: {error}. A certificate and '
            f'its key must belong together, in PEM') from error
    return grpc.dynamic_ssl_server_credentials(
        first, newer, require_client_authentication=client_ca is not None)


class _Door:
    def __init__(self, app: ContractApp, binding_: ProtobufBinding) -> None:
        self.app = app
        self.binding = binding_

    def handler(self) -> grpc.GenericRpcHandler:
        methods: dict[str, grpc.RpcMethodHandler] = {}
        for rpc, (resource, operation, request, _response) in self.binding.methods.items():
            methods[rpc] = grpc.unary_unary_rpc_method_handler(
                self._method(rpc, resource, operation, request),
                # Bytes in: the signature is over them, so they are parsed after.
                request_deserializer=None,
                response_serializer=lambda message: message.SerializeToString())
        return grpc.method_handlers_generic_handler(self.binding.service, methods)

    def _method(self, rpc: str, resource: ResourceSpec, operation: str | tuple[str, str],
                request_name: str) -> Callable[[bytes, grpc.ServicerContext], Any]:
        path = self.binding.path(rpc)
        package = self.binding.service.rpartition('.')[0]
        message_class = self.binding.message(request_name)
        handler = self.app.handlers[resource.name]

        def method(raw: bytes, context: grpc.ServicerContext) -> Any:
            try:
                with django_connections():
                    return self._serve(path, raw, context, message_class, handler, operation)
            except _Refused as refused:
                text, trailing = _told(refused, package)
                if trailing:
                    context.set_trailing_metadata(trailing)
                context.abort(refused.code, text)
        return method

    def _serve(self, path: str, raw: bytes, context: grpc.ServicerContext, message_class: Any,
               handler: ResourceHandler, operation: str | tuple[str, str]) -> Any:
        headers = Headers((key, value) for key, value in context.invocation_metadata()
                          if not key.endswith('-bin'))
        remaining = context.time_remaining()
        if remaining is not None:
            # gRPC's own timeout is a deadline too; the tighter one wins.
            header = SETTINGS.get_value('REMOTE_MODEL_DEADLINE_HEADER', DEADLINE_HEADER)
            inbound = headers.get(header)
            mine = max(0, int(remaining * 1000))
            if inbound is None or not inbound.isdigit() or int(inbound) > mine:
                headers = Headers([(k, v) for k, v in headers.items() if k != header.lower()]
                                  + [(header, str(mine))])
        request = Request(method='POST', path=path, headers=headers, body=raw)
        if self.app.authenticate is not None:
            try:
                request.identity = self.app.authenticate(request)
            except SecurityError as error:
                logger.warning('Refused %s: %s', path, error)
                raise _Refused(grpc.StatusCode.UNAUTHENTICATED, str(error))
            except HandlerError as error:
                logger.error('Refused %s: %s', path, error)
                raise _Refused(CODE_FOR_STATUS.get(error.status, grpc.StatusCode.INTERNAL),
                               str(error), dependency=error.dependency)
        try:
            message = message_class.FromString(raw)
        except Exception as error:      # DecodeError, whatever the runtime calls it
            raise _Refused(grpc.StatusCode.INVALID_ARGUMENT, f'unreadable message: {error}')

        refused: _Refused | None = None
        with self.app.ambient(request, route=path,
                              attributes={'rpc.system': 'grpc'}) as ambient, \
                calling_as(request.identity):
            span = current_server_span()
            if span is not None:
                # OpenTelemetry's gRPC name: the full method, with no verb.
                span.rename(path.lstrip('/'))
            header = SETTINGS.get_value('REMOTE_MODEL_CORRELATION_HEADER', CORRELATION_HEADER)
            initial = [(name.lower(), value) for name, value
                       in deprecation_headers(self.app.spec)]
            if header:
                initial.append((header.lower(), ambient.correlation_id or uuid.uuid4().hex))
            context.send_initial_metadata(tuple(initial))
            usage = self.app.usage
            if usage is not None:
                usage.told(request.headers.get(READS_HEADER))
            try:
                try:
                    if self.app.limiter is not None:
                        run_blocking(self.app.limiter.admit())
                    answer = self._run(handler, operation, message, request)
                    answered_rpc(grpc.StatusCode.OK)
                    return answer
                except (InvalidInput, QueryRefused) as error:
                    raise _Refused(grpc.StatusCode.INVALID_ARGUMENT, str(error), error.errors)
                except NotFound as error:
                    raise _Refused(grpc.StatusCode.NOT_FOUND, str(error))
                except BusinessError as error:
                    raise _Refused(_business_code(error.status), str(error), business=error)
                except HandlerError as error:
                    code = CODE_FOR_STATUS.get(error.status, grpc.StatusCode.INTERNAL)
                    detail = 'Internal server error.' if error.status >= 500 and \
                        code == grpc.StatusCode.INTERNAL else str(error)
                    if detail != str(error):
                        logger.error('%s: %s', path, error)
                    raise _Refused(code, detail, dependency=error.dependency,
                                   retry_after=error.retry_after)
                except _Refused:
                    raise
                except Exception:
                    # Logged here and nowhere else; the answer says nothing a
                    # caller could use to learn about the server.
                    logger.exception('Unhandled error serving %s', path)
                    raise _Refused(grpc.StatusCode.INTERNAL, 'Internal server error.')
            except _Refused as error:
                # Out of the span as a status, not as an exception: a refusal
                # the caller caused (NOT_FOUND, INVALID_ARGUMENT) is the server
                # working, and only the codes OpenTelemetry counts as the
                # server's fault mark the span failed.
                answered_rpc(error.code)
                refused = error
            finally:
                if usage is not None:
                    run_blocking(usage.flush())
        assert refused is not None
        raise refused


    def _run(self, handler: ResourceHandler, operation: str | tuple[str, str], message: Any,
             request: Request) -> Any:
        resource, b = handler.resource, self.binding
        writes = operation in ('create', 'update')
        undeclared = b.undeclared(message)
        # The mask of a write has the names, which say more than the numbers.
        if undeclared and not (writes and set(message.fields)
                               - {spec.name for spec in resource.fields}):
            raise InvalidInput({'non_field_errors': [
                f"not in this service's contract: {', '.join(undeclared)}. The client's is "
                f"newer: deploy the service first"]})
        if operation != 'update':
            only_updates(request.headers)
        if operation == 'list':
            page = handler.list(parse_list(resource, _query(resource, message, b)))
            answer = b.message(f'{resource.name}Page')(count=page.count,
                                                       next_cursor=page.next_cursor)
            answer.results.extend(b.record(resource, record) for record in page.records)
            return answer
        if operation == 'get':
            return b.record(resource, handler.get(str(message.pk)))
        if operation == 'delete':
            handler.delete(str(message.pk))
            return b.message('Empty')()
        if writes:
            body = self._written(resource, message)
            if operation == 'create':
                return b.record(resource, handler.create(body, **_once(request)))
            return b.record(resource, handler.update(str(message.pk), body,
                                                     partial=message.partial,
                                                     if_unchanged=request.headers.get(
                                                         UNCHANGED_HEADER)))
        # Every named operation returned above: what is left is a batch or an action.
        family, name = cast('tuple[str, str]', operation)
        if family == 'batch':
            return self._batch(handler, name, message, request)
        action = resource.action(name)
        values = b.from_message(message, action.params)
        result = handler.act(None if action.on_collection else str(message.pk),
                             name, values, **_once(request))
        if action.message is not None:
            return b.to_message(action.message.name, result)
        return b.message('Empty')() if result is None else b.record(resource, result)


    def _written(self, resource: ResourceSpec, message: Any) -> dict[str, Any]:
        """The values a write carries, by the names of its mask."""
        body = self.binding.from_message(message.values, resource.fields,
                                         only=set(message.fields))
        # A name in the mask that no field has: refused by the handler, by name.
        body.update((name, None) for name in message.fields if name not in body)
        return body

    def _batch(self, handler: ResourceHandler, operation: str, message: Any,
               request: Request) -> Any:
        resource, b = handler.resource, self.binding
        if operation not in BATCHED:
            return self._batch_of_action(handler, resource.action(operation), message, request)
        if operation == 'delete':
            key = resource.pk
            body: dict[str, Any] = {'keys': [b.wire(key, value) for value in message.pks]}
        else:
            records = []
            for item in message.records:
                values = self._written(resource, item)
                if operation == 'update':
                    values[resource.pk.name] = b.wire(resource.pk, item.pk)
                records.append(values)
            body = {'records': records}
        answer = handler.batch(operation, body, **_once(request))
        assert answer is not None       # only an action answers nothing
        if operation == 'create':
            made = b.message(f'BatchCreate{resource.name}Response')()
            made.records.extend(b.record(resource, record) for record in answer['records'])
            return made
        return b.message(f'Batch{operation.capitalize()}{resource.name}Response')(
            count=answer['count'])

    def _batch_of_action(self, handler: ResourceHandler, action: ActionSpec, message: Any,
                         request: Request) -> Any:
        resource, b = handler.resource, self.binding
        key = resource.pk
        answer = handler.batch(action.name, {'records': [
            {**b.from_message(item, action.params), key.name: b.wire(key, item.pk)}
            for item in message.records]}, **_once(request))
        if answer is None:
            return b.message('Empty')()
        done = b.message(b.methods[b.rpc_for(resource, ('batch', action.name))][3])()
        if action.message is None:
            done.records.extend(b.record(resource, record) for record in answer['records'])
        else:
            done.answers.extend(b.to_message(action.message.name, one)
                                for one in answer['answers'])
        return done


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if hasattr(value, 'ToDatetime'):
        import datetime
        return value.ToDatetime(tzinfo=datetime.timezone.utc).isoformat()
    return str(value)


def _query(resource: ResourceSpec, message: Any,
           b: ProtobufBinding) -> list[tuple[str, list[str]]]:
    """The list request as the query string a client would have sent."""
    params: list[tuple[str, list[str]]] = []
    for name, (_field, lookup, _negated) in filter_parameters(resource).items():
        if lookup == 'in':
            texts = [_text(v) for v in getattr(message, name)]
            if texts:
                # Repeated, one member each and never split, so a member with
                # a comma stays one; a lone member is sent twice.
                params.append((name, texts if len(texts) > 1 else texts * 2))
        elif message.HasField(name):
            params.append((name, [_text(getattr(message, name))]))
    if message.HasField('limit'):
        params.append(('limit', [str(message.limit)]))
    if message.offset:
        params.append(('offset', [str(message.offset)]))
    if message.HasField('cursor'):
        params.append(('cursor', [message.cursor]))
    if message.ordering:
        params.append(('ordering', [','.join(message.ordering)]))
    if 'search' in message.DESCRIPTOR.fields_by_name and message.HasField('search'):
        params.append(('search', [message.search]))
    return params


# --- grpc.health.v1, the standard health protocol -------------------------------------

def health_messages() -> tuple[Any, Any]:
    """``(HealthCheckRequest, HealthCheckResponse)``."""
    return (standard.message('grpc.health.v1.HealthCheckRequest'),
            standard.message('grpc.health.v1.HealthCheckResponse'))


HEALTH_METHOD = '/grpc.health.v1.Health/Check'


#: Seconds a readiness probe waits for the stores before it is told NOT_SERVING.
READY_WAIT = 5.0

#: Threads that answer probes, each started only when it is needed: most are for
#: the readiness probes that wait on a store that hangs, and one of them has to
#: be left for the liveness probe.
HEALTH_THREADS = 32


class _Readiness:
    """Whether the service's stores answer, asked once however many probes wait.

    The question runs in one thread of its own. A database that takes it and
    never answers would otherwise hold one more thread, and one more connection,
    for every probe that gave up waiting.
    """

    def __init__(self, app: ContractApp) -> None:
        self._app = app
        self._thread = futures.ThreadPoolExecutor(1, thread_name_prefix='remote-ready')
        self._lock = threading.Lock()
        self._asked: futures.Future[Any] | None = None

    def serving(self, wait: float) -> bool:
        with self._lock:
            if self._asked is None or self._asked.done():
                self._asked = self._thread.submit(self._app.ready)
            asked = self._asked
        try:
            # What failed, by name, was logged by the check itself.
            return bool(asked.result(wait).status == 200)
        except futures.TimeoutError:
            logger.warning('Not ready: the stores of %s did not answer in %.1f s',
                           self._app.spec.name, wait)
        except Exception:
            # A setting that names no store, for one: nothing here can serve.
            logger.exception('Not ready: the stores of %s could not be asked',
                             self._app.spec.name)
        return False


def _health_handler(served: str, readiness: _Readiness) -> grpc.GenericRpcHandler:
    request_class, response_class = health_messages()

    def check(request: Any, context: grpc.ServicerContext) -> Any:
        # '' asks about the server as a whole, and gets what /_health says: the
        # process is up. Were it to ask the stores, a database that is down
        # would have Kubernetes restart every pod that uses it.
        if not request.service:
            return response_class(status=1)        # SERVING
        if request.service != served:
            context.abort(grpc.StatusCode.NOT_FOUND, f'unknown service {request.service!r}')
        remaining = context.time_remaining()
        wait = READY_WAIT if remaining is None else min(READY_WAIT, remaining)
        return response_class(status=1 if readiness.serving(wait) else 2)      # NOT_SERVING

    # Not a thread of the calls': with all of them busy the probe would wait its
    # turn, time out, and have a service that is only working hard restarted.
    # grpcio calls the attribute experimental and has read it since before 1.60,
    # the oldest supported; without it, a probe waits as it used to.
    cast(Any, check).experimental_thread_pool = futures.ThreadPoolExecutor(
        HEALTH_THREADS, thread_name_prefix='remote-health')
    return grpc.method_handlers_generic_handler('grpc.health.v1.Health', {
        'Check': grpc.unary_unary_rpc_method_handler(
            check, request_deserializer=request_class.FromString,
            response_serializer=lambda message: message.SerializeToString())})


__all__ = ['ERRORS_METADATA', 'ERROR_METADATA', 'HEALTH_METHOD', 'grpc_handlers',
           'grpc_server', 'health_messages', 'server_credentials']
