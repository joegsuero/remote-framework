"""Flask: one extension for the app, a blueprint that serves a contract, a client per app.

::

    from flask import Flask
    from remote_framework.flask import RemoteFramework, contract_blueprint, remote_client
    from remote_framework.serving import signed

    app = Flask(__name__)
    app.config['REMOTE_SERVICES'] = {'catalog': {'url': 'https://catalog.internal/api'}}
    RemoteFramework(app)

    app.register_blueprint(
        contract_blueprint(Orders, {'Order': store}, authenticate=signed()),
        url_prefix='/api')

    @app.get('/storefront')
    def storefront():
        catalog = remote_client(Catalog)
        return [p.name for p in catalog.Product.objects.filter(active=True)]

:class:`RemoteFramework` reads the library's settings from ``app.config``,
wraps ``app.wsgi_app`` in the WSGI middlewares (deadline and context, and the
signature check when asked), answers another service's errors from the app's
own views, and keeps one client per service for the app. Each of those is
:mod:`remote_framework.wsgi`'s or :mod:`remote_framework.inbound`'s: nothing
here decides a rule of the contract, the transport or security.

The blueprint's routes run :class:`~remote_framework.serving.ContractApp`,
exactly as the ASGI and WSGI doors and the FastAPI router do, so a fake, a
Django server, a FastAPI one and a Flask one cannot disagree on what they
accept. Authentication is not optional, as with the doors: ``authenticate=``,
``before_request=`` functions that refuse whoever they do not recognise, or
``anonymous=True`` in so many words (ADR-023).
"""

import contextlib
import threading

try:
    from flask import Blueprint, current_app, g, jsonify, request
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.flask needs Flask, which is not installed. Install the "
        "flask extra: pip install 'remote-framework[flask]'") from error

from .binding.rest import HEALTH_PATH
from .contract import ServiceSpec, contract_of
from .exceptions import ConfigurationError
from .serving import ContractApp, Headers
from .serving import Request as ContractRequest
from .wsgi import (
    SIGNED_BY_ENVIRON,
    RemoteContextMiddleware,
    RemoteDeadlineMiddleware,
    RemoteSignatureMiddleware,
)

#: Where the extension keeps its per-app state: ``app.extensions['remote_framework']``.
EXTENSION = 'remote_framework'

#: The methods a contract route accepts from Flask. The contract decides which
#: of them an operation answers: anything else is its 405, with ``Allow``.
_METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE']


# --- THE EXTENSION -------------------------------------------------------------

class RemoteFramework:
    """The library in a Flask app: settings, middlewares, error answers, clients.

    ``RemoteFramework(app)``, or ``remote = RemoteFramework()`` and
    ``remote.init_app(app)`` in an application factory. On ``init_app``:

    - every ``REMOTE_MODEL_*`` key and ``REMOTE_SERVICES`` in ``app.config``
      is configured, as :func:`~remote_framework.configure` would, and checked
      as strictly: a misspelt name is refused, not ignored;
    - ``app.wsgi_app`` is wrapped in :class:`~remote_framework.wsgi.RemoteDeadlineMiddleware`
      (``deadline=False`` to leave it out) and
      :class:`~remote_framework.wsgi.RemoteContextMiddleware` (``context=False``),
      and, with ``signatures=True``, :class:`~remote_framework.wsgi.RemoteSignatureMiddleware`
      outermost, which refuses to start without ``REMOTE_MODEL_SIGNING_KEYS``;
    - :func:`install_error_handlers` runs, unless ``error_handlers=False``.
    """

    def __init__(self, app=None, context=True, deadline=True, signatures=False,
                 error_handlers=True):
        self.context = context
        self.deadline = deadline
        self.signatures = signatures
        self.error_handlers = error_handlers
        self.app = app
        if app is not None:
            self.init_app(app)

    def init_app(self, app):
        """Install the library in ``app``. Raises on any setting it would have to ignore."""
        if EXTENSION in app.extensions:
            # Twice would wrap the middlewares twice: a signed request
            # checked a second time finds its nonce spent, and is refused.
            raise ConfigurationError(
                f'RemoteFramework is already installed in {app.name!r}; install it once')
        _configure_from(app.config)
        wrapped = app.wsgi_app
        if self.deadline:
            wrapped = RemoteDeadlineMiddleware(wrapped)
        if self.context:
            wrapped = RemoteContextMiddleware(wrapped)
        if self.signatures:
            # Outermost: it reads the whole body to check it, and the context
            # middleware inside takes the key id it verified as the user.
            wrapped = RemoteSignatureMiddleware(wrapped)
        app.wsgi_app = wrapped
        if self.error_handlers:
            install_error_handlers(app)
        app.extensions[EXTENSION] = _State()
        return app

    def client(self, service, backend=None):
        """The generated client of ``service`` for the current app. See :func:`remote_client`."""
        return remote_client(service, backend=backend, app=self.app)

    def override(self, service, backend, app=None):
        """Within the block, the app's client of ``service`` uses ``backend``.

        For tests: ``with remote.override(Catalog, catalog_fake.backend(versioned=False)):``
        and every view that asks :func:`remote_client` for ``Catalog`` reaches
        the fake, in process. What it replaced is restored on the way out.
        """
        return _state(app or self.app).override(service, backend)

    def close_clients(self, app=None):
        """Close every client this app opened. Call it when the process shuts down."""
        _state(app or self.app).close()


