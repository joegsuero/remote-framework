"""Write a contract's typed client: what ``remote export --client`` does.

The module it writes declares, for type checkers and editors, what the generated
client answers at run time: each resource's operations with the fields they
take, each action with its parameters, each filter the contract allows and what
every one of them gives back. Nothing in it is new behaviour, and at run time it
is one small class.

Types are what the client really takes and gives, not a copy of the annotations:
an enumeration comes back as its values, so it is a ``Literal`` of them, and a
``Decimal`` may be written as an ``int`` too, since the wire form is the same.
"""

from __future__ import annotations

import datetime
import decimal
import inspect
import itertools
import typing
import uuid
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, Any

from .contract import (
    FieldSpec,
    ServiceSpec,
    _is_message_class,
    _resolve,
    contract_of,
    message_class,
)
from .exceptions import ConfigurationError
from .openapi import filter_parameters
from .related import references

if TYPE_CHECKING:
    from .contract import ActionSpec, MessageSpec, ResourceSpec

_SCALARS: dict[type, str] = {
    bool: 'bool', int: 'int', float: 'float', str: 'str',
    decimal.Decimal: 'Decimal', datetime.date: 'datetime.date',
    datetime.datetime: 'datetime.datetime', uuid.UUID: 'uuid.UUID',
}
_MODULES = {decimal.Decimal: 'from decimal import Decimal', datetime.date: 'import datetime',
            datetime.datetime: 'import datetime', uuid.UUID: 'import uuid'}

_KEY = 'idempotency_key: str | None = ...'
#: The condition of an update.
_UNCHANGED = 'if_unchanged: Mapping[str, object] | None = ...'


def client_name(service: ServiceSpec) -> str:
    """The name of the class: ``order_items`` is ``OrderItemsClient``."""
    return ''.join(part[:1].upper() + part[1:] for part in service.name.split('_')) + 'Client'


def to_client(service: type, target: str | None = None) -> str:
    """The source of the module with ``service``'s typed client.

    The same text, to the byte, for the same contract, so it is committed and
    checked. ``target`` is what the command was given, for its first line.
    """
    spec: Any = contract_of(service)
    if not isinstance(spec, ServiceSpec):
        raise TypeError(f'{service!r} is a resource; the client is of the @service class')
    return _Writer(service, spec, target or f'{service.__module__}:{service.__qualname__}'
                   ).module()


