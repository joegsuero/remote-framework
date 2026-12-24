"""What an inbound request runs under, whatever framework received it.

The rules the Django middlewares, the ASGI and WSGI middlewares and the
contract doors apply to a request that arrives, written once. Each of those is
a thin adapter: it turns its framework's request into a header lookup, a path
and a body, and calls these. Three framework-specific copies of one rule is how
one of them ends up trusting a header the other two refuse.

- **The deadline** is the tighter of the caller's and ``REMOTE_MODEL_DEADLINE``:
  an upstream service with 2 seconds left is not waited on for 10, and a
  caller claiming 900 seconds cannot pin a worker here for 900.
- **The request context**: the correlation id (adopted, or generated), and
  user and tenant from headers *only* when ``REMOTE_MODEL_TRUST_IDENTITY_HEADERS``
  says a gateway vouches for them. ``X-User-Id: 1`` is otherwise an
  impersonation primitive. ``True`` believes whoever can reach the service;
  a list of callers believes only those, for a request they signed with the
  identity headers inside.
- **The caller's trace**, extracted by the instrumentation sink that will
  also write the outgoing headers, so the ids match.
- **The signature gate**: which paths need a signed request, the verifier
  built from settings, and what a refusal answers. Built with no keys, it
  refuses to start: a signature check that silently does not run is worse
  than none.

``headers`` throughout is anything with a case-insensitive ``get(name)``.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, Any

from .config import SETTINGS, instance_from_setting
from .context import (
    CORRELATION_HEADER,
    TENANT_HEADER,
    USER_HEADER,
    RequestContext,
    current_context,
    reset_context,
    set_context,
)
from .deadlines import DEADLINE_HEADER, Deadline, parse_deadline_header
from .exceptions import ConfigurationError, SecurityError
from .observability import current_server_span, get_instrumentation, routed, server_span
from .signing import DEFAULT_MAX_AGE, SIGNATURE_HEADER, SignatureVerifier

#: Signature refusals are a different thing to look for than anything else a
#: request does, and somebody filtering for one should not get the rest.
signature_logger = logging.getLogger('remote_framework.signing')

if TYPE_CHECKING:
    from typing import Protocol

    #: What a refused request is answered with: a status, a JSON body and
    #: the headers to send with it.
    Refusal = tuple[int, dict[str, Any], list[tuple[str, str]]]

    class HeaderLookup(Protocol):
        """Anything with a case-insensitive ``get(name)``: all these rules read."""

        def get(self, name: str, /) -> str | None: ...


def _setting(name: str, default: Any = None) -> Any:
    return SETTINGS.get_value(name, default=default)


# --- THE DEADLINE -------------------------------------------------------------

def deadline_header() -> str:
    """The header a caller's remaining budget arrives in."""
    return _setting('REMOTE_MODEL_DEADLINE_HEADER', DEADLINE_HEADER)


def local_budget() -> float | None:
    """``REMOTE_MODEL_DEADLINE``: this service's own ceiling, in seconds, or ``None``."""
    return _setting('REMOTE_MODEL_DEADLINE', None)


def deadline_for(headers: HeaderLookup) -> Deadline | None:
    """The budget a request runs under: the tighter of the caller's and ours, or ``None``.

    With no header and no ``REMOTE_MODEL_DEADLINE``, ``None``: the request
    runs as it would have before deadlines existed. A malformed header is
    ignored rather than refused; an upstream bug should not turn a fine
    request into an error.
    """
    inbound = parse_deadline_header(headers.get(deadline_header()))
    local = local_budget()
    if inbound is None:
        return None if local is None else Deadline.after(float(local))
    if local is None:
        return inbound
    return min((inbound, Deadline.after(float(local))), key=lambda d: d.remaining())


# --- THE REQUEST CONTEXT ------------------------------------------------------

def correlation_header() -> str | None:
    """The header the correlation id travels in, or ``None`` when turned off."""
    return _setting('REMOTE_MODEL_CORRELATION_HEADER', CORRELATION_HEADER)


def correlation_id_for(headers: HeaderLookup) -> str:
    """Tie this request's logs to the caller's. Generated when absent.

    Adopted without question: it is a log tag, and a caller who forges one
    only confuses their own traces. With no header, the id already in force
    is kept: a context middleware in front of a contract door generated one
    for this same request, and echoes it back. A second one generated here
    would tag the handler's logs with an id the caller is never told.
    """
    name = correlation_header()
    return ((headers.get(name) if name else None) or current_context().correlation_id
            or uuid.uuid4().hex)