def _configure_from(config):
    from . import config as settings
    found = {name: value for name, value in config.items()
             if name == 'REMOTE_SERVICES' or name.startswith('REMOTE_MODEL_')}
    if not found:
        return
    # The library's settings are process-wide, as Django's are. A second app
    # in the same process, or a configure() call before this one, with
    # another value for the same name would lose to whichever ran last
    # without a word: one app signing with the other's key, say.
    configured = vars(settings.AGNOSTIC_SETTINGS)
    clashes = sorted(name for name, value in found.items()
                     if name in configured and configured[name] != value)
    if clashes:
        raise ConfigurationError(
            f'{", ".join(clashes)}: this app\'s config says otherwise than what is '
            f'already configured in this process, by configure() or another Flask app. '
            f'The settings are process-wide, so one of the two would silently lose: give '
            f'them the same value, or run the apps in separate processes.')
    settings.configure(**found)


class _State:
    """One app's clients, and the backends a test put in their place."""

    def __init__(self):
        self.clients = {}
        self.overrides = {}
        self.lock = threading.Lock()

    def client(self, spec, service, backend):
        from .client import backend_for
        from .client import client as make_client
        with self.lock:
            # A backend handed in, or one a test put in place, is used as it
            # is and not kept: its lifetime is whoever made it.
            chosen = backend if backend is not None else self.overrides.get(spec)
            if chosen is not None:
                return make_client(service, backend=chosen)
            client = self.clients.get(spec)
            if client is None:
                # HTTP or gRPC, as REMOTE_SERVICES says (ADR-025).
                client = self.clients[spec] = make_client(service,
                                                          backend=backend_for(service))
            return client

    @contextlib.contextmanager
    def override(self, service, backend):
        spec = _spec(service)
        with self.lock:
            had, before = spec in self.overrides, self.overrides.get(spec)
            self.overrides[spec] = backend
        try:
            yield backend
        finally:
            with self.lock:
                if had:
                    self.overrides[spec] = before
                else:
                    self.overrides.pop(spec, None)

    def close(self):
        with self.lock:
            clients, self.clients = list(self.clients.values()), {}
        for client in clients:
            backend = client.backend
            close = getattr(backend, 'close', None) or getattr(
                getattr(backend, 'transport', None), 'close', None)
            if close is not None:
                close()


def _spec(service):
    return service if isinstance(service, ServiceSpec) else contract_of(service)


def _state(app=None):
    app = app if app is not None else current_app._get_current_object()
    state = app.extensions.get(EXTENSION)
    if state is None:
        raise ConfigurationError(
            f'RemoteFramework is not installed in {app.name!r}, so it has no clients to '
            f'give. Call RemoteFramework(app), or remote.init_app(app) in the factory')
    return state


# --- CALLING A CONTRACT FROM A VIEW ----------------------------------------------

def remote_client(service, backend=None, app=None):
    """The generated client of ``service`` for the current app, synchronous.

    One per service and app, over the backend ``REMOTE_SERVICES[<name>]`` asks
    for -- ``HttpBackend``, or the gRPC one for a ``grpc(s)://`` url -- unless
    ``backend`` is given, or a test put one in its place with
    :meth:`RemoteFramework.override`. Needs :class:`RemoteFramework` installed
    in the app; ``app`` defaults to Flask's ``current_app``.
    """
    return _state(app).client(_spec(service), service, backend)


# --- SERVING A CONTRACT -------------------------------------------------------

