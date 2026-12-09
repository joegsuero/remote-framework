"""Serve a contract as a WSGI application: Flask, gunicorn, any WSGI server.

::

    from remote_framework.wsgi import wsgi_app
    from remote_framework.serving import signed

    application = wsgi_app(Catalogo, {'Producto': store}, authenticate=signed())

    # Flask: under /api, beside the app's own routes
    from werkzeug.middleware.dispatcher import DispatcherMiddleware
    app.wsgi_app = DispatcherMiddleware(app.wsgi_app, {'/api': application})

Everything but the protocol is :class:`~remote_framework.serving.ContractApp`.
"""

from .serving import ContractApp, Headers, Request, reason


def _header_pairs(environ):
    for key, value in environ.items():
        if key.startswith('HTTP_'):
            yield key[5:].replace('_', '-'), value
        elif key in ('CONTENT_TYPE', 'CONTENT_LENGTH') and value:
            yield key.replace('_', '-'), value


def _text(value):
    # PEP 3333: paths arrive as bytes decoded as latin-1. A key with an accent
    # in it was UTF-8 on the wire.
    try:
        return value.encode('latin-1').decode('utf-8')
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def wsgi_app(service, stores, authenticate=None, anonymous=False, actions=None,
             hooks=None, idempotency=True):
    """A WSGI application serving ``service`` over ``stores`` (name -> Store).

    ``actions`` maps a resource name to ``{action: implementation}`` (ADR-018).
    ``idempotency``: where answers to ``Idempotency-Key`` writes are kept
    (``remote_framework.idempotency``, ADR-028); ``False`` keeps none.
    """
    app = ContractApp(service, stores, authenticate=authenticate, anonymous=anonymous,
                      actions=actions, hooks=hooks, idempotency=idempotency)

    def application(environ, start_response):
        try:
            length = int(environ.get('CONTENT_LENGTH') or 0)
        except ValueError:
            length = 0
        body = environ['wsgi.input'].read(length) if length > 0 else b''
        host = environ.get('HTTP_HOST') or (
            f"{environ.get('SERVER_NAME', 'localhost')}:{environ.get('SERVER_PORT', '80')}")
        request = Request(method=environ['REQUEST_METHOD'],
                          path=_text(environ.get('PATH_INFO') or '/'),
                          root=_text(environ.get('SCRIPT_NAME', '')),
                          query_string=environ.get('QUERY_STRING', ''),
                          headers=Headers(_header_pairs(environ)), body=body,
                          scheme=environ.get('wsgi.url_scheme', 'http'), host=host)
        response = app.handle(request)
        start_response(f'{response.status} {reason(response.status)}',
                       response.all_headers())
        return [response.body]

    application.contract_app = app
    return application