class _Writer:
    def __init__(self, service: type, spec: ServiceSpec, target: str) -> None:
        self.service, self.spec, self.target = service, spec, target
        #: Import lines the types need, and declared names by module.
        self.modules: set[str] = set()
        self.names: dict[str, set[str]] = {}
        self.typing: set[str] = set()
        self.abc: set[str] = set()
        self.bases = {'TypedResource'}
        self.root = self._import(service)

    def module(self) -> str:
        bodies = [self._resource(resource) for resource in self.spec.resources]
        name = client_name(self.spec)
        declared = {self.service.__module__: {self.root}}
        checked = {module: names - declared.get(module, set())
                   for module, names in self.names.items()}
        lines = [
            f'# Written by `remote export --client {self.target}`. Do not edit it: export it '
            f'again.',
            # A record narrows its declaration on purpose: an enumeration is its
            # values, and an action called on it takes the key by name.
            '# mypy: disable-error-code="assignment, override"',
            '# ruff: noqa',
            '# pyright: reportIncompatibleMethodOverride=false, '
            'reportIncompatibleVariableOverride=false',
            f'"""The typed client of {self.spec.name} {self.spec.version}: '
            f'``client({name})``."""',
            '',
            'from __future__ import annotations',
            '',
            *sorted(self.modules - {_MODULES[decimal.Decimal]},),
            *(['from collections.abc import ' + ', '.join(sorted(self.abc))] if self.abc else []),
            *([_MODULES[decimal.Decimal]] if _MODULES[decimal.Decimal] in self.modules else []),
            'from typing import ' + ', '.join(['TYPE_CHECKING', *sorted(self.typing)]),
            '',
            'from remote_framework.typed import TypedClient',
            f'from {self.service.__module__} import {self.root}',
            '',
            'if TYPE_CHECKING:',
            *(['    from typing_extensions import Self', ''] if 'Query' in self.bases else []),
            '    from remote_framework.typed import '
            + ', '.join(sorted(self.bases)),
            *(f'    from {module} import {", ".join(sorted(names))}'
              for module, names in sorted(checked.items()) if names),
            '',
        ]
        for body in bodies:
            lines += body
        lines += [
            '',
            f'class {name}(TypedClient, service={self._path(self.service)}):',
            f'    """The client of {self.spec.name} {self.spec.version}, with its types."""',
            '',
            '    if TYPE_CHECKING:',
            *(f'        {resource.name}: {resource.name}Resource'
              for resource in self.spec.resources),
        ]
        return '\n'.join(lines) + '\n'

    # --- names --------------------------------------------------------------

    def _import(self, declared: type) -> str:
        """Import what ``declared`` is reached from; the name to import."""
        if '<locals>' in declared.__qualname__:
            raise ConfigurationError(
                f'{declared.__qualname__} is declared inside a function, so no module can '
                f'import it. Move it to the top level of a module to write its typed client')
        root = declared.__qualname__.split('.', 1)[0]
        self.names.setdefault(declared.__module__, set()).add(root)
        return root

    def _path(self, declared: type) -> str:
        self._import(declared)
        return declared.__qualname__

    # --- types --------------------------------------------------------------

    def _message(self, message: MessageSpec, annotation: Any) -> str:
        """The class of a message: the one the declaration names, which two equal
        messages of two modules make different from the first one declared."""
        declared = _message_in(annotation, message) or message_class(message)
        if declared is None:     # pragma: no cover - a declaration always has its class
            raise ConfigurationError(f'{message.name} has no class to import')
        return self._path(declared)

    def _item(self, field: FieldSpec, annotation: Any, written: bool) -> str:
        if field.message is not None:
            return self._message(field.message, annotation)
        if field.choices:
            self.typing.add('Literal')
            return f'Literal[{", ".join(map(repr, field.choices))}]'
        if field.type in _MODULES:
            self.modules.add(_MODULES[field.type])
        name = _SCALARS[field.type]
        return f'{name} | int' if written and field.type is decimal.Decimal else name

    def _type(self, field: FieldSpec, annotation: Any, written: bool) -> str:
        """A field's type: as an answer gives it, or as a call takes it (``written``)."""
        text = self._item(field, annotation, written)
        if field.many:
            text = self._sequence(text) if written else f'list[{text}]'
        return f'{text} | None' if field.nullable else text

    def _sequence(self, item: str) -> str:
        if item == 'str':
            # A lone text is a Sequence[str] of its letters, and never meant.
            return 'list[str] | tuple[str, ...]'
        self.abc.add('Sequence')
        return f'Sequence[{item}]'

    def _parameters(self, fields: Iterable[FieldSpec], annotations: dict[str, Any],
                    optional: bool = False) -> list[str]:
        """Keyword parameters, one per field: with a default where it may be left out."""
        return [f'{field.name}: {self._type(field, annotations.get(field.name), True)}'
                + ('' if field.required and not optional else ' = ...') for field in fields]

    # --- a resource ----------------------------------------------------------

    def _resource(self, resource: ResourceSpec) -> list[str]:
        declaration = getattr(self.service, resource.name)
        annotations = _annotations(declaration)
        return [*self._record(resource, declaration, annotations),
                *(self._query(resource) if 'list' in resource.operations else []),
                *self._client(resource, annotations)]

    def _record(self, resource: ResourceSpec, declaration: type,
                annotations: dict[str, Any]) -> list[str]:
        from .remote_model import _name_problems
        name = f'{resource.name}Record'
        bases = [self._path(declaration)]
        body: list[str] = []
        for field in resource.fields:
            # Where what comes back is not what the annotation says.
            if field.write_only:
                body.append(f'{field.name}: None')
            elif field.choices and typing.get_origin(annotations.get(field.name)) \
                    is not typing.Literal:
                body.append(f'{field.name}: {self._type(field, None, False)}')
        # A name of the contract that is also one of the model's leaves the
        # client's records plain, with no save() and no actions.
        if not _name_problems(resource):
            base = 'DeletableRecord' if 'delete' in resource.operations else 'Record'
            self.bases.add(base)
            bases.append(base)
            body += [f'@property\ndef pk(self) -> {self._type(resource.pk, None, False)}: ...']
            for act in resource.actions:
                if not act.on_collection:
                    body += self._action(resource, declaration, act, on_record=True)
        return _class(name, bases, f'A record of {resource.name}.', body)

    def _query(self, resource: ResourceSpec) -> list[str]:
        self.bases.add('Query')
        name = f'{resource.name}Query'
        record = f'{resource.name}Record'
        included = [self._filter(parameter, field, lookup)
                    for parameter, (field, lookup, negated) in filter_parameters(resource).items()
                    if not negated]
        key = [f'pk: {self._type(resource.pk, None, True)} = ...',
               *([] if any(f.startswith(f'{resource.pk.name}:') for f in included) else
                 [f'{resource.pk.name}: {self._type(resource.pk, None, True)} = ...'])] \
            if 'get' in resource.operations else []
        body = [_def('filter', ['self'], included, 'Self'),
                _def('exclude', ['self'], included, 'Self'),
                _def('get', ['self'], [*key, *included], record),
                _def('aget', ['self'], included, record, awaited=True)]
        orderable = [field.name for field in resource.fields if field.orderable]
        if orderable:
            self.typing.add('Literal')
            names = ', '.join(repr(sign + field) for field in orderable for sign in ('', '-'))
            body.append(_def('order_by', ['self', f'*fields: Literal[{names}]'], [], 'Self'))
        if any(field.searchable for field in resource.fields):
            body.append(_def('search', ['self', '*terms: str'], [], 'Self'))
        refer = list(references(resource.fields))
        if refer:
            self.bases.add('RelatedSource')
            body.append(_def('with_related', ['self'], [
                f'{path}: RelatedSource = ...' for path in refer], 'Self'))
        if 'create' in resource.operations:
            self.abc |= {'Iterable', 'Mapping'}
            self.typing.add('Any')
            objs = f'objs: Iterable[{self._path(getattr(self.service, resource.name))} | ' \
                   f'Mapping[str, Any]]'
            body += [_def(name_, ['self', objs, 'batch_size: int | None = ...'], [_KEY],
                          f'list[{record}]', awaited=name_.startswith('a'))
                     for name_ in ('bulk_create', 'abulk_create')]
        writable = [field for field in resource.fields if not field.read_only and not field.pk]
        if 'update' in resource.operations and writable:
            self.abc |= {'Iterable', 'Mapping'}
            self.typing |= {'Any', 'Literal'}
            objs = f'objs: Iterable[{self._path(getattr(self.service, resource.name))} | ' \
                   f'Mapping[str, Any]]'
            names = ', '.join(repr(field.name) for field in writable)
            values = self._parameters(writable, _annotations(getattr(
                self.service, resource.name)), optional=True)
            body += [_def(name_, ['self'], values, 'int', awaited=name_.startswith('a'))
                     for name_ in ('update', 'aupdate')]
            body += [_def(name_, ['self', objs, f'fields: Iterable[Literal[{names}]]',
                                  'batch_size: int | None = ...'], [], 'int',
                          awaited=name_.startswith('a'))
                     for name_ in ('bulk_update', 'abulk_update')]
        if 'delete' in resource.operations:
            body += [_def(name_, ['self'], [], 'int', awaited=name_.startswith('a'))
                     for name_ in ('delete', 'adelete')]
        if 'in' in resource.pk.lookups:
            self.abc.add('Iterable')
            pk = self._type(resource.pk, None, True)
            body += [_def(name_, ['self', f'id_list: Iterable[{pk}] | None = ...'], [],
                          f'dict[{pk}, {record}]', awaited=name_.startswith('a'))
                     for name_ in ('in_bulk', 'ain_bulk')]
        return _class(name, [f'Query[{record}]'], f'A query over {resource.name}.', body)

    def _filter(self, parameter: str, field: FieldSpec, lookup: str) -> str:
        if lookup == 'isnull':
            return f'{parameter}: bool = ...'
        text = self._item(field, None, True)
        if lookup == 'in':
            self.abc.add('Collection')
            text = ('list[str] | tuple[str, ...] | set[str]' if text == 'str'
                    else f'Collection[{text}]')
        elif lookup == 'exact' and 'isnull' in field.lookups:
            text += ' | None'       # stock=None is stock__isnull=True
        return f'{parameter}: {text} = ...'

    def _client(self, resource: ResourceSpec, annotations: dict[str, Any]) -> list[str]:
        record, operations = f'{resource.name}Record', resource.operations
        key = f'pk: {self._type(resource.pk, None, True)}'
        writable = [field for field in resource.fields if not field.read_only]
        body: list[str] = []
        if 'list' in operations:
            body.append(f'@property\ndef objects(self) -> {resource.name}Query: ...')
        both: list[tuple[str, list[str], list[str], str]] = []
        if 'get' in operations:
            both.append(('get', ['self', key], [], record))
        if 'create' in operations:
            both.append(('create', ['self'], [
                *self._parameters(writable, annotations), _KEY], record))
        if 'update' in operations:
            self.abc.add('Mapping')
            both.append(('update', ['self', key], [*self._parameters(
                [field for field in writable if not field.pk], annotations, optional=True),
                _UNCHANGED], record))
        if 'delete' in operations:
            both.append(('delete', ['self', key], [], 'None'))
        for name, first, named, answer in both:
            body += [_def(name, first, named, answer),
                     _def(f'a{name}', first, named, answer, awaited=True)]
        declaration = getattr(self.service, resource.name)
        for act in resource.actions:
            body += self._action(resource, declaration, act, on_record=False)
            if act.batch is not None:
                body += self._batched_action(resource, declaration, act)
        return _class(f'{resource.name}Resource', ['TypedResource'],
                      f'The operations of {resource.name}.', body)

    def _batched_action(self, resource: ResourceSpec, declaration: type,
                        act: ActionSpec) -> list[str]:
        self.abc |= {'Iterable', 'Mapping'}
        self.typing.add('Any')
        answer = self._answered(resource, declaration, act)
        return [_def(name, ['self', 'items: Iterable[Mapping[str, Any]]',
                            'batch_size: int | None = ...'], [_KEY],
                     answer if answer == 'None' else f'list[{answer}]',
                     awaited=name.startswith('a'))
                for name in (f'bulk_{act.name}', f'abulk_{act.name}')]

    def _answered(self, resource: ResourceSpec, declaration: type, act: ActionSpec) -> str:
        if act.message is None:
            return f'{resource.name}Record' if act.returns == 'record' else 'None'
        annotation = inspect.signature(getattr(declaration, act.name)).return_annotation
        return self._message(act.message, _resolved(declaration, 'return', annotation))

    def _action(self, resource: ResourceSpec, declaration: type, act: ActionSpec,
                on_record: bool) -> list[str]:
        signature = inspect.signature(getattr(declaration, act.name))
        annotations = {name: _resolved(declaration, name, parameter.annotation)
                       for name, parameter in signature.parameters.items()
                       if parameter.annotation is not parameter.empty}
        first = ['self']
        if not on_record and not act.on_collection:
            first.append(f'pk: {self._type(resource.pk, None, True)}')
        answer = self._answered(resource, declaration, act)
        named = [*self._parameters(act.params, annotations), _KEY]
        return [_def(act.name, first, named, answer),
                _def(f'a{act.name}', first, named, answer, awaited=True)]


