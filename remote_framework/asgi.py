"""Serve a contract as an ASGI application: FastAPI, Starlette, Litestar, uvicorn.

::

    from remote_framework.asgi import asgi_app
    from remote_framework.handler import MemoryStore
    from remote_framework.serving import signed

    catalogo = asgi_app(Catalogo, {'Producto': store}, authenticate=signed())
    app.mount('/api', catalogo)          # FastAPI or Starlette

Everything but the protocol is :class:`~remote_framework.serving.ContractApp`.
Stores are synchronous, so each request's handler call runs in a thread
(``asyncio.to_thread``, which carries the request's context with it: the
deadline, the correlation id and the trace survive the hop). Pass
``run_sync=`` to run them some other way -- Django's ``sync_to_async`` for a
``DjangoStore``, for instance.
"""

import asyncio

from .serving import ContractApp, Headers, Request, reason  # noqa: F401


def asgi_app(service, stores, authenticate=None, anonymous=False, run_sync=None,
             actions=None, hooks=None, idempotency=True):
    """An ASGI application serving ``service`` over ``stores`` (name -> Store).

    ``actions`` maps a resource name to ``{action: implementation}`` (ADR-018).
    ``idempotency``: where answers to ``Idempotency-Key`` writes are kept
    (``remote_framework.idempotency``, ADR-028); ``False`` keeps none.
    """
    app = ContractApp(service, stores, authenticate=authenticate, anonymous=anonymous,
                      actions=actions, hooks=hooks, idempotency=idempotency)
    run = run_sync or (lambda function, *args: asyncio.to_thread(function, *args))

    async def application(scope, receive, send):
        if scope['type'] == 'lifespan':
            await _lifespan(receive, send)
            return
        if scope['type'] != 'http':
            raise ValueError(f"cannot serve an ASGI {scope['type']!r} connection")

        body = b''
        while True:
            message = await receive()
            body += message.get('body', b'')
            if not message.get('more_body', False):
                break

        headers = Headers((name.decode('latin-1'), value.decode('latin-1'))
                          for name, value in scope.get('headers', ()))
        root = scope.get('root_path', '') or ''
        path = scope['path']
        # Servers and frameworks disagree on whether `path` includes the mount
        # point; strip it when it is there.
        if root and path.startswith(root):
            path = path[len(root):] or '/'
        server = scope.get('server') or ('localhost', None)
        host = headers.get('host') or (
            f'{server[0]}:{server[1]}' if server[1] else server[0])
        request = Request(method=scope['method'], path=path, root=root,
                          query_string=scope.get('query_string', b'').decode('latin-1'),
                          headers=headers, body=body,
                          scheme=scope.get('scheme', 'http'), host=host)

        response = await run(app.handle, request)
        await send({'type': 'http.response.start', 'status': response.status,
                    'headers': [(name.lower().encode('latin-1'), value.encode('latin-1'))
                                for name, value in response.all_headers()]})
        await send({'type': 'http.response.body', 'body': response.body})

    application.contract_app = app
    return application


async def _lifespan(receive, send):
    while True:
        message = await receive()
        if message['type'] == 'lifespan.startup':
            await send({'type': 'lifespan.startup.complete'})
        elif message['type'] == 'lifespan.shutdown':
            await send({'type': 'lifespan.shutdown.complete'})
            return
