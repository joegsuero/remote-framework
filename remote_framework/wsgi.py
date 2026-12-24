"""Serve a contract as a WSGI application: Flask, gunicorn, any WSGI server.

::

    from remote_framework.wsgi import wsgi_app
    from remote_framework.serving import signed

    application = wsgi_app(Catalog, {'Product': store}, authenticate=signed())

    # Flask: under /api, beside the app's own routes
    from werkzeug.middleware.dispatcher import DispatcherMiddleware
    app.wsgi_app = DispatcherMiddleware(app.wsgi_app, {'/api': application})

The same module has the three middlewares the Django adapter has, as plain
WSGI, for an app's *own* routes -- a Flask app's views, say:
:class:`RemoteSignatureMiddleware`, :class:`RemoteContextMiddleware` and
:class:`RemoteDeadlineMiddleware`. Their rules are
:mod:`remote_framework.inbound`'s, shared with every other framework.

Everything but the protocol is :class:`~remote_framework.serving.ContractApp`.
"""

from __future__ import annotations

import io
import json
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast

from . import inbound
from .context import calling_as, current_context
from .deadlines import deadline
from .observability import answered
from .serving import ContractApp, Headers, Request, Response, max_body_size, reason, too_large
from .signing import request_target

#: Where :class:`RemoteSignatureMiddleware` leaves the key id it verified:
#: ``request.environ['remote.signed_by']`` in Flask.
SIGNED_BY_ENVIRON = 'remote.signed_by'

if TYPE_CHECKING:
    from typing import Protocol

    from _typeshed import OptExcInfo
    from _typeshed.wsgi import StartResponse, WSGIApplication, WSGIEnvironment

    class ContractWSGIApp(Protocol):
        """What :func:`wsgi_app` returns: a WSGI app that keeps its ``ContractApp``."""

        contract_app: ContractApp

        def __call__(self, environ: WSGIEnvironment,
                     start_response: StartResponse) -> Iterable[bytes]: ...


def _header_pairs(environ: WSGIEnvironment) -> Iterator[tuple[str, Any]]:
    for key, value in environ.items():
        if key.startswith('HTTP_'):
            yield key[5:].replace('_', '-'), value
        elif key in ('CONTENT_TYPE', 'CONTENT_LENGTH') and value:
            yield key.replace('_', '-'), value


def _text(value: str) -> str:
    # PEP 3333: paths arrive as bytes decoded as latin-1. A key with an accent
    # in it was UTF-8 on the wire.
    try:
        return value.encode('latin-1').decode('utf-8')
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def wsgi_app(service: Any, stores: Mapping[str, Any],
             authenticate: Callable[[Request], Any] | None = None, anonymous: bool = False,
             actions: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
             hooks: Mapping[str, Any] | None = None,
             idempotency: Any = True,
             scopes: Mapping[str, Mapping[str, Callable[[], Any]]] | None = None,
             limits: Any = True) -> ContractWSGIApp:
    """A WSGI application serving ``service`` over ``stores`` (name -> Store).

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
    # At startup, not as a 500 on the first request that reaches an async part.
    app.refuse_without_a_loop('wsgi_app()')

    def application(environ: WSGIEnvironment,
                    start_response: StartResponse) -> Iterable[bytes]:
        body = read_body(environ)
        if body is None:
            return _respond(start_response, too_large(cast(int, max_body_size())))
        host = environ.get('HTTP_HOST') or (
            f"{environ.get('SERVER_NAME', 'localhost')}:{environ.get('SERVER_PORT', '80')}")
        request = Request(method=environ['REQUEST_METHOD'],
                          path=_text(environ.get('PATH_INFO') or '/'),
                          root=_text(environ.get('SCRIPT_NAME', '')),
                          query_string=environ.get('QUERY_STRING', ''),
                          headers=Headers(_header_pairs(environ)), body=body,
                          scheme=environ.get('wsgi.url_scheme', 'http'), host=host,
                          signed_by=environ.get(SIGNED_BY_ENVIRON))
        return _respond(start_response, app.handle(request))

    wsgi = cast('ContractWSGIApp', application)
    wsgi.contract_app = app
    return wsgi


# --- THE MIDDLEWARES -----------------------------------------------------------
#
# Each one is plain WSGI: ``app.wsgi_app = RemoteContextMiddleware(app.wsgi_app)``
# in Flask, or around any WSGI callable. What they install lasts while the
# wrapped app is called: a response that streams after returning -- a
# generator that does remote work as it is consumed -- runs outside it, as a
# streaming response does under Django's middlewares.

def headers_of(environ: WSGIEnvironment) -> Headers:
    """A WSGI environ's headers, looked up without regard to case."""
    return Headers(_header_pairs(environ))


