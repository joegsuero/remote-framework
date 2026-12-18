"""Django middleware: what crosses the process boundary, and what must not.

The rules are :mod:`remote_framework.inbound`'s, shared with the ASGI and WSGI
middlewares (:mod:`remote_framework.asgi`, :mod:`remote_framework.wsgi`) and
the contract doors; these classes only read a Django request into them.

This is the half that turns a local budget into a *propagated* one. The client
side sends what is left of its budget on every request; this reads it back on
the receiving service and installs it, so any call that service makes in turn
inherits the remainder rather than starting a fresh thirty seconds.

Add it high in the stack, above anything that does remote work::

    MIDDLEWARE = [
        'remote_framework.middleware.RemoteDeadlineMiddleware',
        ...
    ]
    REMOTE_MODEL_DEADLINE = 10.0     # local ceiling, in seconds

Without it a chain still works -- each hop just starts its own budget, which is
the behaviour you had before deadlines existed.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from . import inbound
from .config import SETTINGS
from .context import current_context
from .deadlines import Deadline, deadline
from .observability import answered, routed

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponseBase

    GetResponse = Callable[[HttpRequest], HttpResponseBase]

logger = logging.getLogger('remote_framework.deadlines')
#: Signature refusals are a different thing to look for than a deadline being
#: installed, and somebody filtering for one should not get the other.
signature_logger = inbound.signature_logger


def _header_key(header_name: str) -> str:
    """Django's WSGI spelling of a header name."""
    return 'HTTP_' + header_name.upper().replace('-', '_')


class _MetaHeaders:
    """``request.META`` read by header name, as :mod:`remote_framework.inbound` asks.

    Not ``request.headers``: these middlewares have always read ``META``, and a
    test or a WSGI layer that sets ``HTTP_*`` keys directly must keep working.
    """

    def __init__(self, meta: Mapping[str, Any]) -> None:
        self.meta = meta

    def get(self, name: str, default: Any = None) -> Any:
        return self.meta.get(_header_key(name), default) if name else default


class RemoteDeadlineMiddleware:
    """Install a deadline for the duration of each request.

    The budget is the **tighter** of what the caller sent and what this service
    allows itself. That direction matters both ways:

    * An upstream service with 2 seconds left must not be waited on for 10.
    * A caller claiming 900 seconds must not be able to pin a worker here for
      900. On an untrusted edge the inbound header is a client-supplied number,
      and ``REMOTE_MODEL_DEADLINE`` is what keeps it honest.

    With no header and no ``REMOTE_MODEL_DEADLINE``, this does nothing.
    """

    def __init__(self, get_response: GetResponse) -> None:
        self.get_response = get_response

    @property
    def header_name(self) -> str:
        return inbound.deadline_header()

    @property
    def local_budget(self) -> float | None:
        return inbound.local_budget()

    def deadline_for(self, request: HttpRequest) -> Deadline | None:
        """The budget this request runs under, or ``None``."""
        return inbound.deadline_for(_MetaHeaders(request.META))

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        budget = self.deadline_for(request)
        if budget is None:
            return self.get_response(request)

        logger.debug("Request %s %s under %r",
                     request.method, request.path, budget)
        with deadline(budget):
            return self.get_response(request)


