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
  impersonation primitive.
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
from .observability import get_instrumentation
from .signing import DEFAULT_MAX_AGE, SignatureVerifier

#: Signature refusals are a different thing to look for than anything else a
#: request does, and somebody filtering for one should not get the rest.
signature_logger = logging.getLogger('remote_framework.signing')

if TYPE_CHECKING:
    from typing import Protocol

    #: What a refused request is answered with: a status and a JSON body.
    Refusal = tuple[int, dict[str, Any]]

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


def trusted_header(headers: HeaderLookup, setting: str, default: str) -> str | None:
    """An identity header's value, only when a gateway is trusted to have set it."""
    if not _setting('REMOTE_MODEL_TRUST_IDENTITY_HEADERS', False):
        return None
    name = _setting(setting, default)
    return (headers.get(name) if name else None) or None


def trusted_user(headers: HeaderLookup) -> str | None:
    """``X-User-Id`` (or its configured name), under ``REMOTE_MODEL_TRUST_IDENTITY_HEADERS`` only."""
    return trusted_header(headers, 'REMOTE_MODEL_USER_HEADER', USER_HEADER)


def trusted_tenant(headers: HeaderLookup) -> str | None:
    """``X-Tenant-Id`` (or its configured name), under ``REMOTE_MODEL_TRUST_IDENTITY_HEADERS`` only."""
    return trusted_header(headers, 'REMOTE_MODEL_TENANT_HEADER', TENANT_HEADER)


def context_for(headers: HeaderLookup, user_id: str | None = None,
                tenant: str | None = None,
                backend: Mapping[str, Any] | None = None) -> RequestContext:
    """The request context for an inbound request, merged over the current one.

    ``user_id`` and ``tenant`` are what this process authenticated; each
    falls back to its header only when identity headers are trusted.
    """
    return current_context().merge(
        tenant=tenant if tenant is not None else trusted_tenant(headers),
        user_id=user_id if user_id is not None else trusted_user(headers),
        correlation_id=correlation_id_for(headers),
        backend=backend or None)


@contextlib.contextmanager
def serving(context: RequestContext,
            headers: Mapping[str, str]) -> Iterator[RequestContext]:
    """Run the block as the request ``context`` describes, inside the caller's trace."""
    token = set_context(context)
    try:
        with get_instrumentation().extract(headers):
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

        ``full_path`` is the path with its query string: what the caller
        signed. A refusal is logged here, so every framework logs it alike.
        """
        from .handler import HandlerError
        try:
            return self.verifier.verify(method, full_path, headers, body), None
        except HandlerError as error:
            # The shared nonce store did not answer: refuse, and say why,
            # rather than a 500 or a request served without the replay check.
            signature_logger.error('Refused a request to %s: %s', path, error)
            return None, (error.status, {'detail': str(error)})
        except SecurityError as error:
            signature_logger.warning(
                'Refused an unsigned or invalid request to %s: %s', path, error)
            return None, (401, {'detail': str(error)})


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
        RemoteServerError,
        RemoteTimeout,
        RemoteValidationError,
    )
    from .resilience import CircuitOpen

    def by_field(error: Any) -> dict[str, Any]:
        errors = error.error_dict
        return {'detail': errors if isinstance(errors, dict) and errors else str(error)}

    return (
        (RemoteValidationError, 400, by_field),
        (RemoteNotFound, 404, 'Not found.'),
        (RemoteConflict, 409, lambda error: {'detail': str(error)}),
        (RemoteTimeout, 504, 'A service this one depends on did not answer in time.'),
        (DeadlineExceeded, 504, 'The request ran out of time.'),
        (RemoteConnectionError, 503, _UNAVAILABLE),
        (RemoteServerError, 503, _UNAVAILABLE),
        (CircuitOpen, 503, _UNAVAILABLE),
        (RemoteAPIError, 502, 'A service this one depends on refused the request.'),
    )


def remote_error_kinds() -> tuple[type[Exception], ...]:
    """The generated client's errors an app answers for, when one escapes its own route."""
    return tuple(kind for kind, _, _ in _remote_error_table())


def remote_error_answer(error: BaseException) -> Refusal | None:
    """``(status, body)`` for another service's error escaping a route, or ``None``.

    Whose fault it is decides the status: the other service's 400 is a 400
    with its errors by field, its 404 a 404, its 409 a 409; down, out of time
    or cut by the breaker, a 503 or 504; anything else -- it refused this
    service's credentials -- a 502, because the caller of this service did
    nothing wrong. Every framework's ``install_error_handlers`` answers from
    here, so FastAPI and Flask cannot disagree on it.
    """
    for kind, status, detail in _remote_error_table():
        if isinstance(error, kind):
            return status, (detail(error) if callable(detail) else {'detail': detail})
    return None