def _paths(environ: WSGIEnvironment) -> tuple[str, str]:
    """``(path, request target)``, mount point included: what is routed, and what was signed."""
    path = _text(environ.get('SCRIPT_NAME', '')) + _text(environ.get('PATH_INFO') or '/')
    return path, request_target(path, environ.get('QUERY_STRING', ''))


def _respond(start_response: StartResponse, response: Response) -> list[bytes]:
    start_response(f'{response.status} {reason(response.status)}', response.all_headers())
    return [response.body]


def read_body(environ: WSGIEnvironment) -> bytes | None:
    """The request's body, or ``None`` when it is over ``REMOTE_MODEL_MAX_BODY_SIZE``.

    A ``CONTENT_LENGTH`` over the limit is refused before a byte is read, and
    a chunked body is read at most one byte past the limit.
    """
    limit = max_body_size()
    stream = environ.get('wsgi.input')
    if stream is None:
        return b''
    try:
        length = int(environ.get('CONTENT_LENGTH') or 0)
    except ValueError:
        length = 0
    if limit is not None and length > limit:
        return None
    if length > 0:
        return stream.read(length)
    # A chunked body has no length; the server says when reading to the end
    # is safe (werkzeug, gunicorn and waitress set this).
    if not environ.get('wsgi.input_terminated'):
        return b''
    body = stream.read() if limit is None else stream.read(limit + 1)
    return None if limit is not None and len(body) > limit else body


class RemoteDeadlineMiddleware:
    """Run each request under the tighter of the caller's budget and ``REMOTE_MODEL_DEADLINE``.

    Every call this service makes while serving the request inherits what is
    left, instead of starting a fresh budget. With no header and no
    ``REMOTE_MODEL_DEADLINE``, it does nothing. The budget bounds the calls
    the request makes; it does not cancel the request itself.
    """

    def __init__(self, app: WSGIApplication) -> None:
        self.app = app

    def __call__(self, environ: WSGIEnvironment,
                 start_response: StartResponse) -> Iterable[bytes]:
        budget = inbound.deadline_for(headers_of(environ))
        if budget is None:
            return self.app(environ, start_response)
        with deadline(budget):
            return self.app(environ, start_response)


class RemoteContextMiddleware:
    """Populate the request context from the inbound request, and echo the correlation id.

    What it adopts, by :mod:`remote_framework.inbound`'s rules: the
    correlation id (generated when absent); the caller's trace; and user and
    tenant -- the user is the key id :class:`RemoteSignatureMiddleware`
    verified, when it runs in front of this one, and each comes from its
    header only when ``REMOTE_MODEL_TRUST_IDENTITY_HEADERS`` says a gateway
    vouches for it.

    Subclass and override :meth:`get_user_id`, :meth:`get_tenant` or
    :meth:`get_backend_overrides` to read them from wherever the app keeps
    them.
    """

    def __init__(self, app: WSGIApplication) -> None:
        self.app = app

    def get_user_id(self, environ: WSGIEnvironment) -> str | None:
        """The authenticated user, as a string, or ``None``."""
        signed_by = environ.get(SIGNED_BY_ENVIRON)
        caller = signed_by if isinstance(signed_by, str) and signed_by else None
        # Under a list of trusted callers, the user a signer names wins over
        # the signer itself; otherwise the signer does, as it always has.
        return inbound.user_for(headers_of(environ), caller, caller=caller)

    def get_tenant(self, environ: WSGIEnvironment) -> str | None:
        """The tenant being served, or ``None``: its header, when trusted."""
        return inbound.trusted_tenant(headers_of(environ),
                                      caller=environ.get(SIGNED_BY_ENVIRON))

    def get_backend_overrides(self, environ: WSGIEnvironment) -> Mapping[str, Any]:
        """Backend arguments this request needs, e.g. a per-tenant base URL.

        Empty by default. Whatever this returns keys the backend cache, so
        anything unbounded here -- a per-user URL, say -- will churn
        connection pools.
        """
        return {}

    def __call__(self, environ: WSGIEnvironment,
                 start_response: StartResponse) -> Iterable[bytes]:
        headers = headers_of(environ)
        context = current_context().merge(
            tenant=self.get_tenant(environ),
            user_id=self.get_user_id(environ),
            correlation_id=inbound.correlation_id_for(headers),
            backend=self.get_backend_overrides(environ) or None,
        )
        header = inbound.correlation_header()

        def start_with_correlation_id(
                status: str, response_headers: list[tuple[str, str]],
                exc_info: OptExcInfo | None = None) -> Callable[[bytes], object]:
            answered(int(status.split(' ', 1)[0]))
            if header:
                # Echoed back so the caller can quote it in a bug report;
                # replacing, not adding, as Django's response[header] = does.
                response_headers = [(key, value) for key, value in response_headers
                                    if key.lower() != header.lower()]
                # Set: correlation_id_for never answers None.
                response_headers.append((header, cast(str, context.correlation_id)))
            return start_response(status, response_headers, exc_info)

        with inbound.serving(context, headers, method=environ.get('REQUEST_METHOD', 'GET')):
            return self.app(environ, start_with_correlation_id)


