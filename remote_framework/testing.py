"""Testing without a network: the fake a contract generates, and the old mock.

:func:`fake` is the one to use. It serves the contract from memory with the
very code that serves it in production -- the
:class:`~remote_framework.handler.ResourceHandler` over a
:class:`~remote_framework.handler.MemoryStore` -- and the client reaches it
through its real HTTP backend, with only the socket replaced. A query the
server would refuse, the fake refuses; a filter the client would encode
wrongly, the fake receives wrongly. Nothing here interprets a filter a second
time, which is how a mock comes to pass tests that production fails::

    with fake(Catalog, seed={'Product': [{'id': 1, 'name': 'axle', ...}]}) as catalog:
        assert Product.objects.filter(name='axle').count() == 1
        assert catalog.calls[-1].path == '/v1/products/'

:class:`MockBackend` predates the contract: it interprets filters itself and
accepts forms the server reads differently. It is what
``RemoteManager.set_backend()`` takes in a test that needs no contract;
``mock_remote_model()``, which wrapped it, was removed before 0.5.0.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import json as _json
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar, cast, overload
from urllib.parse import unquote, urlencode, urlsplit

from .backends.base import BaseBackend
from .exceptions import (
    RemoteAPIError,
    RemoteConnectionError,
    RemoteTimeout,
    UnresolvableHost,
)
from .pipeline import FAKED

if TYPE_CHECKING:
    from .backends.async_http import AsyncHttpBackend
    from .backends.http import HttpBackend
    from .client import ServiceClient
    from .contract import ResourceSpec, ServiceSpec
    from .handler import MemoryStore
    from .serving import Response
    from .typed import TypedClient

    _C = TypeVar('_C', bound=TypedClient)


class MockResponse:
    """Simulates an HTTP response for unit testing."""

    def __init__(self, json_data: Any = None, status_code: int = 200, text: str = '') -> None:
        self._json_data = json_data or {}
        self.status_code = status_code
        self.text = text or str(json_data)

    def json(self) -> Any:
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")


class MockBackend(BaseBackend):
    """
    In-memory backend for unit testing.

    Stores data in a dict keyed by model name. Supports all CRUD operations
    without any network calls.

    Usage:
        backend = MockBackend()
        backend.seed('Product', [
            {'id': 1, 'name': 'Widget', 'price': 9.99},
            {'id': 2, 'name': 'Gadget', 'price': 19.99},
        ])

        # Now queries against Product model will use seeded data
    """

    def __init__(self, **kwargs: Any) -> None:
        # Don't call super().__init__() to avoid config/Django dependencies
        self.timeout = kwargs.get('timeout', 30)
        self.max_retries = kwargs.get('max_retries', 0)
        self._store: dict[str, builtins.list[dict[str, Any]]] = {}
        self._next_id: dict[str, int] = {}
        self._call_log: builtins.list[dict[str, Any]] = []  # Track all calls for assertions

    def seed(self, model_name: str, data: builtins.list[dict[str, Any]]) -> None:
        """Pre-populate the store with test data."""
        self._store[model_name] = deepcopy(data)
        # Set next_id based on max existing id
        max_id = max((item.get('id', 0) for item in data), default=0)
        self._next_id[model_name] = max_id + 1

    def get_call_log(self) -> builtins.list[dict[str, Any]]:
        """Return the list of all operations performed."""
        return self._call_log

    def reset(self) -> None:
        """Clear all stored data and call logs."""
        self._store.clear()
        self._next_id.clear()
        self._call_log.clear()

    def _get_model_name(self, model: Any) -> str:
        """Extract model name safely."""
        if hasattr(model, '__name__'):
            return model.__name__
        return str(model)

    def _get_store(self, model: Any) -> builtins.list[dict[str, Any]]:
        """Get or create store for a model."""
        name = self._get_model_name(model)
        if name not in self._store:
            self._store[name] = []
            self._next_id[name] = 1
        return self._store[name]

    # --- CRUD Operations ---

    def list(self, model: Any, filters: Mapping[str, Any] | None = None,
             limit: int | None = None, offset: int | None = None,
             ordering: Sequence[str] | None = None) -> dict[str, Any]:
        """List resources with filtering, pagination, and ordering."""
        self._call_log.append({
            'operation': 'list',
            'model': self._get_model_name(model),
            'filters': filters,
            'limit': limit,
            'offset': offset,
            'ordering': ordering,
        })

        items = deepcopy(self._get_store(model))

        # Apply filters
        if filters:
            items = self._apply_filters(items, filters)

        # Apply ordering
        if ordering:
            items = self._apply_ordering(items, ordering)

        total_count = len(items)

        # Apply pagination
        if offset:
            items = items[offset:]
        if limit is not None and limit > 0:
            items = items[:limit]

        return {'results': items, 'count': total_count}

    def request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        """Simulates a raw request to a specific URL."""
        self._call_log.append({
            'operation': 'raw_request',
            'method': method,
            'url': url,
            'kwargs': kwargs
        })

        # Simple endpoint matching to return seeded data
        url_clean = url.lower().strip('/')
        for model_name, data in self._store.items():
            m_name = model_name.lower()
            # Match if model name is in URL or vice versa
            if m_name in url_clean or url_clean in m_name or "product" in url_clean and "product" in m_name:
                return {'results': deepcopy(data), 'count': len(data)}

        return {'results': [], 'count': 0}

    def get(self, model: Any, remote_id: Any) -> Any:
        """Retrieve a single resource by ID."""
        self._call_log.append({
            'operation': 'get',
            'model': self._get_model_name(model),
            'remote_id': remote_id,
        })

        store = self._get_store(model)
        for item in store:
            pk_field = getattr(model, 'pk_field', 'id')
            if str(item.get(pk_field)) == str(remote_id) or str(item.get('id')) == str(remote_id):
                return model(**deepcopy(item))

        raise RemoteAPIError(
            message=f"{self._get_model_name(model)} with id {remote_id} not found",
            status_code=404
        )

    def create(self, model: Any, data: Mapping[str, Any]) -> Any:
        """Create a new resource."""
        self._call_log.append({
            'operation': 'create',
            'model': self._get_model_name(model),
            'data': data,
        })

        store = self._get_store(model)
        name = self._get_model_name(model)

        # A backend is handed a dict; the base class promises only a Mapping.
        new_item = cast('dict[str, Any]', deepcopy(data))
        if 'id' not in new_item:
            new_item['id'] = self._next_id[name]
            self._next_id[name] += 1

        store.append(new_item)
        return model(**new_item)

    def update(self, model: Any, remote_id: Any, data: Mapping[str, Any]) -> Any:
        """Full update (PUT)."""
        self._call_log.append({
            'operation': 'update',
            'model': self._get_model_name(model),
            'remote_id': remote_id,
            'data': data,
        })

        store = self._get_store(model)
        for i, item in enumerate(store):
            pk_field = getattr(model, 'pk_field', 'id')
            if str(item.get(pk_field)) == str(remote_id) or str(item.get('id')) == str(remote_id):
                store[i].update(data)
                return model(**deepcopy(store[i]))

        raise RemoteAPIError(
            message=f"{self._get_model_name(model)} with id {remote_id} not found",
            status_code=404
        )

    def patch(self, model: Any, remote_id: Any, data: Mapping[str, Any]) -> Any:
        """Partial update (PATCH)."""
        self._call_log.append({
            'operation': 'patch',
            'model': self._get_model_name(model),
            'remote_id': remote_id,
            'data': data,
        })
        # patch behavior is same as update for the mock
        return self.update(model, remote_id, data)

    def delete(self, model: Any, remote_id: Any, get_instance: bool = False) -> Any:
        """Delete a resource."""
        self._call_log.append({
            'operation': 'delete',
            'model': self._get_model_name(model),
            'remote_id': remote_id,
        })

        store = self._get_store(model)
        for i, item in enumerate(store):
            pk_field = getattr(model, 'pk_field', 'id')
            if str(item.get(pk_field)) == str(remote_id) or str(item.get('id')) == str(remote_id):
                deleted = store.pop(i)
                if get_instance:
                    return model(**deleted)
                return True

        raise RemoteAPIError(
            message=f"{self._get_model_name(model)} with id {remote_id} not found",
            status_code=404
        )

    # --- Internal helpers ---

    def _apply_filters(self, items: builtins.list[dict[str, Any]],
                       filters: Mapping[str, Any]) -> builtins.list[dict[str, Any]]:
        """Apply Django-style filters to a list of dicts."""
        result = items
        for key, value in filters.items():
            # Handle exclude__ prefix
            if key.startswith('exclude__'):
                actual_key = key[len('exclude__'):]
                result = [
                    item for item in result
                    if self._match_filter(item, actual_key, value) is False
                ]
            else:
                result = [
                    item for item in result
                    if self._match_filter(item, key, value)
                ]
        return result

    def _match_filter(self, item: Mapping[str, Any], key: str, value: Any) -> bool:
        """Check if an item matches a single filter."""
        # Handle lookups like field__gt, field__contains, etc.
        parts = key.split('__')
        field_name = parts[0]
        lookup = parts[1] if len(parts) > 1 else 'exact'

        item_value = item.get(field_name)

        if lookup == 'exact':
            return item_value == value
        elif lookup == 'gt':
            return item_value is not None and item_value > value
        elif lookup == 'gte':
            return item_value is not None and item_value >= value
        elif lookup == 'lt':
            return item_value is not None and item_value < value
        elif lookup == 'lte':
            return item_value is not None and item_value <= value
        elif lookup == 'contains':
            return value in str(item_value) if item_value else False
        elif lookup == 'icontains':
            return value.lower() in str(item_value).lower() if item_value else False
        elif lookup == 'in':
            return item_value in value
        elif lookup == 'isnull':
            return (item_value is None) == value
        elif lookup == 'startswith':
            return str(item_value).startswith(value) if item_value else False
        elif lookup == 'endswith':
            return str(item_value).endswith(value) if item_value else False

        # Unknown lookup: default to exact match
        return item_value == value

    def _apply_ordering(self, items: builtins.list[dict[str, Any]],
                        ordering: Sequence[str]) -> builtins.list[dict[str, Any]]:
        """Apply ordering to a list of dicts."""
        for field in reversed(ordering):
            reverse = False
            if field.startswith('-'):
                reverse = True
                field = field[1:]
            items.sort(
                key=lambda x: (x.get(field) is None, x.get(field)),
                reverse=reverse
            )
        return items


# --- THE FAKE A CONTRACT GENERATES --------------------------------------------


@dataclass(frozen=True)
class Call:
    """One request the fake received, as the client put it on the wire."""

    method: str
    path: str
    query: str
    body: object
    headers: dict[str, str] | None = None


class _FakeResponse:
    """The part of a ``requests`` response the backend reads."""

    def __init__(self, response: Response, url: str) -> None:
        self.status_code = response.status
        self.headers = {name.lower(): value for name, value in response.all_headers()}
        self.content = response.body
        self.text = response.body.decode('utf-8')
        self.url = url
        self.is_redirect = False

    def json(self) -> Any:
        return _json.loads(self.text)


class _Fault:
    """One :meth:`Fake.failing` or :meth:`Fake.slow` in force."""

    def __init__(self, on: str | None, times: int | None,
                 failure: int | type[RemoteConnectionError] | None = None,
                 retry_after: int | None = None, work_done: bool = False,
                 seconds: float = 0) -> None:
        self.on = on
        self.left = times
        self.failure = failure
        self.retry_after = retry_after
        self.work_done = work_done
        self.seconds = seconds

    def raised(self) -> Exception:
        """What a real transport raises for a request with no answer."""
        from .pipeline import TransportError, TransportTimeout
        if self.failure is UnresolvableHost:
            return UnresolvableHost('fake() was told this name does not resolve')
        if self.failure is RemoteTimeout:
            return TransportTimeout(TimeoutError('fake() was told to time out'))
        return TransportError(ConnectionError('fake() was told to drop the connection'))

    def response(self) -> Response:
        from .serving import Response
        headers = ([] if self.retry_after is None
                   else [('Retry-After', str(self.retry_after))])
        return Response(cast(int, self.failure),
                        {'detail': 'fake() was told to fail.'}, headers)


class _FakeTransport:
    """Performs each request against the fake's app, in process."""

    def __init__(self, fake: Fake) -> None:
        self.fake = fake
        self.rotation = None

    def send(self, effect: Any) -> _FakeResponse:
        request = self.request(effect)
        slow, fault = self.fake._faults_for(request)
        if slow is not None and self._too_slow(slow, effect):
            # The service got the request and goes on with it: only the
            # caller stopped waiting.
            self.fake.app.handle(request)
            time.sleep(effect.timeout)
            raise self._timeout(slow)
        if slow is not None:
            time.sleep(slow.seconds)
        if fault is not None and not fault.work_done:
            return self._failed(fault, effect)
        response = self.fake.app.handle(request)
        return self._failed(fault, effect) if fault else _FakeResponse(response, effect.url)

    async def asend(self, effect: Any) -> _FakeResponse:
        request = self.request(effect)
        slow, fault = self.fake._faults_for(request)
        if slow is not None and self._too_slow(slow, effect):
            await self._ahandle(request)
            await asyncio.sleep(effect.timeout)
            raise self._timeout(slow)
        if slow is not None:
            await asyncio.sleep(slow.seconds)
        if fault is not None and not fault.work_done:
            return self._failed(fault, effect)
        response = await self._ahandle(request)
        return self._failed(fault, effect) if fault else _FakeResponse(response, effect.url)

    async def _ahandle(self, request: Any) -> Response:
        if not self.fake.app.asynchronous:
            return self.fake.app.handle(request)
        return await self.fake.app.ahandle(request)

    @staticmethod
    def _too_slow(slow: _Fault, effect: Any) -> bool:
        return effect.timeout is not None and slow.seconds >= effect.timeout

    @staticmethod
    def _timeout(slow: _Fault) -> Exception:
        from .pipeline import TransportTimeout
        return TransportTimeout(TimeoutError(f'fake() was told to take {slow.seconds} s'))

    @staticmethod
    def _failed(fault: _Fault, effect: Any) -> _FakeResponse:
        if isinstance(fault.failure, int):
            return _FakeResponse(fault.response(), effect.url)
        raise fault.raised()

    def request(self, effect: Any) -> Any:
        """The request ``effect`` would send, as a door would hand it to the app."""
        from .codec import dumps
        from .serving import Headers, Request
        url = urlsplit(effect.url)
        # The client's base URL can carry any prefix; the binding starts at
        # the version, which is where the fake routes from.
        marker = f'/{self.fake.spec.version}/'
        path = url.path[url.path.index(marker):] if marker in url.path else url.path
        path = unquote(path)        # as every server does before it routes
        params = effect.kwargs.get('params') or {}
        query = urlencode([(k, str(item)) for k, v in params.items()
                           for item in (v if isinstance(v, list) else [v])]) \
            if params else url.query
        body = effect.kwargs.get('json')
        raw = b'' if body is None else dumps(body).encode('utf-8')
        headers = dict(effect.kwargs.get('headers') or {})
        if body is not None:
            headers['Content-Type'] = 'application/json'
        self.fake.calls.append(Call(effect.method, path, query, body, dict(headers)))
        return Request(effect.method, path, query, Headers(headers.items()), raw,
                       scheme=url.scheme or 'http', host=url.netloc or 'fake')

    def close(self) -> None:
        pass


