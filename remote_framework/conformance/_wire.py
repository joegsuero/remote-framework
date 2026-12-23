"""The client's real HTTP backend, reaching an app in this process instead of a socket.

What is under test is a server, so everything the client does stays real: the
binding writes the URL and the body, the pipeline adds its headers, the
backend reads the status and raises the typed error. Only the socket is
replaced, by a call into the app as an ASGI or WSGI server would make it --
the same scope or environ, the same mount point -- so an adapter that routes
or reads a request differently from the servers it will run under is caught
here and not in production.
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
from collections.abc import Callable, Mapping
from typing import Any, cast
from urllib.parse import unquote, unquote_to_bytes, urlencode, urlsplit

from ..codec import dumps

#: ``(method, path, query, headers, body) -> (status, headers, body)``: one
#: request into the app, the path including every prefix the client sent.
Call = Callable[[str, str, str, 'dict[str, str]', bytes], 'tuple[int, dict[str, str], bytes]']

HOST = 'conformance.test'


class Answer:
    """The part of a response the backend reads, whichever door wrote it."""

    def __init__(self, status: int, headers: Mapping[str, str], content: bytes,
                 url: str) -> None:
        self.status_code = status
        self.headers = {name.lower(): value for name, value in headers.items()}
        self.content = content
        self.url = url
        # Nothing here follows a redirect: a door that answers one where the
        # contract says a record is has broken the contract, and the backend's
        # error says so.
        self.is_redirect = False

    @property
    def text(self) -> str:
        return self.content.decode('utf-8', errors='replace')

    def json(self) -> Any:
        return json.loads(self.content.decode('utf-8'))


def _request(effect: Any, defaults: Mapping[str, str]) -> tuple[str, str, dict[str, str], bytes]:
    """``(path, query, headers, body)`` of one request, as the wire carries it."""
    url = urlsplit(effect.url)
    params = effect.kwargs.get('params') or {}
    # Repeated, not joined: a member with a comma in it is one member.
    query = urlencode([(name, str(item)) for name, value in params.items()
                       for item in (value if isinstance(value, (list, tuple)) else [value])]
                      ) if params else url.query
    headers = {**defaults, **(effect.kwargs.get('headers') or {})}
    body: bytes = b''
    if effect.kwargs.get('json') is not None:
        body = dumps(effect.kwargs['json']).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    elif effect.kwargs.get('data') is not None:
        data = effect.kwargs['data']
        body = data.encode('utf-8') if isinstance(data, str) else bytes(data)
    headers['Host'] = url.netloc or HOST
    return url.path, query, headers, body


class InProcessTransport:
    """Stands in for the backend's transport: ``send(effect)`` and ``close()``."""

    rotation = None

    def __init__(self, call: Call, defaults: Mapping[str, str] | None = None) -> None:
        self.call = call
        #: The backend's own default headers (``Accept``, ``User-Agent``),
        #: which a real transport sends with every request.
        self.defaults = dict(defaults or {})

    def send(self, effect: Any) -> Answer:
        path, query, headers, body = _request(effect, self.defaults)
        status, answered, content = self.call(effect.method, path, query, headers, body)
        return Answer(status, answered, content, effect.url)

    def close(self) -> None:
        pass


class AsyncInProcessTransport:
    """The asynchronous backend's: ``await send(effect)`` and ``await aclose()``."""

    rotation = None

    def __init__(self, call: Callable[..., Any], defaults: Mapping[str, str] | None = None
                 ) -> None:
        self.call = call
        self.defaults = dict(defaults or {})

    async def send(self, effect: Any) -> Answer:
        path, query, headers, body = _request(effect, self.defaults)
        status, answered, content = await self.call(effect.method, path, query, headers, body)
        return Answer(status, answered, content, effect.url)

    async def aclose(self) -> None:
        pass


# --- into an ASGI app ------------------------------------------------------------