def identity_trust() -> bool | frozenset[str]:
    """``REMOTE_MODEL_TRUST_IDENTITY_HEADERS``, read: ``False``, ``True``, or the callers.

    ``True`` believes the identity headers from anyone who can reach the
    service, which is only safe behind a gateway that strips and re-sets
    them. A list (or one name) believes them only from those callers -- the
    identity a door authenticated, the key id that signed -- and only when the
    signature covers them.
    """
    trust = _setting('REMOTE_MODEL_TRUST_IDENTITY_HEADERS', False)
    if isinstance(trust, str):
        return frozenset((trust,)) if trust else False
    if isinstance(trust, (list, tuple, set, frozenset)):
        return frozenset(str(caller) for caller in trust) or False
    return bool(trust)


def _identity_names() -> tuple[str, str]:
    return (_setting('REMOTE_MODEL_USER_HEADER', USER_HEADER) or USER_HEADER,
            _setting('REMOTE_MODEL_TENANT_HEADER', TENANT_HEADER) or TENANT_HEADER)


def vouched(headers: HeaderLookup, caller: object) -> bool:
    """Whether ``caller`` may say who the request is for, by its headers.

    Only under a list of callers in ``REMOTE_MODEL_TRUST_IDENTITY_HEADERS``,
    for a caller on it. A signed request must also carry the identity headers
    inside its signature (:data:`~remote_framework.signing.IDENTITY_HEADER`),
    checked against ``REMOTE_MODEL_SIGNING_KEYS``: a key id alone says who
    sent the request, not that nobody changed the user on the way. A caller
    authenticated some other way (a client certificate) has the channel
    itself to vouch for the headers.
    """
    trust = identity_trust()
    if not isinstance(trust, frozenset) or not isinstance(caller, str) \
            or caller not in trust:
        return False
    if not headers.get(SIGNATURE_HEADER):
        return True
    keys = SETTINGS.get_raw('REMOTE_MODEL_SIGNING_KEYS')
    if not keys:
        return False
    try:
        verifier = SignatureVerifier(keys)
    except ConfigurationError:
        return False
    return verifier.vouches_for(headers, _identity_names())


def trusted_header(headers: HeaderLookup, setting: str, default: str,
                   caller: object = None) -> str | None:
    """An identity header's value, only when it is believed.

    Under ``True``, from anyone; under a list, from a caller on it that
    vouched for it (:func:`vouched`); otherwise never.
    """
    trust = identity_trust()
    if not trust:
        return None
    if isinstance(trust, frozenset) and not vouched(headers, caller):
        return None
    name = _setting(setting, default)
    return (headers.get(name) if name else None) or None


def trusted_user(headers: HeaderLookup, caller: object = None) -> str | None:
    """``X-User-Id`` (or its configured name), when believed (:func:`trusted_header`)."""
    return trusted_header(headers, 'REMOTE_MODEL_USER_HEADER', USER_HEADER, caller)


def trusted_tenant(headers: HeaderLookup, caller: object = None) -> str | None:
    """``X-Tenant-Id`` (or its configured name), when believed (:func:`trusted_header`)."""
    return trusted_header(headers, 'REMOTE_MODEL_TENANT_HEADER', TENANT_HEADER, caller)


def user_for(headers: HeaderLookup, authenticated: str | None,
             caller: object = None) -> str | None:
    """Who the request is for: the end user a trusted caller names, or who authenticated.

    Under a list of callers, a caller on it that names a user is acting *for*
    that user, and the user is the request's ``user_id``; the caller stays
    what :func:`~remote_framework.context.current_caller` returns. Under
    ``True`` the identity this process authenticated still wins over the
    header, as it always has.
    """
    if isinstance(identity_trust(), frozenset):
        return trusted_user(headers, caller) or authenticated
    return authenticated if authenticated is not None else trusted_user(headers)