class _ApproveEverything:
    """The fake opens no socket, so there is no destination to validate."""

    def approve(self, url: str) -> builtins.list[str]:
        return ['127.0.0.1']

    def approve_redirect(self, url: str, from_url: str | None = None) -> builtins.list[str]:
        return ['127.0.0.1']

    def validate(self, url: str) -> None:
        return None

    def precheck(self, url: str) -> None:
        return None


def _seed_problems(resource: ResourceSpec, records: Iterable[object]) -> builtins.list[str]:
    """Why each seeded record could not be a stored record of ``resource``.

    A seed is what the store already holds, so nothing fills it in: a field
    with an ``initial`` or a ``default`` is set on a create, not on a seed.
    """
    from .handler import to_wire
    from .wire import value_problem
    problems: builtins.list[str] = []
    for index, record in enumerate(records):
        where = f'{resource.name}[{index}]'
        if not isinstance(record, dict):
            problems.append(f'{where}: not a dict of field -> value')
            continue
        for field in resource.fields:
            if field.name not in record:
                # What a write-only field stores is the app's own business,
                # a password's hash, and a seed may leave it out.
                if not field.nullable and not field.write_only:
                    start = (field.initial if field.has_initial else
                             field.default if field.has_default else None)
                    hint = f' (a create would store {start!r})' if start is not None else ''
                    problems.append(f'{where}: {field.name} missing{hint}')
                continue
            value = record[field.name]
            if value is None:
                if not field.nullable:
                    problems.append(f'{where}: {field.name} is None, and the contract '
                                    f'says it never is')
                continue
            try:
                problem = value_problem(field, to_wire(field, value))
            except (TypeError, ValueError, AttributeError) as error:
                problem = str(error) or type(error).__name__
            if problem:
                problems.append(f'{where}: {field.name}: {problem}')
    return problems


