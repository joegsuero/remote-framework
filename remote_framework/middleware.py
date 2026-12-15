"""Django middleware: what crosses the process boundary, and what must not.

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

import json
import logging
import uuid

from .config import SETTINGS, instance_from_setting
from .context import (
    CORRELATION_HEADER,
    TENANT_HEADER,
    USER_HEADER,
    current_context,
    reset_context,
    set_context,
)
from .deadlines import DEADLINE_HEADER, Deadline, deadline, parse_deadline_header
from .exceptions import ConfigurationError, SecurityError
from .observability import get_instrumentation
from .signing import DEFAULT_MAX_AGE, SignatureVerifier

logger = logging.getLogger('remote_framework.deadlines')
#: Signature refusals are a different thing to look for than a deadline being
#: installed, and somebody filtering for one should not get the other.
signature_logger = logging.getLogger('remote_framework.signing')


def _header_key(header_name):
    """Django's WSGI spelling of a header name."""
    return 'HTTP_' + header_name.upper().replace('-', '_')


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

    def __init__(self, get_response):
        self.get_response = get_response

    @property
    def header_name(self):
        return SETTINGS.get_value('REMOTE_MODEL_DEADLINE_HEADER',
                                  default=DEADLINE_HEADER)

    @property
    def local_budget(self):
        return SETTINGS.get_value('REMOTE_MODEL_DEADLINE', default=None)

    def deadline_for(self, request):
        """The budget this request runs under, or ``None``."""
        inbound = parse_deadline_header(
            request.META.get(_header_key(self.header_name)))
        local = self.local_budget

        if inbound is None:
            return None if local is None else Deadline.after(float(local))
        if local is None:
            return inbound
        # `set_deadline` keeps the tighter of the two; handing it both is
        # enough, and keeps the rule in one place.
        return min((inbound, Deadline.after(float(local))),
                   key=lambda d: d.remaining())

    def __call__(self, request):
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

    def __init__(self, get_response):
        self.get_response = get_response

    def _setting(self, name, default):
        return SETTINGS.get_value(name, default=default)

    def _header(self, request, setting, default):
        name = self._setting(setting, default)
        return request.META.get(_header_key(name)) if name else None

    # --- WHAT GOES INTO THE CONTEXT ---

    def get_correlation_id(self, request):
        """Tie this request's logs to the caller's. Generated when absent."""
        inbound = self._header(request, 'REMOTE_MODEL_CORRELATION_HEADER',
                               CORRELATION_HEADER)
        return inbound or uuid.uuid4().hex

    def get_user_id(self, request):
        """The authenticated user, as a string, or ``None``."""
        user = getattr(request, 'user', None)
        if user is not None and getattr(user, 'is_authenticated', False):
            return str(user.pk)
        if self._setting('REMOTE_MODEL_TRUST_IDENTITY_HEADERS', False):
            return self._header(request, 'REMOTE_MODEL_USER_HEADER',
                                USER_HEADER)
        return None

    def get_tenant(self, request):
        """The tenant being served, or ``None``.

        Django has no tenant concept, so this reads ``request.tenant`` -- what
        django-tenants and most in-house equivalents set -- and otherwise
        nothing, unless identity headers are trusted.
        """
        tenant = getattr(request, 'tenant', None)
        if tenant is not None:
            return str(getattr(tenant, 'pk', tenant))
        if self._setting('REMOTE_MODEL_TRUST_IDENTITY_HEADERS', False):
            return self._header(request, 'REMOTE_MODEL_TENANT_HEADER',
                                TENANT_HEADER)
        return None

    def get_backend_overrides(self, request):
        """Backend arguments this request needs, e.g. a per-tenant base URL.

        Empty by default. Whatever this returns keys the backend cache, so
        anything unbounded here -- a per-user URL, say -- will churn
        connection pools.
        """
        return {}

    def __call__(self, request):
        context = current_context().merge(
            tenant=self.get_tenant(request),
            user_id=self.get_user_id(request),
            correlation_id=self.get_correlation_id(request),
            backend=self.get_backend_overrides(request) or None,
        )
        token = set_context(context)
        try:
            with get_instrumentation().extract(request.headers):
                response = self.get_response(request)
        finally:
            reset_context(token)

        header = self._setting('REMOTE_MODEL_CORRELATION_HEADER',
                               CORRELATION_HEADER)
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

    def __init__(self, get_response):
        self.get_response = get_response
        # Raw, so secret references reach the verifier unresolved and a
        # rotated key is picked up without restarting the process.
        keys = SETTINGS.get_raw('REMOTE_MODEL_SIGNING_KEYS')
        if not keys:
            raise ConfigurationError(
                'RemoteSignatureMiddleware is installed but '
                'REMOTE_MODEL_SIGNING_KEYS is empty, so nothing could be '
                'verified. Configure the keys, or remove the middleware.'
            )
        self.prefixes = tuple(
            SETTINGS.get_value('REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES')
            or ('/',))
        self.verifier = SignatureVerifier(
            keys,
            max_age=SETTINGS.get_value('REMOTE_MODEL_SIGNATURE_MAX_AGE',
                                       DEFAULT_MAX_AGE),
            nonce_store=_build_nonce_store(),
        )

    def __call__(self, request):
        request.signed_by = None
        if not request.path.startswith(self.prefixes):
            return self.get_response(request)

        from .handler import HandlerError
        try:
            request.signed_by = self.verifier.verify(
                request.method, request.get_full_path(), request.headers,
                request.body)
        except HandlerError as e:
            # The shared nonce store did not answer: refuse, and say why,
            # rather than a 500 or a request served without the replay check.
            signature_logger.error('Refused a request to %s: %s', request.path, e)
            from django.http import HttpResponse
            return HttpResponse(json.dumps({'detail': str(e)}), status=e.status,
                                content_type='application/json')
        except SecurityError as e:
            signature_logger.warning(
                'Refused an unsigned or invalid request to %s: %s',
                request.path, e)
            from django.http import HttpResponse
            return HttpResponse(
                json.dumps({'detail': str(e)}),
                status=401, content_type='application/json')

        return self.get_response(request)


def _build_nonce_store():
    """The replay store named by settings, or ``None`` for the in-process default."""
    return instance_from_setting('REMOTE_MODEL_SIGNATURE_NONCE_STORE')
