"""The protobuf binding: a contract as gRPC messages and methods, built in memory.

No ``protoc``, no generated code on the user's side: a ``FileDescriptorProto`` is built from the ``ServiceSpec``,
loaded into a pool of its own, and ``message_factory`` gives the classes.
:func:`to_proto` writes the same schema as a ``.proto`` file, byte for byte
stable, for consumers in other languages.

What each resource becomes::

    message Product { ... }                   the record
    message ProductInput { ... }              what a write may carry, all present-able
    message ListProductoRequest { <one field per declared filter>, limit, offset,
                                  ordering, cursor, search }
    message ProductoPage { optional int64 count; repeated Product results;
                           optional string next_cursor; }
    message GetProductoRequest { pk }          and Delete-
    message CreateProductoRequest { ProductInput values; repeated string fields; }
    message UpdateProductoRequest { pk; ProductInput values; repeated string fields;
                                    bool partial; }
    message <Action>ProductoRequest { pk; <its parameters> }   (no pk on the collection)

and each Message the service uses becomes a ``message`` of its own name, which
the fields, parameters and answers that hold it refer to. One ``rpc``
per operation and action, in ``service <Name>`` of package
``<name>.<version>``.

**Types**: ``int``, ``float``, ``bool``, ``str`` as
``int64``, ``double``, ``bool``, ``string``; ``datetime`` as
``google.protobuf.Timestamp``; ``Decimal``, ``date`` and ``UUID`` as
``string`` in the JSON binding's form, for the same reason as there. A nullable
field is ``optional``; a list is ``repeated``. Enumerations travel as their
value type: the handler checks the choices, as it does over HTTP.

**Writes carry a field mask.** proto3 cannot tell a list sent empty from a list
not sent, nor a field sent as null from one left out of a PATCH. ``fields``
names what the write carries; a named field with no value is a null.

**Numbers come from a lock** (decision 6). In protobuf a field's identity is
its number. Derived from declaration order, reordering two fields would
silently swap their data on the wire. ``remote contract lock`` writes
``<name>.<version>.lock.json`` next to the contract; numbers never change and a
removed field's number is reserved forever. The lock also records which
actions are idempotent: a client retries those after a network failure, so one
that stops being idempotent would act twice, and the lock refuses to follow it
within a version.
"""

from __future__ import annotations

import datetime
import decimal
import json
import os
import uuid
from collections.abc import Container, Iterable, Mapping
from typing import TYPE_CHECKING, Any, cast

from ..contract import BATCHED, MessageSpec, ServiceSpec, _messages_of, contract_of
from ..exceptions import ConfigurationError, ContractError
from ..openapi import batched, filter_parameters

try:
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory, timestamp_pb2
    from google.protobuf.unknown_fields import UnknownFieldSet
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.binding.protobuf builds gRPC messages with protobuf, which is "
        "not installed. Install the grpc extra: "
        "pip install 'remote-framework[grpc]'") from error

if TYPE_CHECKING:
    from ..contract import FieldSpec, ResourceSpec

    #: What :func:`spec_of` takes: a contract, or the class that declares one.
    _Service = ServiceSpec | type
    #: A lock as given: the dict, or the path of its file.
    _Lock = Mapping[str, Any] | str | os.PathLike[str]
    #: What an operation is: its name, ``('act', name)`` for an action, or
    #: ``('batch', name)`` for either run on many records.
    _Operation = str | tuple[str, str]
    #: ``(rpc, resource, operation, request, response)``.
    _Method = tuple[str, ResourceSpec, _Operation, str, str]
    #: ``(field, type, has_presence, repeated)``: ``type`` is a Python type,
    #: ``'Timestamp'`` or the name of another message.
    _LayoutField = tuple[str, type | str, bool, bool]

F = descriptor_pb2.FieldDescriptorProto
TIMESTAMP = '.google.protobuf.Timestamp'
LOCK_FORMAT = 1

_SCALARS = {bool: F.TYPE_BOOL, int: F.TYPE_INT64, float: F.TYPE_DOUBLE, str: F.TYPE_STRING,
            decimal.Decimal: F.TYPE_STRING, datetime.date: F.TYPE_STRING,
            uuid.UUID: F.TYPE_STRING}
_TYPE_NAMES = {F.TYPE_BOOL: 'bool', F.TYPE_INT64: 'int64', F.TYPE_DOUBLE: 'double',
               F.TYPE_STRING: 'string'}


