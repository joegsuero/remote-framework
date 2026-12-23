"""Whose records a request may see: ``scopes=``, next to ``hooks=`` in every door.

``callers=`` in the contract says which *services* may call an operation. Which
*user* a record belongs to is not something a contract can say, so each service
that called this one compared the owner by hand, after reading the record, and
the one that forgot showed anybody's order to anybody::

    asgi_app(Orders, stores, authenticate=signed(),
             scopes={'Order': {'customer': lambda: current_context().user_id}})

A record outside the scope does not exist for the request: a list leaves it
out, and a get, an update, a delete or an action on it is the 404 of a key
that no record has. A create is stored as the request's own.

It fails closed. A rule that answers ``None`` -- a request that carries no
user -- is a 403, and not every record.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from .binding.rest import Condition, parse_value
from .effects import Call, is_async
from .exceptions import ConfigurationError
from .querystring import plain
from .wire import value_problem

if TYPE_CHECKING:
    from .contract import FieldSpec, ResourceSpec
    from .effects import Operation

logger = logging.getLogger('remote_framework.server')


class _Any:
    def __repr__(self) -> str:
        return 'ANY_VALUE'


#: What a rule answers to put no limit on its field: an administrator, a
#: service that works for everybody. Said in so many words, so that a rule that
#: forgot to answer never means it.
ANY_VALUE = _Any()


class Limits:
    """What one request may see: field -> the values its records can have there."""

    def __init__(self, resource: ResourceSpec, allowed: Mapping[str, tuple[Any, ...]]) -> None:
        self.resource = resource
        self.allowed = allowed

    def conditions(self) -> tuple[Condition, ...]:
        return tuple(Condition(name, 'exact', False, values[0]) if len(values) == 1
                     else Condition(name, 'in', False, values)
                     for name, values in self.allowed.items())

    def shows(self, record: Mapping[str, Any]) -> bool:
        return all(record.get(name) in values for name, values in self.allowed.items())

    def own(self, body: Any) -> Any:
        """``body`` of a create, with what the scope alone already decides."""
        from .handler import to_wire
        if not isinstance(body, dict):
            return body
        return {**{name: to_wire(self.resource.field(name), values[0])
                   for name, values in self.allowed.items()
                   if len(values) == 1 and not self.resource.field(name).read_only}, **body}

    def refused(self, values: Mapping[str, Any]) -> dict[str, list[str]]:
        """The fields a write would set to somebody else's value."""
        return {name: ['not a value this request may write'] for name, allowed
                in self.allowed.items() if name in values and values[name] not in allowed}


class Scope:
    """The rules of one resource: field -> a function that answers its value."""

    def __init__(self, resource: ResourceSpec,
                 rules: Mapping[str, Callable[[], Any]]) -> None:
        self.resource = resource
        self.rules = dict(rules)
        fields = {spec.name: spec for spec in resource.fields}
        problems = []
        for name, rule in self.rules.items():
            what = f'the scope of {resource.name} by {name!r}'
            if name not in fields:
                problems.append(f'{what}: not a field of the resource, which has '
                                f'{", ".join(fields)}')
            elif fields[name].stored_as_json:
                problems.append(f'{what}: a list or a message, which no store compares')
            elif fields[name].pk and fields[name].read_only and 'create' in resource.operations:
                problems.append(f'{what}: the server assigns that key, so whose a new record '
                                f'is could not be told. Take create out of operations=, or '
                                f'scope by another field')
            if not callable(rule):
                # A value would be the one of the day the service started.
                problems.append(f'{what}: a function with no arguments, called on every '
                                f'request, not {type(rule).__name__}')
        if problems:
            raise ConfigurationError('; '.join(problems))

    @property
    def asynchronous(self) -> list[str]:
        return [f'the scope of {self.resource.name} by {name}'
                for name, rule in self.rules.items() if is_async(rule)]

    def limits(self) -> Operation[Limits]:
        """What this request may see. A 403 when a rule cannot say."""
        from .handler import NotAllowed
        allowed = {}
        for name, rule in self.rules.items():
            answer = yield Call(rule)
            if answer is ANY_VALUE:
                continue
            several = isinstance(answer, (list, tuple, set, frozenset))
            try:
                allowed[name] = tuple(self._value(self.resource.field(name), value)
                                      for value in (answer if several else (answer,)))
            except ValueError as error:
                # Often a user id this service was never told to believe: the
                # log says so, and the caller learns nothing about the rule.
                logger.warning('%s: refused, because its scope by %s did not give a '
                               'value of the field: %s',
                               self.resource.name, name, error)
                raise NotAllowed(f'This request does not say whose {self.resource.name} '
                                 f'it is for.') from error
        return Limits(self.resource, allowed)

    @staticmethod
    def _value(field: FieldSpec, value: Any) -> Any:
        """``value`` as the store keeps it: an identity is text, a key often is not."""
        from .handler import to_wire
        value = plain(value)
        if value is None:
            raise ValueError('None')
        if isinstance(value, str) and field.type is not str:
            return parse_value(field, value)
        try:
            problem = value_problem(field, to_wire(field, value))
        except (TypeError, AttributeError) as error:
            problem = str(error)
        if problem:
            raise ValueError(f'a {type(value).__name__}: {problem}')
        return value