def contract_blueprint(service, stores, authenticate=None, before_request=None,
                       anonymous=False, actions=None, hooks=None, idempotency=True, name=None):
    """A ``Blueprint`` serving ``service`` over ``stores`` (resource name -> Store).

    Register it under any ``url_prefix``. Who the caller is, decided one of
    three ways, and one has to be chosen:

    - ``authenticate=``: what a door takes, e.g. ``serving.signed()``;
    - ``before_request=``: Flask functions run before every contract route,
      that return a response to refuse a caller -- :func:`signed`, or the
      project's own. Whoever they leave in ``g.remote_caller`` is who a
      contract's ``callers=`` is checked against;
    - ``anonymous=True``: the blueprint serves anyone.

    Behind :class:`RemoteFramework` with ``signatures=True``, the key id the
    middleware verified is the caller, and is not checked a second time.
    The liveness route, ``<prefix>/_health``, answers before any of this: a
    probe cannot authenticate. ``name`` is the blueprint's, by default
    ``remote_<service>_<version>``.
    """
    spec = _spec(service)
    if not isinstance(spec, ServiceSpec):
        raise ConfigurationError(f'{service!r} is a resource; serve the service')
    checks = list(before_request or ())
    if authenticate is None and not checks and not anonymous:
        raise ConfigurationError(
            f'{spec.name} {spec.version}: no authenticate=, no before_request= and no '
            f'anonymous=True. The blueprint serves whoever reaches it, so it has to be '
            f'told how to know who that is -- authenticate=signed() checks request '
            f'signatures -- or told anonymous=True in so many words')
    if anonymous and (authenticate is not None or checks):
        raise ConfigurationError(
            f'{spec.name} {spec.version}: anonymous=True and a way to authenticate; '
            f'choose one')
    # The before_request functions have already decided by the time a route
    # runs, so without authenticate= the app itself is anonymous.
    app = ContractApp(spec, stores, authenticate=authenticate,
                      anonymous=authenticate is None, actions=actions, hooks=hooks,
                      idempotency=idempotency)
    blueprint = Blueprint(name or f'remote_{spec.name}_{spec.version}'.replace('.', '_'),
                          __name__)

    @blueprint.before_request
    def run_checks():
        # Not on the liveness route, which a probe that cannot authenticate
        # has to reach. The first check that answers refuses the request.
        if request.endpoint == f'{blueprint.name}.health':
            return None
        for check in checks:
            refusal = check()
            if refusal is not None:
                return refusal
        return None

    blueprint.add_url_rule(HEALTH_PATH, 'health', lambda: jsonify(app.health()),
                           methods=['GET'])
    blueprint.add_url_rule('/<path:path>', 'contract', _view(app), methods=_METHODS)
    blueprint.contract_app = app
    return blueprint


def _view(app):
    def view(path):
        full = request.path
        routed = '/' + path
        # The blueprint's prefix, and the script root of a mounted app, are
        # whatever stands before the path the converter matched: the links of
        # a page and the signed path both need them.
        root = full[:-len(routed)] if full.endswith(routed) else ''
        answer = app.handle(ContractRequest(
            method=request.method, path=routed, root=request.script_root + root,
            query_string=request.environ.get('QUERY_STRING', ''),
            headers=Headers(request.headers.items()),
            body=request.get_data(cache=True), scheme=request.scheme, host=request.host,
            # Whoever a before_request function authenticated; never a header.
            identity=g.get('remote_caller'),
            signed_by=request.environ.get(SIGNED_BY_ENVIRON)))
        headers = answer.all_headers()
        response = current_app.response_class(answer.body, status=answer.status,
                                              headers=headers)
        if not any(key.lower() == 'content-type' for key, _ in headers):
            # Flask would call an empty 204 text/html; the other doors send none.
            del response.headers['Content-Type']
        return response
    return view


# --- WHO IS CALLING --------------------------------------------------------------

def signed(keys=None, max_age=None, nonce_store=None):
    """A ``before_request`` function that requires the framework's HMAC signature.

    ``contract_blueprint(Inventory, stores, before_request=[signed()])``, or
    ``some_blueprint.before_request(signed())`` over a blueprint of the app's
    own views. ``keys`` defaults to ``REMOTE_MODEL_SIGNING_KEYS``; the caller
    -- the key id it signed with -- is left in ``g.remote_caller``. A missing
    or bad signature is a 401; a shared nonce store that cannot answer, its
    503. For every view of the app at once, ``RemoteFramework(app,
    signatures=True)`` checks the same signature in the WSGI middleware.
    """
    from .exceptions import SecurityError
    from .handler import HandlerError
    from .serving import signed as door_signed
    authenticate = door_signed(keys=keys, max_age=max_age, nonce_store=nonce_store)

    def check():
        try:
            g.remote_caller = authenticate(ContractRequest(
                method=request.method, path=request.path, root=request.script_root,
                query_string=request.environ.get('QUERY_STRING', ''),
                headers=Headers(request.headers.items()),
                # Cached: the view reads the same bytes the signature covered.
                body=request.get_data(cache=True),
                signed_by=request.environ.get(SIGNED_BY_ENVIRON)))
        except SecurityError as error:
            return jsonify(detail=str(error)), 401
        except HandlerError as error:       # the shared nonce store did not answer
            return jsonify(detail=str(error)), error.status
        return None
    return check


# --- ANSWERING FOR ANOTHER SERVICE -------------------------------------------------

def install_error_handlers(app):
    """Answer the generated client's errors from the app's own views.

    A view that calls another service and lets its error escape gets a 500
    from Flask. With these handlers it is answered by whose fault it is, by
    the rules FastAPI's ``install_error_handlers`` answers with
    (:func:`remote_framework.inbound.remote_error_answer`): the other
    service's 400 is a 400 with its errors by field, its 404 a 404, its 409 a
    409; down, out of time or cut by the breaker, a 503 or 504; anything else
    a 502. :class:`RemoteFramework` installs them unless told not to. The
    contract's own routes need none of this: the handler answers those.
    """
    from .inbound import remote_error_answer, remote_error_kinds

    def handler(error):
        status, body = remote_error_answer(error)
        return jsonify(body), status

    for kind in remote_error_kinds():
        app.register_error_handler(kind, handler)
    return app


__all__ = ['RemoteFramework', 'contract_blueprint', 'install_error_handlers', 'remote_client',
           'signed']