class FakeResource:
    """One resource of a fake: its store, to seed and to inspect."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    def seed(self, records: Iterable[Mapping[str, Any]]) -> None:
        """Add records, as Python values of the contract's types."""
        for record in records:
            self.store.create(dict(record))

    def records(self) -> builtins.list[dict[str, Any]]:
        """Every record the fake holds now."""
        return self.store.records()


_FAKED_LOCK = threading.Lock()


class Fake:
    """A contract served from memory. Use :func:`fake`."""

    def __init__(self, service: type | ServiceSpec,
                 seed: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
                 generate: Mapping[str, Mapping[str, Callable[[], Any]]] | None = None,
                 actions: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
                 hooks: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
                 idempotency: Any = True, caller: str | None = None,
                 scopes: Mapping[str, Mapping[str, Callable[[], Any]]] | None = None) -> None:
        from .contract import ServiceSpec, contract_of
        from .handler import MemoryStore
        from .serving import ContractApp
        spec = (service if isinstance(service, ServiceSpec)
            else cast('ServiceSpec', contract_of(service)))
        self.spec = spec
        self._declaration = None if isinstance(service, ServiceSpec) else service
        self.calls: builtins.list[Call] = []
        seed, generate = seed or {}, generate or {}
        unknown = sorted((set(seed) | set(generate)) - {r.name for r in spec.resources})
        if unknown:
            raise ValueError(f"{', '.join(unknown)}: no resource of {spec.name} "
                             f"{spec.version} has that name")
        problems = [problem for resource in spec.resources
                    for problem in _seed_problems(resource, seed.get(resource.name, ()))]
        if problems:
            # Here, where the seed is written: served, a bad record is a 500
            # on the first read and a line in a log nobody reads in a test.
            raise ValueError('The seed is not what the service would store:\n'
                             + '\n'.join(f'  - {problem}' for problem in problems))
        self._resources: dict[str, FakeResource] = {}
        for resource in spec.resources:
            store = MemoryStore(resource, seed.get(resource.name, ()),
                                generate=generate.get(resource.name))
            self._resources[resource.name] = FakeResource(store)
        #: The identity every request is served as: what ``callers=`` is
        #: checked against, as a door checks what it authenticated. Assign
        #: it, or use :meth:`calling_as`, to test another caller.
        self.caller = caller
        self.app = ContractApp(spec, {name: r.store for name, r in self._resources.items()},
                               authenticate=lambda request: self.caller,
                               actions=actions, hooks=hooks, idempotency=idempotency,
                               # The settings are this service's, and the fake is of
                               # another: failing(429) is how it refuses a caller, and
                               # a test is not a caller to write down.
                               scopes=scopes, limits=False, usage=False)
        self._attached: builtins.list[tuple[Any, Any]] = []
        self._faults: builtins.list[_Fault] = []
        # A client's gather() or its threads can reach one fault at once.
        self._faults_lock = threading.Lock()

    @contextlib.contextmanager
    def calling_as(self, caller: str | None) -> Iterator[Fake]:
        """Serve what runs inside as requests from ``caller`` (``None``: nobody)."""
        before, self.caller = self.caller, caller
        try:
            yield self
        finally:
            self.caller = before

    @contextlib.contextmanager
    def failing(self, failure: int | type[RemoteConnectionError] = 503, *,
                on: str | None = None, times: int | None = None,
                work_done: bool = False,
                retry_after: int | None = None) -> Iterator[Fake]:
        """Fail what is requested inside, as a service that is down fails.

        ``failure`` is the status the service, or the proxy before it, answers
        (429 or a 5xx), or what a request with no answer raises:
        ``RemoteTimeout``, ``RemoteConnectionError`` or ``UnresolvableHost``.
        ``on`` limits it to a resource (``'Stock'``) or to one of its
        operations (``'Stock.reserve'``); ``times``, to the first requests
        that match. With ``work_done=True`` the service does the work first
        and only its answer is lost: the case a retry charges twice.
        """
        if isinstance(failure, int):
            if failure != 429 and not 500 <= failure <= 599:
                raise ValueError(
                    f'failing({failure}): 429 or a 5xx. Any other status is an answer '
                    f'of the contract, and the fake gives it when the request earns '
                    f'it: seed the record, raise the error in actions=, or use '
                    f'calling_as() for a 401 or a 403')
        elif failure not in (RemoteTimeout, RemoteConnectionError, UnresolvableHost):
            raise ValueError(f'failing({getattr(failure, "__name__", failure)}): a status, '
                             f'RemoteTimeout, RemoteConnectionError or UnresolvableHost')
        elif work_done and failure is UnresolvableHost:
            raise ValueError('failing(UnresolvableHost, work_done=True): a request to a '
                             'name that does not resolve is never sent')
        if retry_after is not None and failure not in (429, 503):
            raise ValueError('retry_after= goes with a 429 or a 503')
        with self._in_force(_Fault(on, times, failure, retry_after, work_done)):
            yield self

    @contextlib.contextmanager
    def slow(self, seconds: float, *, on: str | None = None,
             times: int | None = None) -> Iterator[Fake]:
        """Take ``seconds`` to answer what is requested inside.

        They really pass. A client whose timeout or deadline is shorter stops
        waiting when it ends, with a ``RemoteTimeout``, and the service does
        the work all the same.
        """
        with self._in_force(_Fault(on, times, seconds=seconds)):
            yield self

    @contextlib.contextmanager
    def _in_force(self, fault: _Fault) -> Iterator[None]:
        if fault.on is not None:
            known = [name for r in self.spec.resources for name in
                     (r.name, *(f'{r.name}.{o}' for o in r.operations),
                      *(f'{r.name}.{a.name}' for a in r.actions))]
            if fault.on not in known:
                # A misspelt one would fail nothing, and the test would pass.
                raise ValueError(f'on={fault.on!r}: {self.spec.name} has '
                                 f'{", ".join(known)}')
        if fault.left is not None and fault.left < 1:
            raise ValueError(f'times={fault.left}: at least 1')
        self._faults.append(fault)
        try:
            yield
        finally:
            self._faults.remove(fault)

    def _faults_for(self, request: Any) -> tuple[_Fault | None, _Fault | None]:
        """What slows ``request`` and what fails it: of each, the innermost."""
        operation = self.app.operation_of(request.method, request.path) or ''
        slow = failing = None
        with self._faults_lock:
            for fault in reversed(self._faults):
                if fault.left == 0 or fault.on not in (
                        None, operation, operation.partition('.')[0]):
                    continue
                if fault.failure is None and slow is None:
                    slow = fault
                elif fault.failure is not None and failing is None:
                    failing = fault
                else:
                    continue
                if fault.left is not None:
                    fault.left -= 1
        return slow, failing

    def __getattr__(self, name: str) -> FakeResource:
        resources = self.__dict__.get('_resources', {})
        if name in resources:
            return resources[name]
        raise AttributeError(f'{self.spec.name} has no resource {name!r}')

    def backend(self, versioned: bool = True) -> HttpBackend:
        """An ``HttpBackend`` whose requests reach this fake instead of a network.

        ``versioned``: whether the base URL ends in the version, as a
        hand-written ``RemoteModel``'s does (its endpoint is ``products/``).
        The generated client's endpoints carry the version themselves.
        """
        from .backends.http import HttpBackend
        from .resilience import NullCircuitBreaker
        base = f'http://{self.spec.name}.fake'
        backend = HttpBackend(base_url=f'{base}/{self.spec.version}' if versioned else base,
                              auth_method='none', max_retries=0,
                              circuit_breaker=NullCircuitBreaker())
        backend._url_validator = _ApproveEverything()
        # Stand-ins with the transports' send() and close(), not subclasses.
        backend.transport = cast(Any, _FakeTransport(self))
        return backend

    def async_backend(self, versioned: bool = True) -> AsyncHttpBackend:
        """An ``AsyncHttpBackend`` reaching this fake in process. Needs ``[async]``."""
        from .backends.async_http import AsyncHttpBackend
        from .resilience import NullCircuitBreaker
        base = f'http://{self.spec.name}.fake'
        backend = AsyncHttpBackend(base_url=f'{base}/{self.spec.version}' if versioned
                                   else base, auth_method='none', max_retries=0,
                                   circuit_breaker=NullCircuitBreaker())
        backend._url_validator = _ApproveEverything()
        inner = _FakeTransport(self)

        class _InProcess:
            rotation = None

            async def send(self, effect: Any) -> _FakeResponse:
                # An async action or hook is awaited; a fake with none is
                # served as it always was, in this thread.
                return await inner.asend(effect)

            async def aclose(self) -> None:
                pass

        backend.async_transport = cast(Any, _InProcess())
        return backend

    @overload
    def async_client(self, typed: type[_C]) -> _C: ...
    @overload
    def async_client(self, typed: None = None) -> ServiceClient: ...
    def async_client(self, typed: Any = None) -> Any:
        """The generated client over :meth:`async_backend`; see :meth:`client`."""
        return self._client(typed, self.async_backend(versioned=False))

    @overload
    def client(self, typed: type[_C]) -> _C: ...
    @overload
    def client(self, typed: None = None) -> ServiceClient: ...
    def client(self, typed: Any = None) -> Any:
        """The contract's generated client, talking to this fake.

        ``client(CatalogClient)`` gives it the types of the class
        ``remote export --client`` wrote for this contract.
        """
        return self._client(typed, self.backend(versioned=False))

    def _client(self, typed: Any, backend: Any) -> Any:
        from .client import client
        from .contract import contract_of
        if typed is not None and contract_of(typed) != self.spec:
            raise TypeError(f'{typed.__name__} is the client of another contract than '
                            f'{self.spec.name} {self.spec.version}, which this fake serves')
        return client(typed or self._declaration or self.spec, backend=backend)

    def attach(self, *models: Any) -> Fake:
        """Point these models at the fake until :meth:`detach`."""
        backends: dict[bool, HttpBackend] = {}
        for model in models:
            # A model declared with contract= has the version in its endpoint,
            # as the generated client does; one written by hand
            # expects it in the base URL.
            versioned = getattr(model, 'remote_contract', None) is None
            if versioned not in backends:
                backends[versioned] = self.backend(versioned=versioned)
            manager = model.objects
            self._attached.append((manager, manager._backend_override))
            manager.set_backend(backends[versioned])
        return self

    def detach(self) -> None:
        while self._attached:
            manager, previous = self._attached.pop()
            manager.set_backend(previous)

    def __enter__(self) -> Fake:
        self.attach(*_models_of(self.spec.name))
        with _FAKED_LOCK:
            FAKED[self.spec.name] = FAKED.get(self.spec.name, 0) + 1
        return self

    def __exit__(self, *exc: object) -> None:
        with _FAKED_LOCK:
            FAKED[self.spec.name] -= 1
            if not FAKED[self.spec.name]:
                del FAKED[self.spec.name]
        self.detach()