def context_for(headers: HeaderLookup, user_id: str | None = None,
                tenant: str | None = None,
                backend: Mapping[str, Any] | None = None,
                caller: object = None) -> RequestContext:
    """The request context for an inbound request, merged over the current one.

    ``user_id`` and ``tenant`` are what this process authenticated; each
    gives way to its header only when that header is believed
    (:func:`user_for`). ``caller`` is the identity that authenticated the
    request, which a list in ``REMOTE_MODEL_TRUST_IDENTITY_HEADERS`` is
    checked against.
    """
    return current_context().merge(
        tenant=tenant if tenant is not None else trusted_tenant(headers, caller),
        user_id=user_for(headers, user_id, caller),
        correlation_id=correlation_id_for(headers),
        backend=backend or None)


@contextlib.contextmanager
def serving(context: RequestContext, headers: Mapping[str, str], *,
            method: str | None = None, route: str | None = None,
            attributes: Mapping[str, Any] | None = None) -> Iterator[RequestContext]:
    """Run the block as the request ``context`` describes, inside the caller's trace.

    With ``method``, the block is also the request's server span
    (:func:`~remote_framework.observability.server_span`), a child of the
    caller's: every door passes it, so a service that only answers still
    shows up in the trace.
    """
    token = set_context(context)
    try:
        span = current_server_span()
        if method is not None and span is not None:
            # A door behind a middleware that already opened this request's
            # span. The middleware adopted the caller's trace and made its span
            # current; extracting the headers again would put the caller's span
            # back in front of it, and every call made while serving would hang
            # off the caller rather than off this service.
            if route and 'http.route' not in span.attributes:
                # The middleware could not name it; a layer that knows the
                # route better (Django's resolver, Starlette's) still can.
                routed(method, route)
            yield context
            return
        with get_instrumentation().extract(headers):
            if method is None:
                yield context
            else:
                with server_span(method, route, attributes):
                    yield context
    finally:
        reset_context(token)


# --- THE SIGNATURE GATE -------------------------------------------------------

class SignatureGate:
    """Which requests must be signed, and the verifier that checks them.

    Built from settings: ``REMOTE_MODEL_SIGNING_KEYS`` (read raw, so a secret
    reference reaches the verifier unresolved and a rotated key needs no
    restart), ``REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES`` (every path when
    unset), ``REMOTE_MODEL_SIGNATURE_MAX_AGE`` and the nonce store
    ``REMOTE_MODEL_SIGNATURE_NONCE_STORE`` names. ``component`` is what the
    error names when there are no keys: whoever installed it.
    """

    def __init__(self, component: str = 'RemoteSignatureMiddleware') -> None:
        keys = SETTINGS.get_raw('REMOTE_MODEL_SIGNING_KEYS')
        if not keys:
            raise ConfigurationError(
                f'{component} is installed but '
                'REMOTE_MODEL_SIGNING_KEYS is empty, so nothing could be '
                'verified. Configure the keys, or remove the middleware.'
            )
        self.prefixes: tuple[str, ...] = tuple(
            _setting('REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES') or ('/',))
        self.verifier = SignatureVerifier(
            keys,
            max_age=_setting('REMOTE_MODEL_SIGNATURE_MAX_AGE', DEFAULT_MAX_AGE),
            nonce_store=instance_from_setting('REMOTE_MODEL_SIGNATURE_NONCE_STORE'),
        )

    def applies_to(self, path: str) -> bool:
        """Whether a request to ``path`` (no query string) has to be signed."""
        return path.startswith(self.prefixes)

    def check(self, method: str, path: str, full_path: str, headers: Mapping[str, str],
              body: bytes | str | None) -> tuple[str | None, Refusal | None]:
        """``(key id, None)`` for a good signature, ``(None, (status, body))`` for a refusal.

        ``full_path`` is the path and query string as in the request line
        (:func:`~remote_framework.signing.request_target`): what the caller
        signed. A refusal is logged here, so every framework logs it alike.
        """
        from .handler import HandlerError
        try:
            return self.verifier.verify(method, full_path, headers, body), None
        except HandlerError as error:
            # The shared nonce store did not answer: refuse, and say why,
            # rather than a 500 or a request served without the replay check.
            from .serving import refusal_headers
            signature_logger.error('Refused a request to %s: %s', path, error)
            return None, (error.status, {'detail': str(error)}, refusal_headers(error))
        except SecurityError as error:
            signature_logger.warning(
                'Refused an unsigned or invalid request to %s: %s', path, error)
            from .observability import REFUSED_METRIC, count
            count(REFUSED_METRIC, {'reason': 'signature'})
            return None, (401, {'detail': str(error)}, [])


