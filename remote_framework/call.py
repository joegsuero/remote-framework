"""``remote call``: one call to a service, from a terminal.

A service that checks signatures answers 401 to ``curl``, so looking at one
record of a running service took a script. This is that script: the client of
the contract, with the configuration a process of yours would call it with, and
the values read from text by the types the contract gives them.

It prints the answer as JSON on standard output and nothing else there, so it
can be piped; what it says for a person goes to standard error.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from .binding.rest import parse_value
from .client import backend_for, client
from .codec import dumps
from .config import ServiceSettings, service_settings
from .context import request_context
from .exceptions import (
    BackendError,
    ConfigurationError,
    InvalidFilter,
    RemoteAPIError,
    RemoteModelException,
    RemoteValidationError,
    SecurityError,
)
from .handler import from_json
from .openapi import filter_parameters
from .pipeline import REMOTE_EXCEPTIONS

if TYPE_CHECKING:
    from .client import ResourceClient
    from .contract import ActionSpec, FieldSpec, ResourceSpec, ServiceSpec

#: What a list takes besides its filters. Reserved names, so no field has them.
_LIST_WORDS = ('limit', 'offset', 'ordering', 'search')


class Mistyped(ValueError):
    """What was typed cannot be a call; nothing was sent."""


def run(service: type | ServiceSpec, spec: ServiceSpec, words: Sequence[str], *,
        url: str | None = None, user: str | None = None, tenant: str | None = None,
        idempotency_key: str | None = None) -> int:
    """The exit code of one call: 0 answered, 1 the service refused or was not
    reached, 2 nothing was sent."""
    try:
        with request_context(user_id=user, tenant=tenant):
            answer = _call(service, spec, words, url, idempotency_key)
    except RemoteValidationError as error:
        # With no status it is the client that refused it, before the request.
        return _failed(error, 2 if error.status_code is None else 1)
    except (Mistyped, InvalidFilter, ConfigurationError, BackendError,
            SecurityError) as error:
        return _failed(error, 2)
    except (RemoteModelException, *REMOTE_EXCEPTIONS) as error:
        return _failed(error, 1)
    if answer is not None:
        _print(dumps(_plain(answer), indent=2, ensure_ascii=False))
    return 0


def _call(service: type | ServiceSpec, spec: ServiceSpec, words: Sequence[str],
          url: str | None, key: str | None) -> Any:
    if words:
        resource = _resource(spec, words[0])
        if len(words) == 1:
            raise Mistyped(f'{resource.name} has {_offered(resource)}. Name one after it')
    remote = client(service, backend=backend_for(service, config=_settings(spec, url)))
    if not words:
        return remote.ping()
    return _operate(getattr(remote, resource.name), resource, words[1], words[2:], key)


def _settings(spec: ServiceSpec, url: str | None) -> ServiceSettings | None:
    if url is None:
        return None
    try:
        known = service_settings(spec.name)
    except ConfigurationError:
        return ServiceSettings(spec.name, {'url': url})
    # Its keys, its profile and its timeouts, at another address.
    return ServiceSettings(spec.name, {**known.section, 'url': url})


def _resource(spec: ServiceSpec, name: str) -> ResourceSpec:
    for resource in spec.resources:
        if resource.name.lower() == name.lower():
            return resource
    raise Mistyped(f"{spec.name} {spec.version} has no resource {name!r}. It has "
                   f"{', '.join(r.name for r in spec.resources)}")


def _offered(resource: ResourceSpec) -> str:
    return ', '.join([*resource.operations, *(['count'] if 'list' in resource.operations else []),
                      *(action.name for action in resource.actions)])


def _operate(remote: ResourceClient, resource: ResourceSpec, operation: str,
             words: Sequence[str], key: str | None) -> Any:
    actions = {action.name: action for action in resource.actions}
    if operation in actions:
        return _act(remote, actions[operation], words, key)
    if operation not in ('list', 'count', 'get', 'create', 'update', 'delete'):
        raise Mistyped(f'{resource.name} has no {operation!r}. It has {_offered(resource)}')
    if key is not None and operation != 'create':
        raise Mistyped(f'--idempotency-key is for a create or an action; {operation} '
                       f'can be repeated as it is')
    fields = {spec.name: spec for spec in resource.fields}
    if operation in ('list', 'count'):
        return _list(remote, resource, operation, words)
    if operation == 'create':
        return remote.create(idempotency_key=key, **_values(words, fields))
    pk, words = _key(resource, operation, words)
    if operation == 'update':
        return remote.update(pk, **_values(words, fields))
    if words:
        raise Mistyped(f'{operation} takes the key and nothing else, not {words[0]!r}')
    return remote.get(pk) if operation == 'get' else remote.delete(pk)


def _act(remote: ResourceClient, action: ActionSpec, words: Sequence[str],
         key: str | None) -> Any:
    pk = None
    if not action.on_collection:
        pk, words = _key(remote.resource, action.name, words)
    return remote.act(action.name, pk, idempotency_key=key,
                      **_values(words, {param.name: param for param in action.params}))


def _list(remote: ResourceClient, resource: ResourceSpec, operation: str,
          words: Sequence[str]) -> Any:
    declared = filter_parameters(resource)
    found = remote.objects
    limit = resource.page_size
    for name, text, as_json in map(_pair, words):
        if name in _LIST_WORDS and operation == 'count' and name != 'search':
            raise Mistyped(f'{name}= is for a list; count takes filters and search=')
        if name in ('limit', 'offset'):
            if not text.isdigit():
                raise Mistyped(f'{name}={text}: a whole number')
            if name == 'limit':
                limit = int(text)
            else:
                found = found.offset(int(text))
        elif name == 'ordering':
            found = found.order_by(*text.split(','))
        elif name == 'search':
            found = found.search(text)
        else:
            field, lookup, _ = declared.get(name, (None, 'exact', False))
            value: Any = text
            if as_json:
                value = _json(name, text)
            elif lookup == 'isnull':
                if text not in ('true', 'false'):
                    raise Mistyped(f'{name}={text}: true or false')
                value = text == 'true'
            elif field is not None:
                value = ([_text(name, field, part) for part in text.split(',')]
                         if lookup == 'in' else _text(name, field, text))
            excluded = name.startswith('exclude__')
            found = (found.exclude(**{name[len('exclude__'):]: value}) if excluded
                     else found.filter(**{name: value}))
    if operation == 'count':
        return found.count()
    found = found.limit(limit)
    records = list(found)
    # Never a table on a terminal because nobody said how much of it.
    if len(records) == limit and found.count() > limit:
        print(f'{limit} of {found.count()}. For others: limit=, offset=', file=sys.stderr)
    return records


# --- from text to values ------------------------------------------------------------


def _pair(word: str) -> tuple[str, str, bool]:
    """``(name, text, whether it is JSON)`` of ``name=text`` or ``name:=json``."""
    name, equals, text = word.partition('=')
    if not equals or name in ('', ':'):
        raise Mistyped(f'{word!r}: a value goes as name=value, or name:=JSON')
    return (name[:-1], text, True) if name.endswith(':') else (name, text, False)


def _values(words: Sequence[str], specs: Mapping[str, FieldSpec]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for name, text, as_json in map(_pair, words):
        spec = specs.get(name)
        if name in values:
            raise Mistyped(f'{name} is given twice')
        if spec is not None and spec.read_only:
            # The service would ignore it, and the answer look like a yes.
            raise Mistyped(f'{name} is set by the service, and a write cannot change it')
        if as_json:
            value = _json(name, text)
            try:
                values[name] = value if spec is None else from_json(spec, value)
            except ValueError as error:
                raise Mistyped(f'{name}: {error}') from None
        elif spec is None:
            values[name] = text      # the client says there is no such name
        elif spec.message is not None:
            raise Mistyped(f"{name} is {'a list of ' if spec.many else 'a '}"
                           f"{spec.message.name}: give it as JSON, {name}:='...'")
        elif spec.many:
            values[name] = [_text(name, spec, part) for part in text.split(',')] if text else []
        else:
            values[name] = _text(name, spec, text)
    return values


def _json(name: str, text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as error:
        raise Mistyped(f'{name}:={text}: not JSON, {error}') from None


def _text(name: str, spec: FieldSpec, text: str) -> Any:
    try:
        return parse_value(spec, text)
    except ValueError as error:
        raise Mistyped(f'{name}={text}: {error}') from None


def _key(resource: ResourceSpec, operation: str,
         words: Sequence[str]) -> tuple[Any, Sequence[str]]:
    if not words:
        raise Mistyped(f'{operation} is on one {resource.name}: give its {resource.pk.name}')
    return _text(resource.pk.name, resource.pk, words[0]), words[1:]


# --- what it says -----------------------------------------------------------------


def _plain(answer: Any) -> Any:
    if isinstance(answer, list):
        return [_plain(each) for each in answer]
    return answer.as_dict() if hasattr(answer, 'as_dict') else answer


def _print(text: str) -> None:
    from .cli import _write
    _write(text)


def _failed(error: Exception, code: int) -> int:
    status = error.status_code if isinstance(error, RemoteAPIError) else None
    body = error.response_data if isinstance(error, RemoteAPIError) else None
    if status is not None and isinstance(body, (dict, list)):
        # The body whole and readable, instead of inside a sentence.
        print(f'{status} {type(error).__name__}', file=sys.stderr)
        print(dumps(body, indent=2, ensure_ascii=False), file=sys.stderr)
    else:
        print(error if code == 2 else f'{type(error).__name__}: {error}', file=sys.stderr)
    return code


__all__ = ['Mistyped', 'run']