def spec_of(service: _Service) -> ServiceSpec:
    spec = service if isinstance(service, ServiceSpec) else contract_of(service)
    if not isinstance(spec, ServiceSpec):
        raise ConfigurationError(f'{service!r} is a resource; the binding takes the service')
    return spec


def package(spec: ServiceSpec) -> str:
    return f'{spec.name}.{spec.version}'


def service_name(spec: ServiceSpec) -> str:
    """The gRPC service's full name: ``catalog.v1.Catalog``."""
    return f'{package(spec)}.{spec.name[:1].upper()}{spec.name[1:]}'


def _camel(name: str) -> str:
    return ''.join(part[:1].upper() + part[1:] for part in name.split('_'))


# --- WHAT EACH RESOURCE BECOMES -----------------------------------------------------

def methods(spec: ServiceSpec) -> list[_Method]:
    """``[(rpc, resource, operation, request, response)]``, in a stable order.

    ``operation`` is ``'list'``, ``'get'``, ``'create'``, ``'update'``,
    ``'delete'``, ``('batch', name)`` or ``('act', name)``.
    """
    found: list[_Method] = []
    for r in spec.resources:
        n = r.name
        if 'list' in r.operations:
            found.append((f'List{n}', r, 'list', f'List{n}Request', f'{n}Page'))
        if 'get' in r.operations:
            found.append((f'Get{n}', r, 'get', f'Get{n}Request', n))
        if 'create' in r.operations:
            found.append((f'Create{n}', r, 'create', f'Create{n}Request', n))
        if 'update' in r.operations:
            found.append((f'Update{n}', r, 'update', f'Update{n}Request', n))
        if 'delete' in r.operations:
            found.append((f'Delete{n}', r, 'delete', f'Delete{n}Request', 'Empty'))
        for operation in batched(r).values():
            rpc = f'Batch{_camel(operation)}{n}'
            answered = operation in BATCHED or r.action(operation).returns != 'nothing'
            found.append((rpc, r, ('batch', operation), f'{rpc}Request',
                          f'{rpc}Response' if answered else 'Empty'))
        for act in r.actions:
            rpc = f'{_camel(act.name)}{n}'
            answer = (act.message.name if act.message is not None
                      else n if act.returns == 'record' else 'Empty')
            found.append((rpc, r, ('act', act.name), f'{rpc}Request', answer))
    return found


def _layout(spec: ServiceSpec) -> dict[str, list[_LayoutField]]:
    """``{message: [(field, type, has_presence, repeated)]}``, in declaration order.

    ``type`` is a Python type, ``'Timestamp'``, or the name of another message.
    """
    def kind(t: Any) -> type | str:
        if isinstance(t, MessageSpec):
            return t.name
        return 'Timestamp' if t is datetime.datetime else t

    layout: dict[str, list[_LayoutField]] = {}

    def add(name: str, fields: list[_LayoutField]) -> None:
        if name in layout:
            raise ContractError(
                f'{spec.name} {spec.version}',
                [f'two protobuf messages would be called {name}; rename the resource '
                 f'or action that produces it'])
        layout[name] = fields

    for r in spec.resources:
        # A write-only field is in the input, never in the record.
        add(r.name, [(f.name, kind(f.type), f.nullable, f.many) for f in r.fields
                     if not f.write_only])
        pk = ('pk', kind(r.pk.type), False, False)
        if 'list' in r.operations:
            filters: list[_LayoutField] = []
            for name, (field, lookup, _negated) in filter_parameters(r).items():
                if lookup == 'in':
                    filters.append((name, kind(field.type), False, True))
                elif lookup == 'isnull':
                    filters.append((name, bool, True, False))
                else:
                    filters.append((name, kind(field.type), True, False))
            filters += [('limit', int, True, False), ('offset', int, False, False),
                        ('ordering', str, False, True), ('cursor', str, True, False)]
            if any(f.searchable for f in r.fields):
                filters.append(('search', str, True, False))
            add(f'List{r.name}Request', filters)
            # No count in a page asked for by its cursor.
            add(f'{r.name}Page', [('count', int, True, False),
                                  ('results', r.name, False, True),
                                  ('next_cursor', str, True, False)])
        if 'get' in r.operations:
            add(f'Get{r.name}Request', [pk])
        if 'delete' in r.operations:
            add(f'Delete{r.name}Request', [pk])
        if 'create' in r.operations or 'update' in r.operations:
            add(f'{r.name}Input', [(f.name, kind(f.type), True, f.many) for f in r.fields
                                   if not f.read_only or f.pk])
        if 'create' in r.operations:
            add(f'Create{r.name}Request', [('values', f'{r.name}Input', False, False),
                                           ('fields', str, False, True)])
        if 'update' in r.operations:
            add(f'Update{r.name}Request', [pk, ('values', f'{r.name}Input', False, False),
                                           ('fields', str, False, True),
                                           ('partial', bool, False, False)])
        for operation in batched(r).values():
            name = f'{_camel(operation)}{r.name}'
            add(f'Batch{name}Request', [('pks', kind(r.pk.type), False, True)]
                if operation == 'delete' else [('records', f'{name}Request', False, True)])
            returns = 'count' if operation in ('update', 'delete') else (
                'record' if operation == 'create' else r.action(operation).returns)
            if isinstance(returns, MessageSpec):
                add(f'Batch{name}Response', [('answers', returns.name, False, True)])
            elif returns != 'nothing':
                add(f'Batch{name}Response', [('records', r.name, False, True)]
                    if returns == 'record' else [('count', int, False, False)])
        for act in r.actions:
            add(f'{_camel(act.name)}{r.name}Request',
                # An action on the collection names no record.
                ([] if act.on_collection else [pk])
                + [(p.name, kind(p.type), not p.many, p.many) for p in act.params])
    # Not those only an error holds: an error travels as JSON, in the metadata.
    for message in _messages_of(spec.resources, errors=False):
        add(message.name, [(f.name, kind(f.type), f.nullable, f.many) for f in message.fields])
    add('Empty', [])
    return layout