def _annotations(declaration: type) -> dict[str, Any]:
    return {name: _resolved(declaration, name, annotation)
            for name, annotation in inspect.get_annotations(declaration).items()}


def _resolved(declaration: type, name: str, annotation: Any) -> Any:
    try:
        return _resolve(declaration, name, annotation)
    except Exception:       # 'Catalog.Product', which only the finished module has
        return None


def _message_in(annotation: Any, message: MessageSpec) -> type | None:
    """The message class an annotation holds, however deep: ``Optional[list[Line]]``."""
    if _is_message_class(annotation):
        return annotation if contract_of(annotation) == message else None
    return next((found for part in typing.get_args(annotation)
                 for found in [_message_in(part, message)] if found is not None), None)


# --- the text --------------------------------------------------------------------


def _def(name: str, first: Sequence[str], named: Sequence[str], answer: str,
         awaited: bool = False) -> str:
    """One method, on a line when it fits and a parameter a line when it does not."""
    head = f'{"async " if awaited else ""}def {name}('
    parameters = [*first, *(['*', *named] if named else [])]
    line = f'{head}{", ".join(parameters)}) -> {answer}: ...'
    if len(line) <= 88:
        return line
    return '\n'.join([head, *(f'    {parameter},' for parameter in parameters),
                      f') -> {answer}: ...'])


def _class(name: str, bases: Sequence[str], doc: str, body: Sequence[str]) -> list[str]:
    lines = [f'    class {name}({", ".join(bases)}):', f'        """{doc}"""', '']
    for member, following in itertools.zip_longest(body, body[1:]):
        lines += [f'        {line}' for line in member.split('\n')]
        # Attributes together, a blank line around every method.
        if following is not None and ('def ' in member or 'def ' in following):
            lines.append('')
    return [*lines, ''] if lines[-1] else lines


__all__ = ['client_name', 'to_client']