def _models_of(service_name: str) -> builtins.list[Any]:
    """The models of ``service_name``: every framework-free RemoteModel declared
    with ``contract=`` for it, and, when Django is loaded, the Django
    RemoteModels declaring ``remote_service = service_name``."""
    import sys

    from .remote_model import declared_models
    models = declared_models(service_name)
    apps = sys.modules.get('django.apps')
    if apps is None or not apps.apps.ready:
        return models
    # Every registered model, not get_models(): a RemoteModel's app need not
    # be in INSTALLED_APPS, since it has no table.
    return models + [model for app_models in apps.apps.all_models.values()
                     for model in app_models.values()
                     if getattr(model, 'remote_service', None) == service_name]


def fake(service: type | ServiceSpec,
         seed: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
         generate: Mapping[str, Mapping[str, Callable[[], Any]]] | None = None,
         actions: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
         hooks: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
         idempotency: Any = True, caller: str | None = None,
         scopes: Mapping[str, Mapping[str, Callable[[], Any]]] | None = None) -> Fake:
    """A fake of ``service``: its contract, served from memory, in process.

    Used as a context manager, it attaches to every ``RemoteModel`` of the
    service: those declared with ``contract=`` one of its resources, and the
    Django ones declaring ``remote_service`` equal to its name.
    :meth:`Fake.attach` points any other model at it. A client of the service that
    was not given the fake raises :class:`~remote_framework.exceptions.RealServiceCalled`
    while it is open, instead of calling the address in the settings. ``seed`` maps a resource name to its records;
    ``generate`` maps a resource name to ``{field: callable}`` for read-only
    fields the server fills in (a creation date). ``actions`` maps a resource
    name to ``{action: implementation}``, as a server takes them. Repeats of
    an ``Idempotency-Key`` write are answered once, as a server answers them.
    ``caller`` is who every request comes from, for a contract that names its
    ``callers=``: a resource restricted to ``['shop']`` answers 401 to a fake
    with no caller and 403 to ``caller='otro'``, as the real service would.
    ``scopes`` are the service's own (:mod:`remote_framework.scopes`): call
    under ``request_context(user_id=...)`` to be one user or another.
    """
    return Fake(service, seed=seed, generate=generate, actions=actions, hooks=hooks,
                idempotency=idempotency, caller=caller, scopes=scopes)