class RemoteContextMiddleware:
    """Populate the request context from the inbound request.

    Add it above ``RemoteDeadlineMiddleware``::

        MIDDLEWARE = [
            'remote_framework.middleware.RemoteContextMiddleware',
            'remote_framework.middleware.RemoteDeadlineMiddleware',
            ...
        ]

    What it adopts, and what it deliberately does not:

    * **Correlation id** — taken from the header, or generated. It is a log
      tag; a caller who forges one only confuses their own traces.
    * **User and tenant** — read from ``request.user`` and ``request.tenant``,
      the things this process actually authenticated. The *headers* are only
      believed when ``REMOTE_MODEL_TRUST_IDENTITY_HEADERS`` is on, because
      ``X-User-Id: 1`` is an impersonation primitive for any service that
      takes it at face value. That setting is correct exactly when a gateway
      or mesh in front strips the header and re-sets it from a verified
      identity, and dangerous everywhere else.
    * **Trace context** — adopted, so the spans this service produces hang off
      the caller's trace instead of starting a second tree. Extraction is
      delegated to the instrumentation sink, which is also what will write the
      outgoing headers; splitting those two is how the ids stop matching.

    Subclass and override :meth:`get_user_id` or :meth:`get_tenant` to read
    them from wherever your project keeps them.
    """

    def __init__(self, get_response: GetResponse) -> None:
        self.get_response = get_response

    def _setting(self, name: str, default: Any) -> Any:
        return SETTINGS.get_value(name, default=default)

    def _header(self, request: HttpRequest, setting: str, default: str) -> str | None:
        name = self._setting(setting, default)
        return request.META.get(_header_key(name)) if name else None

    # --- WHAT GOES INTO THE CONTEXT ---

    def get_correlation_id(self, request: HttpRequest) -> str:
        """Tie this request's logs to the caller's. Generated when absent."""
        return inbound.correlation_id_for(_MetaHeaders(request.META))

    def get_user_id(self, request: HttpRequest) -> str | None:
        """The authenticated user, as a string, or ``None``."""
        user = getattr(request, 'user', None)
        if user is not None and getattr(user, 'is_authenticated', False):
            return str(user.pk)
        # The key id RemoteSignatureMiddleware verified is who may name the
        # user, under a list of trusted callers (P-14).
        return inbound.user_for(_MetaHeaders(request.META), None,
                                caller=getattr(request, 'signed_by', None))

    def get_tenant(self, request: HttpRequest) -> str | None:
        """The tenant being served, or ``None``.

        Django has no tenant concept, so this reads ``request.tenant`` -- what
        django-tenants and most in-house equivalents set -- and otherwise
        nothing, unless identity headers are trusted.
        """
        tenant = getattr(request, 'tenant', None)
        if tenant is not None:
            return str(getattr(tenant, 'pk', tenant))
        return inbound.trusted_tenant(_MetaHeaders(request.META),
                                      caller=getattr(request, 'signed_by', None))

    def get_backend_overrides(self, request: HttpRequest) -> Mapping[str, Any]:
        """Backend arguments this request needs, e.g. a per-tenant base URL.

        Empty by default. Whatever this returns keys the backend cache, so
        anything unbounded here -- a per-user URL, say -- will churn
        connection pools.
        """
        return {}

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        context = current_context().merge(
            tenant=self.get_tenant(request),
            user_id=self.get_user_id(request),
            correlation_id=self.get_correlation_id(request),
            backend=self.get_backend_overrides(request) or None,
        )
        with inbound.serving(context, request.headers, method=request.method):
            response = self.get_response(request)
            match = getattr(request, 'resolver_match', None)
            route = getattr(match, 'route', None)
            if route:
                routed(str(request.method), '/' + str(route).lstrip('^/'))
            answered(response.status_code)

        header = inbound.correlation_header()
        if header and context.correlation_id:
            # Echoed back so the caller can quote it in a bug report.
            response[header] = context.correlation_id
        return response


class RemoteSignatureMiddleware:
    """Refuse requests that are not signed, stale, or already seen.

    The answering half of :mod:`remote_framework.signing`. A signature says
    that this request is the one the caller made; the timestamp and the nonce
    say that it is not a copy of one they made earlier. A verifier without
    both is a verifier that accepts replays forever, which is why they are not
    separable here::

        MIDDLEWARE = [
            'remote_framework.middleware.RemoteSignatureMiddleware',
            ...
        ]
        REMOTE_MODEL_SIGNING_KEYS = {'orders': env('ORDERS_SIGNING_KEY')}
        REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES = ['/api/internal/']

    Put it **high** in the stack: it reads ``request.body``, and a middleware
    that consumed the stream first would leave nothing to verify.

    Listing it without configuring keys raises rather than quietly doing
    nothing. Somebody who added a signature middleware meant to check
    signatures, and a security control that silently does not run is worse
    than one that was never added.

    The key id that signed the request is left on ``request.signed_by``, so a
    view can tell one caller from another by the key they hold.
    """

    def __init__(self, get_response: GetResponse) -> None:
        self.get_response = get_response
        self.gate = inbound.SignatureGate('RemoteSignatureMiddleware')
        # Kept as attributes, as before the gate held them.
        self.prefixes = self.gate.prefixes
        self.verifier = self.gate.verifier

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        request.signed_by = None
        if not self.gate.applies_to(request.path):
            return self.get_response(request)

        signed_by, refusal = self.gate.check(
            request.method, request.path, request.get_full_path(), request.headers,
            request.body)
        if refusal is not None:
            from django.http import HttpResponse
            status, detail, headers = refusal
            response = HttpResponse(json.dumps(detail), status=status,
                                    content_type='application/json')
            for name, value in headers:
                response[name] = value
            return response
        request.signed_by = signed_by
        return self.get_response(request)


class RemoteErrorMiddleware:
    """Answer another service's error that escapes a view (ADR-050).

    Add it to ``MIDDLEWARE``. A view that calls another service --
    ``RemoteModel`` or the generated client -- and lets its error out gets a
    500 from Django. With this, the error is answered by whose fault it is,
    as FastAPI's and Flask's ``install_error_handlers`` answer it: the other
    service's 400 or 422 the same, with its errors by field, its 404 a 404,
    its 409 a 409; down, out of time or cut by the breaker, a 503 or 504
    with ``X-Remote-Dependency: failed``; anything else a 502. DRF re-raises
    such an error from its views, so it reaches this middleware too.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponseBase]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        return self.get_response(request)

    def process_exception(self, request: HttpRequest,
                          exception: Exception) -> HttpResponseBase | None:
        from django.http import JsonResponse

        from .inbound import remote_error_answer
        answer = remote_error_answer(exception)
        if answer is None:
            return None
        status, data, headers = answer
        answered(status)
        response = JsonResponse(data, status=status, safe=False)
        for name, value in headers:
            response[name] = value
        return response


def _build_nonce_store() -> Any:
    """The replay store named by settings, or ``None`` for the in-process default."""
    from .config import instance_from_setting
    return instance_from_setting('REMOTE_MODEL_SIGNATURE_NONCE_STORE')