__all__ = [
    'SignatureGate',
    'context_for',
    'correlation_header',
    'correlation_id_for',
    'deadline_for',
    'deadline_header',
    'local_budget',
    'serving',
    'trusted_tenant',
    'trusted_user',
]


# --- ANSWERING FOR ANOTHER SERVICE ----------------------------------------------

_UNAVAILABLE = 'A service this one depends on is unavailable.'


def _remote_error_table() -> tuple[
        tuple[type[Exception], int, str | Callable[[Any], dict[str, Any]]], ...]:
    # Most specific first: answered by the first kind the error is an
    # instance of, so RemoteUnavailable is a 503 before RemoteAPIError
    # could make it a 502.
    from .deadlines import DeadlineExceeded
    from .exceptions import (
        RemoteAPIError,
        RemoteConflict,
        RemoteConnectionError,
        RemoteNotFound,
        RemoteRateLimited,
        RemoteServerError,
        RemoteTimeout,
        RemoteValidationError,
    )
    from .resilience import CircuitOpen

    def by_field(error: Any) -> dict[str, Any]:
        # The other service's errors by field, the one thing of what it said
        # that reaches the caller: they name what the caller sent.
        errors = error.error_dict
        if isinstance(errors, dict) and errors:
            return {'detail': errors}
        return {'detail': 'A service this one depends on refused the values of this request.'}

    return (
        (RemoteValidationError, 400, by_field),
        (RemoteNotFound, 404, 'Not found.'),
        (RemoteConflict, 409, 'A service this one depends on answered that what it holds '
                              'changed or conflicts with this request. Retry it.'),
        (RemoteTimeout, 504, 'A service this one depends on did not answer in time.'),
        (DeadlineExceeded, 504, 'The request ran out of time.'),
        (RemoteConnectionError, 503, _UNAVAILABLE),
        (RemoteServerError, 503, _UNAVAILABLE),
        (CircuitOpen, 503, _UNAVAILABLE),
        # Not a 429: it is this service that asked too much, not its caller.
        (RemoteRateLimited, 503, 'A service this one depends on takes no more requests '
                                 'for now. Try again later.'),
        (RemoteAPIError, 502, 'A service this one depends on refused the request.'),
    )


def remote_error_kinds() -> tuple[type[Exception], ...]:
    """The generated client's errors an app answers for, when one escapes its own route."""
    return tuple(kind for kind, _, _ in _remote_error_table())


def remote_error_answer(error: BaseException) -> Refusal | None:
    """``(status, body)`` for another service's error escaping a route, or ``None``.

    Whose fault it is decides the status: the other service's 400 or 422 is
    the same, with its errors by field, its 404 a 404, its 409 a 409; down, out of time,
    cut by the breaker or taking no more requests from this service (its 429), a
    503 or 504, with ``Retry-After`` when it is known; anything else -- it refused this
    service's credentials -- a 502, because the caller of this service did
    nothing wrong. Every framework's ``install_error_handlers`` answers from
    here, so FastAPI and Flask cannot disagree on it. A business error raised by
    this service's own route is answered as its contract doors answer it, with its
    status, code and values. What the other service
    said is logged with the correlation id and kept out of the answer, but
    for its errors by field.
    """
    from .contract import DomainError
    if isinstance(error, DomainError):
        if error.status_code is None:
            # Raised by this service, not sent by another: its own answer.
            from .handler import business_error
            answer = business_error('a route', error)
            return answer.status, answer.body(), []
        # Another service's: the caller was promised none of its codes.
        from .exceptions import exception_for_status
        error = exception_for_status(error.status_code)(
            f'{error.code}: {error.message}', status_code=error.status_code)
    for kind, status, detail in _remote_error_table():
        if isinstance(error, kind):
            from .exceptions import RemoteValidationError
            from .handler import _log_dependency
            _log_dependency(error)      # what it said goes to the log
            if isinstance(error, RemoteValidationError) and error.status_code == 422:
                status = 422     # the other service's own choice of status
            from .serving import DEPENDENCY_FAILED, DEPENDENCY_HEADER, retry_after_seconds
            headers = [(DEPENDENCY_HEADER, DEPENDENCY_FAILED)] if status >= 500 else []
            wait = getattr(error, 'retry_after', None)
            if wait is not None:
                headers.append(('Retry-After', retry_after_seconds(wait)))
            return status, (detail(error) if callable(detail) else {'detail': detail}), headers
    return None