# --- THE LOCK -------------------------------------------------------------------------

def lock_path(service: _Service) -> str | None:
    """Where the lock of a contract declared in a module lives: next to it."""
    import inspect
    spec = spec_of(service)
    if isinstance(service, ServiceSpec):
        return None
    try:
        # A class with no source file gives None, whose TypeError is caught below.
        where = os.path.dirname(os.path.abspath(cast(str, inspect.getsourcefile(service))))
    except (TypeError, OSError):
        return None
    return os.path.join(where, f'{spec.name}.{spec.version}.lock.json')


def make_lock(service: _Service, previous: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The lock for the contract as it stands, keeping every number ``previous`` gave.

    A field new since ``previous`` gets the next free number of its message;
    one that disappeared moves to ``reserved``, so its number is never given
    again. Without ``previous``, numbers follow declaration order.
    """
    spec = spec_of(service)
    previous = previous or {}
    old_messages = previous.get('messages', {})
    old_reserved = previous.get('reserved', {})
    messages: dict[str, dict[str, int]] = {}
    reserved: dict[str, list[int]] = {}
    layout = _layout(spec)
    for message, fields in layout.items():
        before = old_messages.get(message, {})
        taken = set(before.values()) | set(old_reserved.get(message, ()))
        numbers: dict[str, int] = {}
        for name, *_ in fields:
            if name in before:
                numbers[name] = before[name]
            else:
                number = max(taken | set(numbers.values()) | {0}) + 1
                numbers[name] = number
                taken.add(number)
        messages[message] = numbers
        gone = sorted(set(old_reserved.get(message, ()))
                      | {n for f, n in before.items() if f not in numbers})
        if gone:
            reserved[message] = gone
    for message, fields in old_messages.items():
        if message not in layout:
            reserved[message] = sorted(set(fields.values())
                                       | set(old_reserved.get(message, ())))
    return {'format': LOCK_FORMAT, 'service': spec.name, 'version': spec.version,
            'messages': messages, 'reserved': reserved,
            'idempotent': sorted(_idempotent_actions(spec))}


def _idempotent_actions(spec: ServiceSpec) -> set[str]:
    return {f'{r.name}.{a.name}' for r in spec.resources for a in r.actions
            if a.idempotent}


def broken_promises(service: _Service, lock: Mapping[str, Any]) -> list[str]:
    """The actions ``lock`` records as idempotent that no longer are, as sentences.

    A client of this version retries an idempotent action after a network
    failure; the same action no longer idempotent then acts twice. Field
    numbers keep the wire readable and this keeps a retry safe, so neither may
    change within a version: the contract has to be published as the next one.
An action that is gone is ``contract diff``'s to report.
    """
    spec = spec_of(service)
    actions = {f'{r.name}.{a.name}': a for r in spec.resources for a in r.actions}
    return [f'{name} is no longer idempotent: a client of {spec.version} retries it '
            f'after a network failure, and would now act twice'
            for name in lock.get('idempotent', ())
            if name in actions and not actions[name].idempotent]


def unrecorded_promises(service: _Service, lock: Mapping[str, Any]) -> list[str]:
    """The idempotent actions ``lock`` does not record yet, as sentences."""
    recorded = set(lock.get('idempotent', ()))
    return [f'{name} is idempotent and the lock does not say so'
            for name in sorted(_idempotent_actions(spec_of(service)) - recorded)]


def dump_lock(lock: Mapping[str, Any]) -> str:
    """The lock as the text that is committed: sorted, stable, one trailing newline."""
    return json.dumps(lock, indent=2, sort_keys=True, ensure_ascii=False) + '\n'


def load_lock(service: _Service, lock: _Lock | None = None) -> Mapping[str, Any]:
    """The lock to build the binding with: ``lock`` (a dict or a path), or the file
    next to the contract. Refuses a missing or outdated one, naming the command."""
    spec = spec_of(service)
    where = None
    if lock is None:
        where = lock_path(service)
        if where is None or not os.path.exists(where):
            raise ConfigurationError(
                f'{spec.name} {spec.version} has no protobuf lock'
                + (f' ({where})' if where else '') + '. Field numbers are a field\'s '
                'identity in protobuf; derived from declaration order, reordering two '
                'fields would swap their data on the wire without an error. Write it '
                'with `remote contract lock <module>:<Service>` and commit it, or pass '
                'lock=')
    elif isinstance(lock, (str, os.PathLike)):
        where = os.fspath(lock)
    if where is not None:
        with open(where, encoding='utf-8') as handle:
            lock = json.load(handle)
    # A path, or no lock at all, was read from its file just above.
    table = cast('Mapping[str, Any]', lock)
    if (table.get('service'), table.get('version')) != (spec.name, spec.version):
        raise ConfigurationError(
            f'the lock is for {table.get("service")} {table.get("version")}, not '
            f'{spec.name} {spec.version}')
    stale = lock_problems(spec, table)
    if stale:
        raise ConfigurationError(
            f'the protobuf lock of {spec.name} {spec.version} is out of date: '
            + '; '.join(stale[:5]) + ('; ...' if len(stale) > 5 else '')
            + '. Run `remote contract lock` again and commit it')
    return table


def lock_problems(service: _Service, lock: Mapping[str, Any]) -> list[str]:
    """What the contract has that ``lock`` gives no number, as sentences."""
    messages = lock.get('messages', {})
    problems: list[str] = []
    for message, fields in _layout(spec_of(service)).items():
        numbered = messages.get(message)
        if numbered is None:
            problems.append(f'no message {message}')
            continue
        problems += [f'no number for {message}.{name}' for name, *_ in fields
                     if name not in numbered]
    return problems


# --- THE DESCRIPTOR -------------------------------------------------------------------

def _file(spec: ServiceSpec, lock: Mapping[str, Any]) -> descriptor_pb2.FileDescriptorProto:
    layout = _layout(spec)
    numbers = lock['messages']
    built = descriptor_pb2.FileDescriptorProto(
        name=f'{spec.name}/{spec.version}.proto', package=package(spec), syntax='proto3',
        dependency=['google/protobuf/timestamp.proto'])
    for message, fields in layout.items():
        described = built.message_type.add(name=message)
        for name, kind, presence, repeated in fields:
            f = described.field.add(name=name, number=numbers[message][name])
            if kind == 'Timestamp':
                f.type, f.type_name = F.TYPE_MESSAGE, TIMESTAMP
            elif isinstance(kind, str):
                f.type, f.type_name = F.TYPE_MESSAGE, f'.{built.package}.{kind}'
            else:
                f.type = _SCALARS[kind]
            if repeated:
                f.label = F.LABEL_REPEATED
                continue
            f.label = F.LABEL_OPTIONAL
            if presence and f.type != F.TYPE_MESSAGE:
                # proto3 `optional`: a synthetic oneof per field.
                f.proto3_optional = True
                f.oneof_index = len(described.oneof_decl)
                described.oneof_decl.add(name=f'_{name}')
        for number in lock.get('reserved', {}).get(message, ()):
            described.reserved_range.add(start=number, end=number + 1)
    rpcs = built.service.add(name=service_name(spec).rsplit('.', 1)[-1])
    for rpc, _, _, request, response in methods(spec):
        rpcs.method.add(name=rpc, input_type=f'.{built.package}.{request}',
                        output_type=f'.{built.package}.{response}')
    return built


def _repeated(field: Any) -> bool:
    """Whether a field's descriptor is a list. ``is_repeated`` says it since
    protobuf 6.31; ``label`` said it before, and is on its way out."""
    known = getattr(field, 'is_repeated', None)
    return bool(field.label == field.LABEL_REPEATED if known is None else known)


class ProtobufBinding:
    """A contract's messages and methods. One per contract and lock; cached."""

    def __init__(self, service: _Service, lock: _Lock | None = None) -> None:
        self.spec = spec_of(service)
        self.lock = load_lock(service, lock)
        self.file = _file(self.spec, self.lock)
        self.pool = descriptor_pool.DescriptorPool()
        self.pool.AddSerializedFile(timestamp_pb2.DESCRIPTOR.serialized_pb)
        self.pool.Add(self.file)
        self.file_descriptor = self.pool.FindFileByName(self.file.name)
        self.service = service_name(self.spec)
        self.methods: dict[str, tuple[ResourceSpec, _Operation, str, str]] = {
            rpc: (resource, operation, request, response)
            for rpc, resource, operation, request, response in methods(self.spec)}
        self._classes: dict[str, Any] = {}

    def message(self, name: str) -> Any:
        if name not in self._classes:
            descriptor = self.pool.FindMessageTypeByName(f'{package(self.spec)}.{name}')
            self._classes[name] = message_factory.GetMessageClass(descriptor)
        return self._classes[name]

    def path(self, rpc: str) -> str:
        """``/catalog.v1.Catalog/ListProducto``: what is called, and signed."""
        return f'/{self.service}/{rpc}'

    def rpc_for(self, resource: ResourceSpec, operation: _Operation) -> str:
        for rpc, (r, op, _, _) in self.methods.items():
            if r.name == resource.name and op == operation:
                return rpc
        raise KeyError((resource.name, operation))

    # --- between a message and the contract's wire form ---

    def to_message(self, name: str, values: Mapping[str, Any]) -> Any:
        """A message of type ``name`` from wire values (``None`` left unset)."""
        message = self.message(name)()
        fields = message.DESCRIPTOR.fields_by_name
        for key, value in values.items():
            if value is None or key not in fields:
                continue
            target = fields[key]
            inner = target.message_type
            if inner is not None and inner.full_name == 'google.protobuf.Timestamp':
                if _repeated(target):
                    for item in value:
                        getattr(message, key).add().FromDatetime(_aware(item))
                else:
                    getattr(message, key).FromDatetime(_aware(value))
            elif inner is not None and inner.file is self.file_descriptor:
                # One of the contract's messages, given as its wire dict; an
                # already-built message (a page's records) is taken as it is.
                items = value if _repeated(target) else [value]
                built = [item if not isinstance(item, dict)
                         else self.to_message(inner.name, item) for item in items]
                if _repeated(target):
                    getattr(message, key).extend(built)
                else:
                    getattr(message, key).CopyFrom(built[0])
            elif _repeated(target):
                getattr(message, key).extend(value)
            else:
                setattr(message, key, value)
        return message

    def from_message(self, message: Any, specs: Iterable[FieldSpec],
                     only: Container[str] | None = None) -> dict[str, Any]:
        """``{name: wire value}`` for the fields of ``specs`` the message carries.

        ``only``: a field mask; a named field without a value is ``None``. A
        nullable field not set is ``None``; anything else not set is left out.
        """
        values: dict[str, Any] = {}
        fields = message.DESCRIPTOR.fields_by_name
        for spec in specs:
            if spec.name not in fields or (only is not None and spec.name not in only):
                continue
            field = fields[spec.name]
            if _repeated(field):
                values[spec.name] = [self.wire(spec, item)
                                     for item in getattr(message, spec.name)]
            elif field.has_presence and not message.HasField(spec.name):
                if only is not None or spec.nullable:
                    values[spec.name] = None
            else:
                values[spec.name] = self.wire(spec, getattr(message, spec.name))
        return values

    def undeclared(self, message: Any) -> list[str]:
        """The fields ``message`` carries that this contract does not have.

        Protobuf keeps them aside without a word: a filter, a parameter or a
        value of a client newer than this service. Only their number travels.
        """
        found = [f'{message.DESCRIPTOR.name} field {field.field_number}'
                 for field in UnknownFieldSet(message)]
        for field, value in message.ListFields():
            if field.message_type is not None:
                for item in value if _repeated(field) else [value]:
                    found += self.undeclared(item)
        return found

    def wire(self, spec: FieldSpec, value: Any) -> Any:
        if spec.message is not None:
            # Every field of it, as an answer carries them all.
            return self.from_message(value, spec.message.fields)
        return _wire(spec, value)

    def record(self, resource: ResourceSpec, wire: Mapping[str, Any]) -> Any:
        return self.to_message(resource.name, _for_message(resource.fields, wire))

    def record_values(self, resource: ResourceSpec, message: Any) -> dict[str, Any]:
        return self.from_message(message, resource.fields)


def _aware(value: str | datetime.datetime) -> datetime.datetime:
    if isinstance(value, str):
        value = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('a datetime travels as a Timestamp, which is UTC: give it a zone')
    return value.astimezone(datetime.timezone.utc)


def _wire(spec: FieldSpec, value: Any) -> Any:
    if spec.type is datetime.datetime:
        # +00:00 and not Z: fromisoformat reads Z only from Python 3.11.
        return value.ToDatetime(tzinfo=datetime.timezone.utc).isoformat()
    return value


def _for_message(specs: Iterable[FieldSpec], wire: Mapping[str, Any]) -> dict[str, Any]:
    """Wire values as a message takes them: datetimes stay text, parsed on the way in."""
    return {spec.name: wire.get(spec.name) for spec in specs if spec.name in wire}


_BINDINGS: dict[tuple[ServiceSpec, Any, str | None], ProtobufBinding] = {}


def binding(service: _Service, lock: _Lock | None = None) -> ProtobufBinding:
    """The :class:`ProtobufBinding` of ``service``, built once per lock."""
    spec = spec_of(service)
    key = (spec, json.dumps(lock, sort_keys=True) if isinstance(lock, dict) else lock,
           None if lock is not None else lock_path(service))
    if key not in _BINDINGS:
        _BINDINGS[key] = ProtobufBinding(service, lock)
    return _BINDINGS[key]


# --- THE .proto FILE ------------------------------------------------------------------

def to_proto(service: _Service, lock: _Lock | None = None) -> str:
    """The contract as a ``.proto`` file, for consumers in other languages."""
    spec = spec_of(service)
    built = _file(spec, load_lock(service, lock))
    lines = [f'// {spec.name} {spec.version}, generated from its contract. Do not edit.',
             'syntax = "proto3";', '', f'package {built.package};', '',
             'import "google/protobuf/timestamp.proto";', '']
    for message in built.message_type:
        lines.append(f'message {message.name} {{')
        for f in message.field:
            if f.type == F.TYPE_MESSAGE:
                kind = ('google.protobuf.Timestamp' if f.type_name == TIMESTAMP
                        else f.type_name.rsplit('.', 1)[-1])
            else:
                kind = _TYPE_NAMES[f.type]
            label = ('repeated ' if f.label == F.LABEL_REPEATED
                     else 'optional ' if f.proto3_optional else '')
            lines.append(f'  {label}{kind} {f.name} = {f.number};')
        if message.reserved_range:
            numbers = ', '.join(str(r.start) for r in message.reserved_range)
            lines.append(f'  reserved {numbers};')
        lines += ['}', '']
    for described in built.service:
        lines.append(f'service {described.name} {{')
        for m in described.method:
            lines.append(f'  rpc {m.name}({m.input_type.rsplit(".", 1)[-1]}) returns '
                         f'({m.output_type.rsplit(".", 1)[-1]});')
        lines += ['}', '']
    return '\n'.join(lines)


__all__ = ['ProtobufBinding', 'binding', 'broken_promises', 'dump_lock', 'load_lock',
           'lock_path', 'lock_problems', 'make_lock', 'unrecorded_promises', 'methods', 'service_name', 'to_proto']