def asgi_call(app: Any, mount: str = '') -> Callable[..., Any]:
    """An awaitable :data:`Call` into an ASGI ``app`` that a server mounts at ``mount``.

    The scope is what uvicorn and hypercorn send: ``path`` is the whole path,
    mount point included and percent-decoded, and ``root_path`` is the mount
    point.
    """
    async def call(method: str, path: str, query: str, headers: dict[str, str],
                   body: bytes) -> tuple[int, dict[str, str], bytes]:
        scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
                 'http_version': '1.1', 'method': method, 'path': unquote(path),
                 'raw_path': path.encode('utf-8'), 'root_path': mount,
                 'query_string': query.encode('latin-1'), 'scheme': 'http',
                 'server': (HOST, 80), 'client': ('127.0.0.1', 50000),
                 'headers': [(name.lower().encode('latin-1'), value.encode('latin-1'))
                             for name, value in headers.items()]}
        sent: list[dict[str, Any]] = []
        delivered = False
        finished = asyncio.Event()

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if delivered:
                # After the body, a client that is still there until the
                # response is written, and gone then, as over a socket.
                await finished.wait()
                return {'type': 'http.disconnect'}
            delivered = True
            return {'type': 'http.request', 'body': body, 'more_body': False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)
            if message['type'] == 'http.response.body' and not message.get('more_body'):
                finished.set()

        await app(scope, receive, send)
        start = next((m for m in sent if m['type'] == 'http.response.start'), None)
        if start is None:
            raise AssertionError(f'the ASGI app answered {method} {path} without starting '
                                 'a response: a server would close the connection')
        content = b''.join(m.get('body', b'') for m in sent
                           if m['type'] == 'http.response.body')
        answered = {name.decode('latin-1'): value.decode('latin-1')
                    for name, value in start.get('headers', [])}
        return start['status'], answered, content
    return call


def blocking(call: Callable[..., Any]) -> Call:
    """A blocking :data:`Call` out of an awaitable one, each request in its own loop."""
    def run(method: str, path: str, query: str, headers: dict[str, str],
            body: bytes) -> tuple[int, dict[str, str], bytes]:
        return cast('tuple[int, dict[str, str], bytes]',
                    asyncio.run(call(method, path, query, headers, body)))
    return run


# --- into a WSGI app -------------------------------------------------------------

def wsgi_call(app: Any, mount: str = '') -> Call:
    """A :data:`Call` into a WSGI ``app`` that a server mounts at ``mount``.

    The environ is what gunicorn and mod_wsgi build: ``SCRIPT_NAME`` is the
    mount point and ``PATH_INFO`` the rest.
    """
    def call(method: str, path: str, query: str, headers: dict[str, str],
             body: bytes) -> tuple[int, dict[str, str], bytes]:
        if mount and not path.startswith(mount):
            raise AssertionError(f'{path} is not under the mount point {mount}')
        environ: dict[str, Any] = {
            'REQUEST_METHOD': method, 'SCRIPT_NAME': mount,
            # PEP 3333: the path arrives percent-decoded, as latin-1 decoded bytes.
            'PATH_INFO': unquote_to_bytes(path[len(mount):]).decode('latin-1'),
            'QUERY_STRING': query, 'SERVER_NAME': HOST, 'SERVER_PORT': '80',
            'SERVER_PROTOCOL': 'HTTP/1.1', 'REMOTE_ADDR': '127.0.0.1',
            'CONTENT_LENGTH': str(len(body)), 'wsgi.input': io.BytesIO(body),
            'wsgi.errors': sys.stderr, 'wsgi.version': (1, 0), 'wsgi.url_scheme': 'http',
            'wsgi.multithread': True, 'wsgi.multiprocess': False, 'wsgi.run_once': False}
        for name, value in headers.items():
            key = name.upper().replace('-', '_')
            if key == 'CONTENT_LENGTH':
                continue
            environ[key if key == 'CONTENT_TYPE' else f'HTTP_{key}'] = value
        started: dict[str, Any] = {}

        def start_response(status: str, response_headers: list[tuple[str, str]],
                           exc_info: Any = None) -> Callable[[bytes], object]:
            started['status'] = int(status.split()[0])
            started['headers'] = dict(response_headers)
            return lambda data: None

        iterable = app(environ, start_response)
        try:
            content = b''.join(iterable)
        finally:
            close = getattr(iterable, 'close', None)
            if close is not None:
                close()
        if 'status' not in started:
            raise AssertionError(f'the WSGI app answered {method} {path} without calling '
                                 'start_response')
        return started['status'], started['headers'], content
    return call


def threaded(call: Call) -> Callable[..., Any]:
    """An awaitable :data:`Call` out of a blocking one, run in a worker thread
    as an ASGI-to-WSGI bridge would."""
    async def run(method: str, path: str, query: str, headers: dict[str, str],
                  body: bytes) -> tuple[int, dict[str, str], bytes]:
        return await asyncio.to_thread(call, method, path, query, headers, body)
    return run