class RemoteSignatureMiddleware:
    """Refuse requests that are not signed, stale, or already seen.

    For the paths ``REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES`` names (every
    path when unset), with the keys of ``REMOTE_MODEL_SIGNING_KEYS``. Built
    with no keys, it refuses to start: a signature check that silently does
    not run is worse than none.

    Put it **outermost**: it reads the whole body to check it, then hands the
    same bytes to the app. The key id that signed the request is the current
    caller (:func:`~remote_framework.context.current_caller`) while the app
    serves it, and is left in ``environ['remote.signed_by']``, so a contract
    door (:func:`wsgi_app`) behind it takes that caller rather than checking
    the signature a second time.
    """

    def __init__(self, app: WSGIApplication) -> None:
        self.app = app
        self.gate = inbound.SignatureGate('RemoteSignatureMiddleware')

    def __call__(self, environ: WSGIEnvironment,
                 start_response: StartResponse) -> Iterable[bytes]:
        path, full_path = _paths(environ)
        if not self.gate.applies_to(path):
            return self.app(environ, start_response)

        body = read_body(environ)
        if body is None:
            return _respond(start_response, too_large(cast(int, max_body_size())))
        signed_by, refusal = self.gate.check(environ['REQUEST_METHOD'], path, full_path,
                                             headers_of(environ), body)
        if refusal is not None:
            status, data, headers = refusal
            payload = json.dumps(data).encode('utf-8')
            start_response(f'{status} {HTTPStatus(status).phrase}',
                           [('Content-Type', 'application/json'),
                            ('Content-Length', str(len(payload))), *headers])
            return [payload]

        environ = {**environ, 'wsgi.input': io.BytesIO(body),
                   'CONTENT_LENGTH': str(len(body)), SIGNED_BY_ENVIRON: signed_by}
        with calling_as(signed_by):
            return self.app(environ, start_response)


class RemoteErrorMiddleware:
    """Answer another service's error that escapes the app's own views.

    The WSGI form of :class:`remote_framework.asgi.RemoteErrorMiddleware`,
    by the same rules (``inbound.remote_error_answer``). An error raised while
    the response is being streamed, after its status was sent, is the
    server's: it cannot be answered any more.
    """

    def __init__(self, app: WSGIApplication) -> None:
        self.app = app

    def __call__(self, environ: WSGIEnvironment,
                 start_response: StartResponse) -> Iterable[bytes]:
        from .inbound import remote_error_answer
        try:
            return self.app(environ, start_response)
        except Exception as error:
            answer = remote_error_answer(error)
            if answer is None:
                raise
            status, data, headers = answer
            answered(status)
            payload = json.dumps(data).encode('utf-8')
            start_response(f'{status} {HTTPStatus(status).phrase}',
                           [('Content-Type', 'application/json'),
                            ('Content-Length', str(len(payload))), *headers],
                           sys.exc_info())
            return [payload]


__all__ = ['RemoteContextMiddleware', 'RemoteDeadlineMiddleware', 'RemoteErrorMiddleware',
           'RemoteSignatureMiddleware',
           'headers_of', 'wsgi_app']
