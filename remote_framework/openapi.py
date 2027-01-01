"""A contract as an OpenAPI 3.1 document: the REST binding, written down.

A contract says what a service offers. This module says how that travels over
HTTP, and writes it in the form other tools read: code generators, gateways,
API catalogues, a reviewer looking at a diff. It is also the specification a
server generated from the contract will have to meet, so each rule here is one
the server, the client and the fakes share.

- Paths are ``/v1/products/`` and ``/v1/products/{id}/``: the major version,
  then the resource's ``path``, which is its name lower-cased with an ``s``
  unless it declares another (``x-remote-path`` on its schema).
- A resource that takes batches (``x-remote-batch`` on its schema, the most
  records of one) has ``_batch_create/``, ``_batch_update/`` and
  ``_batch_delete/`` under that, for the operations it allows; and
  ``_batch_<action>/`` for an action that does (``x-remote-batch`` on it).
- ``x-remote-cache`` on a resource's schema is for how many seconds what a client
  read is good.
- ``list`` is a GET on the collection and always answers a page:
  ``{count, next, previous, results}``. ``create`` is a POST there; ``get``,
  ``update`` (PUT and PATCH) and ``delete`` act on the item.
- Each allowed lookup is one query parameter: the bare field name for
  ``exact``, ``price__lt`` for the rest, and the same with ``exclude__`` in
  front to negate it. A sequence travels comma-separated, as
  :mod:`remote_framework.querystring` sends it.
- A ``Decimal`` is a string, a ``datetime`` is RFC 3339 with its offset, and a
  nullable field is ``[type, "null"]``.
- A Message is a component schema of its own name, marked
  ``x-remote-message``, which the fields that hold it refer to with ``$ref``.
- An event the service sends is a component schema of its own name, marked
  ``x-remote-event`` with its type: what its ``data`` holds. No path leads to it,
  since it travels by a queue, as a CloudEvent, and not by HTTP.

The same contract always produces the same document, byte for byte, so the
exported file can be committed and its diff read.

:func:`from_openapi` reads such a document back into the contract it
describes, exactly: ``from_openapi(to_openapi(spec)) == spec``. It reads only
documents written under this binding. One that follows other rules would
become a contract the client could not talk to, so it is refused, saying
which rule it breaks.
"""

from __future__ import annotations

import datetime
import decimal
import json
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

from .codec import default as wire_form
from .contract import (
    BATCHED,
    DEFAULT_MAX_PAGE_SIZE,
    DEFAULT_PAGE_SIZE,
    LOOKUPS,
    NO_DEFAULT,
    ActionSpec,
    ErrorSpec,
    EventSpec,
    FieldSpec,
    MessageSpec,
    ResourceSpec,
    ServiceSpec,
    _service_identity_problems,
    default_path,
)
from .exceptions import ContractError
from .querystring import EXCLUDE_PREFIX

OPENAPI_VERSION = '3.1.0'

#: Which set of the rules above a document follows. Importing a document
#: needs to know, the day a rule changes, which one it was written under.
#: Binding 2 says what a write requires: ``X.Create``, ``X.Write``
#: and ``X.Patch`` instead of one ``X.Write`` that required nothing.
BINDING_VERSION = 2

#: The bindings a document may have been written under and still be read.
READABLE_BINDINGS = (1, 2)

#: How each contract type is written. A Decimal is a string: as a JSON number
#: it becomes a float in most parsers and loses digits past the 17th, which is
#: exactly what the client's own encoder used to do.
TYPE_SCHEMAS: dict[type, dict[str, Any]] = {
    bool: {'type': 'boolean'},
    int: {'type': 'integer', 'format': 'int64'},
    float: {'type': 'number', 'format': 'double'},
    decimal.Decimal: {'type': 'string', 'format': 'decimal'},
    str: {'type': 'string'},
    datetime.date: {'type': 'string', 'format': 'date'},
    datetime.datetime: {'type': 'string', 'format': 'date-time'},
    uuid.UUID: {'type': 'string', 'format': 'uuid'},
}

# Component names are built with a dot, which a resource name cannot contain,
# so no resource can collide with them -- not even one called `Error`.
ERROR_SCHEMA = 'remote.Error'
VALIDATION_ERROR_SCHEMA = 'remote.ValidationError'

_LOOKUP_DESCRIPTIONS = {
    'exact': 'is equal to this',
    'in': 'is one of these, comma-separated',
    'gt': 'is greater than this',
    'gte': 'is greater than or equal to this',
    'lt': 'is less than this',
    'lte': 'is less than or equal to this',
    'contains': 'contains this, case-sensitively',
    'icontains': 'contains this, case-insensitively',
    'startswith': 'starts with this',
    'endswith': 'ends with this',
    'isnull': 'is null (true) or is not (false)',
}

_WRITE_OPERATIONS = ('create', 'update')


def collection_path(service: ServiceSpec, resource: ResourceSpec) -> str:
    """Where a resource's collection is served."""
    return _collection_path(service.version, resource.path)


def item_path(service: ServiceSpec, resource: ResourceSpec) -> str:
    """Where one record of a resource is served."""
    return _item_path(service.version, resource.path, resource.pk.name)


def _collection_path(version: str, path: str) -> str:
    return f'/{version}/{path}/'


def _item_path(version: str, path: str, pk_name: str) -> str:
    return f'{_collection_path(version, path)}{{{pk_name}}}/'


#: The segment after the collection's at which a batch is written, by operation;
#: an action's is made the same way.
#: No key hides behind one, since a record is never asked for with POST; and no
#: action has the name, since none begins with an underscore.
BATCH_SEGMENTS = {f'_batch_{operation}': operation for operation in BATCHED}


def batched(resource: ResourceSpec) -> dict[str, str]:
    """``{segment: operation}`` for the batches ``resource`` takes, an action by its name;
    empty without ``batch=``."""
    written = {} if resource.batch is None else {
        segment: operation for segment, operation in BATCH_SEGMENTS.items()
        if operation in resource.operations}
    return {**written, **{f'_batch_{act.name}': act.name for act in resource.actions
                          if act.batch is not None}}


def _batch_name(resource: ResourceSpec, operation: str) -> str:
    """The schema of the body of a batch."""
    # An action's has its name as it is, as the schema of its parameters has.
    return f'{resource.name}.{operation}.Batch' if operation not in BATCHED \
        else f'{resource.name}.{operation.capitalize()}Batch'


def _declared_path(name: str, schema: Any) -> str:
    """The segment a document serves the resource ``name`` at."""
    path = schema.get('x-remote-path') if isinstance(schema, dict) else None
    return path if isinstance(path, str) else default_path(name)


def filter_parameters(resource: ResourceSpec) -> dict[str, tuple[FieldSpec, str, bool]]:
    """Every filter parameter of ``list``: name -> ``(field, lookup, negated)``.

    The one list both ends use: the export declares exactly these, and the
    generated server accepts exactly these. ``exact`` is the bare field name;
    each lookup has an ``exclude__`` twin, since the whitelist governs both.
    """
    parameters: dict[str, tuple[FieldSpec, str, bool]] = {}
    for field in resource.fields:
        for negated in (False, True):
            for lookup in field.lookups:
                name = field.name if lookup == 'exact' else f'{field.name}__{lookup}'
                if negated:
                    name = EXCLUDE_PREFIX + name
                parameters[name] = (field, lookup, negated)
    return parameters


def to_openapi(service: ServiceSpec) -> dict[str, Any]:
    """The OpenAPI 3.1 document for a :class:`~remote_framework.contract.ServiceSpec`.

    A plain dict of JSON-compatible values, in a fixed order.
    """
    paths: dict[str, Any] = {}
    schemas: dict[str, Any] = {}
    for resource in service.resources:
        schemas.update(_resource_schemas(resource))
        paths.update(_resource_paths(service, resource))
    for message in service.messages:
        schemas[message.name] = _message_schema(message)
    for error in service.errors:
        schemas[error.name] = _error_schema(error)
    for event in service.events:
        schemas[event.name] = _event_schema(event)

    schemas[ERROR_SCHEMA] = {
        'type': 'object',
        'properties': {'detail': {'type': 'string'}},
        'description': 'Why the request was refused.',
    }
    schemas[VALIDATION_ERROR_SCHEMA] = {
        'type': 'object',
        'additionalProperties': {'type': 'array', 'items': {'type': 'string'}},
        'description': 'The messages for each field that was refused.',
    }

    return {
        'openapi': OPENAPI_VERSION,
        'info': _info(service),
        'x-remote-binding': BINDING_VERSION,
        'tags': [{'name': resource.name} for resource in service.resources],
        'paths': paths,
        'components': {'schemas': schemas},
    }


def _info(service: ServiceSpec) -> dict[str, str]:
    info = {'title': service.name, 'version': service.version}
    if service.deprecated is not None:
        info['x-remote-deprecated'] = service.deprecated
    if service.sunset is not None:
        info['x-remote-sunset'] = service.sunset
    return info


def dumps(service: ServiceSpec) -> str:
    """:func:`to_openapi` as JSON text, ending in a newline, stable to the byte."""
    return json.dumps(to_openapi(service), indent=2, ensure_ascii=False) + '\n'


# --- SCHEMAS ----------------------------------------------------------------


def _value_schema(field: FieldSpec, nullable: bool | None = None) -> dict[str, Any]:
    """The schema of a field's value; ``nullable`` overrides the field's own."""
    if nullable is None:
        nullable = field.nullable
    schema = _item_schema(field)
    marks: dict[str, Any] = {} if field.deprecated is None else {
        # `deprecated` is what OpenAPI tools show; the reason, which they
        # have nowhere to put, travels beside it.
        'deprecated': True, 'x-remote-deprecated': field.deprecated}
    if field.write_only:
        # Taken on writes, never in an answer: OpenAPI's own word for it
        #, on every schema the field appears in.
        marks['writeOnly'] = True
    if field.message is not None:
        # A reference has no `type` to add "null" to: a nullable one is
        # either the message or null.
        if field.many:
            schema = {'type': ['array', 'null'] if nullable else 'array', 'items': schema,
                      **_item_counts(field)}
        elif nullable:
            schema = {'anyOf': [schema, {'type': 'null'}]}
        return {**schema, **marks}
    if field.many:
        schema = {'type': 'array', 'items': schema, **_item_counts(field)}
    elif nullable and field.choices:
        # JSON Schema checks enum against the value itself: null has to be
        # listed, or a nullable enumeration could never be null.
        schema['enum'] = schema['enum'] + [None]
    if nullable:
        schema['type'] = [schema['type'], 'null']
    schema.update(marks)
    return schema


def _item_counts(field: FieldSpec) -> dict[str, int]:
    """``minItems``/``maxItems`` for a list's ``min_items``/``max_items``."""
    counts = {'minItems': field.min_items, 'maxItems': field.max_items}
    return {keyword: value for keyword, value in counts.items() if value is not None}


#: A bound as JSON Schema says it, for a number that travels as a number.
_BOUND_KEYWORDS = {'ge': 'minimum', 'gt': 'exclusiveMinimum',
                   'le': 'maximum', 'lt': 'exclusiveMaximum'}


def _item_schema(field: FieldSpec, constraints: bool = True) -> dict[str, Any]:
    """The schema of one value: the field's, or one element of a list.

    ``constraints=False`` for a filter's value: ``quantity__lt=0`` is a fair
    question about a field that is never below 1, with an empty answer.
    """
    if field.message is not None:
        return _ref(field.message.name)
    schema = dict(TYPE_SCHEMAS[field.type])
    if field.max_length is not None:
        schema['maxLength'] = field.max_length
    if constraints:
        if field.min_length is not None:
            schema['minLength'] = field.min_length
        if field.pattern is not None:
            schema['pattern'] = field.pattern
        for option, keyword in _BOUND_KEYWORDS.items():
            bound = getattr(field, option)
            if bound is None:
                continue
            if field.type is decimal.Decimal:
                # A Decimal travels as a string, which JSON Schema's
                # minimum does not apply to; its own words keep it exact.
                schema[f'x-remote-{option}'] = str(bound)
            else:
                schema[keyword] = bound
    if field.choices:
        schema['enum'] = list(field.choices)
    if field.ref is not None:
        # OpenAPI has no notion of "the key of that other schema"; the
        # extension keeps it, and the fourth of them.
        schema['x-remote-ref'] = field.ref
    return schema


def _ref(name: str) -> dict[str, str]:
    return {'$ref': f'#/components/schemas/{name}'}


def _resource_schemas(resource: ResourceSpec) -> dict[str, Any]:
    properties = {field.name: _value_schema(field) for field in resource.fields}
    for field in resource.fields:
        if field.read_only:
            # The server sets it. Here and not only by its absence from the
            # write schemas, so it survives an export and import even for a
            # resource that accepts no writes.
            properties[field.name] = {**properties[field.name], 'readOnly': True}
        if field.has_initial:
            # Not `default`: to every OpenAPI tool that is what a client may
            # leave out, and no client sends this field at all.
            properties[field.name]['x-remote-initial'] = (
                None if field.initial is None
                else [_json_value(v) for v in field.initial] if field.many
                else _json_value(field.initial))
    schemas: dict[str, Any] = {
        resource.name: {
            'type': 'object',
            'properties': properties,
            # Every declared field is in every answer but a write-only one; a
            # nullable one may be null, not absent. Extra properties are allowed on purpose: a
            # field added to the contract is a compatible change only if an
            # old client does not reject the answer that carries it.
            'required': [field.name for field in resource.fields
                         if not field.write_only],
            # Also implied by the item path, but a resource offering neither
            # get, update nor delete has no item path, and its identity would
            # otherwise not survive an export and import.
            'x-remote-primary-key': resource.pk.name,
        },
        f'{resource.name}.Page': {
            'type': 'object',
            'properties': {
                # Null in a page asked for by its cursor: counted once, not per page.
                'count': {'type': ['integer', 'null'], 'minimum': 0},
                'next': {'type': ['string', 'null'], 'format': 'uri'},
                'next_cursor': {'type': ['string', 'null']},
                'previous': {'type': ['string', 'null'], 'format': 'uri'},
                'results': {'type': 'array', 'items': _ref(resource.name)},
            },
            'required': ['count', 'results'],
        },
    }
    if resource.path != default_path(resource.name):
        # The paths say it too, but not which resource each belongs to.
        schemas[resource.name]['x-remote-path'] = resource.path
    if resource.batch is not None:
        schemas[resource.name]['x-remote-batch'] = resource.batch
    if resource.cache is not None:
        # Not as Cache-Control: an HTTP cache would find it by its URL, whoever asked.
        schemas[resource.name]['x-remote-cache'] = resource.cache
    for operation in batched(resource).values():
        schemas[_batch_name(resource, operation)] = _batch_schema(resource, operation)
    for act in resource.actions:
        if act.params:
            schemas[f'{resource.name}.{act.name}'] = _params_schema(resource, act)
    if 'create' in resource.operations:
        schemas[f'{resource.name}.Create'] = _write_schema(
            resource, with_pk=True, with_required=True,
            description=f'What creating a {resource.name} takes.')
    if 'update' in resource.operations:
        # The primary key travels in the URL; a body cannot move a record.
        schemas[f'{resource.name}.Write'] = _write_schema(
            resource, with_pk=False, with_required=True,
            description=f'What replacing a {resource.name} takes.')
        schemas[f'{resource.name}.Patch'] = _write_schema(
            resource, with_pk=False, with_required=False,
            description=f'The fields changing a {resource.name} may carry; '
                        f'none is required.')
    return schemas


def _batch_schema(resource: ResourceSpec, operation: str) -> dict[str, Any]:
    """The body of a batch: up to ``batch`` records, or keys for a delete."""
    key = _value_schema(resource.pk, nullable=False)
    if operation not in BATCHED:
        act = resource.action(operation)
        keyed = {'type': 'object', 'properties': {resource.pk.name: key},
                 'required': [resource.pk.name]}
        return {
            'type': 'object',
            'properties': {'records': {
                'type': 'array', 'minItems': 1, 'maxItems': act.batch,
                'items': {'allOf': [_ref(f'{resource.name}.{act.name}'), keyed]}
                if act.params else keyed}},
            'required': ['records'],
            'description': f'The {resource.name} records to {act.name} together, each its key '
                           f'and its parameters: all of them, or none if one is refused.',
        }
    holds = {
        'create': _ref(f'{resource.name}.Create'),
        # The key is in each record: a batch has one URL for all of them.
        'update': {'allOf': [_ref(f'{resource.name}.Patch'), {
            'type': 'object', 'properties': {resource.pk.name: key},
            'required': [resource.pk.name]}]},
        'delete': key,
    }[operation]
    name = 'keys' if operation == 'delete' else 'records'
    return {
        'type': 'object',
        'properties': {name: {'type': 'array', 'items': holds, 'minItems': 1,
                              'maxItems': resource.batch}},
        'required': [name],
        'description': f'The {resource.name} records to {operation} together: all of them, '
                       f'or none if one is refused.',
    }


def _structure_properties(fields: Sequence[FieldSpec]) -> dict[str, Any]:
    """The fields of a message, an error or an event, each with its default."""
    properties: dict[str, Any] = {}
    for field in fields:
        schema = _value_schema(field)
        if field.has_default:
            schema['default'] = _json_default(field)
        properties[field.name] = schema
    return properties


def _message_schema(message: MessageSpec) -> dict[str, Any]:
    """A message as a component: its fields, their defaults, what is required.

    One schema for both directions, since nothing in a message is read-only:
    ``required`` is what a write has to send, and an answer carries every
    field anyway.
    """
    schema = {'type': 'object', 'x-remote-message': True,
              'properties': _structure_properties(message.fields),
              'description': f'A {message.name}: a structure without identity.'}
    required = [field.name for field in message.fields if field.required]
    if required:
        schema['required'] = required
    return schema


def _error_schema(error: ErrorSpec) -> dict[str, Any]:
    """A business error as a component: the whole body it is answered with.

    ``x-remote-error`` marks it and holds its status, which a schema has no
    other place for; the code is the one value ``code`` takes.
    """
    data: dict[str, Any] = {'type': 'object',
                            'properties': _structure_properties(error.fields)}
    if error.fields:
        # Every field is in every answer; a default is what raising it may omit.
        data['required'] = [field.name for field in error.fields]
    return {
        'type': 'object',
        'x-remote-error': error.status,
        'properties': {'detail': {'type': 'string'}, 'code': {'const': error.code},
                       'data': data},
        'required': ['detail', 'code', 'data'],
        'description': error.description or f'The request was refused: {error.code}.',
    }


def _event_schema(event: EventSpec) -> dict[str, Any]:
    """An event as a component: what its ``data`` holds, and its type as the mark."""
    schema: dict[str, Any] = {'type': 'object', 'x-remote-event': event.type}
    if event.deprecated is not None:
        schema.update({'deprecated': True, 'x-remote-deprecated': event.deprecated})
    schema['properties'] = _structure_properties(event.fields)
    if event.fields:
        # Every one says them all; a default is what sending it may omit.
        schema['required'] = [field.name for field in event.fields]
    schema['description'] = event.description or f'What an event {event.type} says.'
    return schema


def _json_default(field: FieldSpec) -> Any:
    if field.default is None:
        return None
    if field.many:
        return [_json_value(item) for item in field.default]
    return _json_value(field.default)


def _params_schema(resource: ResourceSpec, act: ActionSpec) -> dict[str, Any]:
    """The body of an action: its parameters, their defaults, what is required."""
    properties: dict[str, Any] = {}
    for param in act.params:
        schema = _value_schema(param)
        if param.has_default:
            schema['default'] = (None if param.default is None
                                 else [_json_value(v) for v in param.default] if param.many
                                 else _json_value(param.default))
        properties[param.name] = schema
    schema = {'type': 'object', 'properties': properties,
              'description': f'What the {act.name} action on a {resource.name} takes.'}
    required = [param.name for param in act.params if param.required]
    if required:
        schema['required'] = required
    return schema


def _write_schema(resource: ResourceSpec, with_pk: bool, with_required: bool,
                  description: str) -> dict[str, Any]:
    """The body of a write: the writable fields, their defaults, what is required."""
    fields = [field for field in resource.fields
              if not field.read_only and (with_pk or not field.pk)]
    properties: dict[str, Any] = {}
    for field in fields:
        schema = _value_schema(field)
        if with_required and field.has_default:
            if field.default is None:
                schema['default'] = None
            elif field.many:
                schema['default'] = [_json_value(item) for item in field.default]
            else:
                schema['default'] = _json_value(field.default)
        properties[field.name] = schema
    schema = {'type': 'object', 'properties': properties,
              'description': description}
    required = [field.name for field in fields if field.required]
    if with_required and required:
        schema['required'] = required
    return schema


def _json_value(value: object) -> Any:
    """A default as JSON: itself, or its wire form for Decimal, dates, UUID."""
    if isinstance(value, (bool, int, float, str)):
        return value
    return wire_form(value)


# --- PATHS ------------------------------------------------------------------


def _resource_paths(service: ServiceSpec, resource: ResourceSpec) -> dict[str, Any]:
    ops = resource.operations
    collection: dict[str, Any] = {}
    if 'list' in ops:
        collection['get'] = _list_operation(resource)
    if 'create' in ops:
        collection['post'] = _write_operation(
            resource, 'create', f'Create a {resource.name}.', 'Create',
            status='201')

    item: dict[str, Any] = {}
    if 'get' in ops:
        item['get'] = _operation(
            resource, 'get', f'Fetch one {resource.name}.',
            {'200': _json_response(f'The {resource.name}.', _ref(resource.name)),
             '404': _not_found(resource)})
    if 'update' in ops:
        item['put'] = _write_operation(
            resource, 'update', f'Replace a {resource.name}.', 'Write',
            missing=True)
        item['patch'] = _write_operation(
            resource, 'partial_update', f'Change some fields of a {resource.name}.',
            'Patch', missing=True)
    if 'delete' in ops:
        item['delete'] = _operation(
            resource, 'delete', f'Delete a {resource.name}.',
            {'204': {'description': 'Deleted.'}, '404': _not_found(resource)})

    for method, operation in (('get', 'list'), ('post', 'create')):
        if method in collection:
            _restricted(collection[method], resource.callers_for(operation))
            _refusing(collection[method], resource.errors_for(operation))
    for method, operation in (('get', 'get'), ('put', 'update'), ('patch', 'update'),
                              ('delete', 'delete')):
        if method in item:
            _restricted(item[method], resource.callers_for(operation))
            _refusing(item[method], resource.errors_for(operation))

    paths: dict[str, Any] = {}
    if collection:
        paths[collection_path(service, resource)] = collection
    for segment, operation in batched(resource).items():
        paths[f'{collection_path(service, resource)}{segment}/'] = {
            'post': _batch_operation(resource, operation)}
    pk_parameter = {'name': resource.pk.name, 'in': 'path', 'required': True,
                    'schema': _value_schema(resource.pk, nullable=False)}
    for act in resource.actions:
        if act.on_collection:
            # No key in the path: a verb of the collection.
            paths[f'{collection_path(service, resource)}{act.name}/'] = {
                'post': _action_operation(resource, act)}
            continue
        paths[f'{item_path(service, resource)}{act.name}/'] = {
            'parameters': [dict(pk_parameter)],
            'post': _action_operation(resource, act),
        }
    if item:
        paths[item_path(service, resource)] = {
            'parameters': [{
                'name': resource.pk.name,
                'in': 'path',
                'required': True,
                'schema': _value_schema(resource.pk, nullable=False),
            }],
            **item,
        }
    return paths


def _batch_operation(resource: ResourceSpec, name: str) -> dict[str, Any]:
    if name not in BATCHED:
        return _action_batch(resource, resource.action(name))
    if name == 'create':
        answer = _json_response(f'The {resource.name} records, as stored, in their order.', {
            'type': 'object', 'required': ['records'], 'properties': {
                'records': {'type': 'array', 'items': _ref(resource.name)}}})
    else:
        answer = _json_response(
            f'How many {resource.name} records were written. A key no record has is '
            f'left out, and not an error.', {
                'type': 'object', 'required': ['count'], 'properties': {
                    'count': {'type': 'integer', 'minimum': 0}}})
    operation = _operation(
        resource, f'{name}_batch', f'{name.capitalize()} several {resource.name} records '
        f'together, or none.',
        {'201' if name == 'create' else '200': answer,
         '400': _json_response('A record was refused, and none was written. The names say '
                               'which: "record 3: price".', _ref(VALIDATION_ERROR_SCHEMA))},
        requestBody={'required': True, 'content': {'application/json': {
            'schema': _ref(_batch_name(resource, name))}}})
    _restricted(operation, resource.callers_for(name))
    _refusing(operation, resource.errors_for(name))
    return operation


def _action_batch(resource: ResourceSpec, act: ActionSpec) -> dict[str, Any]:
    if act.returns == 'nothing':
        responses: dict[str, Any] = {'204': {'description': 'Done, on all of them.'}}
    else:
        name, holds = (('records', resource.name) if act.message is None
                       else ('answers', act.message.name))
        responses = {'200': _json_response(
            f'What {act.name} answers for each, in their order.', {
                'type': 'object', 'required': [name], 'properties': {
                    name: {'type': 'array', 'items': _ref(holds)}}})}
    responses['400'] = _json_response(
        'A record was refused, and none was written. The names say which: '
        '"record 3: quantity".', _ref(VALIDATION_ERROR_SCHEMA))
    responses['404'] = _json_response(
        f'No {resource.name} has one of the keys, and none was written.', _ref(ERROR_SCHEMA))
    operation = _operation(
        resource, f'{act.name}_batch', f'{act.name} several {resource.name} records '
        f'together, or none.', responses,
        requestBody={'required': True, 'content': {'application/json': {
            'schema': _ref(_batch_name(resource, act.name))}}})
    _restricted(operation, resource.callers_for(act))
    _refusing(operation, resource.errors_for(act))
    return operation


def _restricted(operation: dict[str, Any], callers: frozenset[str] | None) -> None:
    """Say who may call ``operation``, and what anyone else gets.

    ``x-remote-callers`` is the contract's own list, read back by
    ``from_openapi``; 401 and 403 are what the server answers outside it.
    """
    if callers is None:
        return
    operation['x-remote-callers'] = sorted(callers)
    operation['responses']['401'] = {'description': 'Not authenticated as any caller.'}
    operation['responses']['403'] = {'description': 'Not one of x-remote-callers.'}


def _refusing(operation: dict[str, Any], errors: Sequence[ErrorSpec]) -> None:
    """Say which business errors ``operation`` may answer with.

    ``x-remote-errors`` is the contract's own list, read back by
    ``from_openapi``; each is also under the response of its status, beside
    whatever else that status already means there.
    """
    if not errors:
        return
    operation['x-remote-errors'] = [error.name for error in errors]
    responses = operation['responses']
    for status in sorted({error.status for error in errors}):
        mine = [error for error in errors if error.status == status]
        options = [_ref(error.name) for error in mine]
        said = 'Refused: ' + ', '.join(error.code for error in mine) + '.'
        before = responses.get(str(status))
        if before is not None:
            said = f"{before['description']} Or refused: {said.split(': ', 1)[1]}"
            options.insert(0, before['content']['application/json']['schema']
                           if 'content' in before else _ref(ERROR_SCHEMA))
        responses[str(status)] = _json_response(
            said, options[0] if len(options) == 1 else {'anyOf': options})


def _action_operation(resource: ResourceSpec, act: ActionSpec) -> dict[str, Any]:
    responses: dict[str, Any]
    if act.message is not None:
        responses = {'200': _json_response(f'What {act.name} answers.',
                                           _ref(act.message.name))}
    elif act.returns == 'record':
        responses = {'200': _json_response(f'The {resource.name}, after {act.name}.',
                                           _ref(resource.name))}
    else:
        responses = {'204': {'description': 'Done.'}}
    responses['400'] = _json_response('The parameters were refused.',
                                      _ref(VALIDATION_ERROR_SCHEMA))
    if not act.on_collection:
        responses['404'] = _not_found(resource)
    extra: dict[str, Any] = {'x-remote-idempotent': act.idempotent}
    if act.batch is not None:
        extra['x-remote-batch'] = act.batch
    if act.params:
        extra['requestBody'] = {'required': True, 'content': {'application/json': {
            'schema': _ref(f'{resource.name}.{act.name}')}}}
    summary = (f'{act.name}, on the {resource.name} collection.' if act.on_collection
               else f'{act.name} a {resource.name}.')
    operation = _operation(resource, act.name, summary, responses, **extra)
    _restricted(operation, resource.callers_for(act))
    _refusing(operation, resource.errors_for(act))
    return operation


def _operation(resource: ResourceSpec, action: str, summary: str, responses: dict[str, Any],
               **extra: Any) -> dict[str, Any]:
    return {
        'operationId': f'{resource.name}_{action}',
        'summary': summary,
        'tags': [resource.name],
        **extra,
        'responses': responses,
    }


def _json_response(description: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {'description': description,
            'content': {'application/json': {'schema': schema}}}


def _not_found(resource: ResourceSpec) -> dict[str, Any]:
    return _json_response(f'No {resource.name} has that {resource.pk.name}.',
                          _ref(ERROR_SCHEMA))


def _write_operation(resource: ResourceSpec, action: str, summary: str, body: str,
                     status: str = '200', missing: bool = False) -> dict[str, Any]:
    responses: dict[str, Any] = {
        status: _json_response(f'The {resource.name}, as stored.',
                               _ref(resource.name)),
        '400': _json_response('The payload was refused.',
                              _ref(VALIDATION_ERROR_SCHEMA)),
    }
    if missing:
        responses['404'] = _not_found(resource)
    return _operation(resource, action, summary, responses, requestBody={
        'required': True,
        'content': {'application/json': {
            'schema': _ref(f'{resource.name}.{body}')}},
    })


def _list_operation(resource: ResourceSpec) -> dict[str, Any]:
    return _operation(
        resource, 'list', f'List {resource.name} records.',
        {'200': _json_response(f'A page of {resource.name} records.',
                               _ref(f'{resource.name}.Page'))},
        parameters=_list_parameters(resource))


def _list_parameters(resource: ResourceSpec) -> list[dict[str, Any]]:
    parameters = [
        _query('limit', {'type': 'integer', 'minimum': 0,
                         'maximum': resource.max_page_size,
                         'default': resource.page_size},
               f'How many records to return; {resource.page_size} if not '
               f'given, at most {resource.max_page_size} in one page, and '
               f'next says where the rest is. 0 returns the count alone.'),
        _query('offset', {'type': 'integer', 'minimum': 0},
               'How many records to skip.'),
        _query('cursor', {'type': 'string'},
               'The next_cursor of the page before, to start after its last record: '
               'a record deleted or created meanwhile skips or repeats no other. '
               'Send the same filters and ordering with it, and no offset.'),
    ]

    orderable = [field.name for field in resource.fields if field.orderable]
    if orderable:
        choices = [name for field in orderable for name in (field, f'-{field}')]
        parameters.append(_query(
            'ordering', {'type': 'array', 'items': {'type': 'string',
                                                    'enum': choices}},
            'Fields to order by, comma-separated. A leading - reverses one.',
            style='form', explode=False))

    searchable = [field.name for field in resource.fields if field.searchable]
    if searchable:
        parameter = _query(
            'search', {'type': 'string'},
            f"Case-insensitive text search over {', '.join(searchable)}.")
        # Which fields a search covers is part of the contract, and the
        # parameter alone cannot say it.
        parameter['x-remote-search-fields'] = searchable
        parameters.append(parameter)

    for name, (field, lookup, negated) in filter_parameters(resource).items():
        parameters.append(_filter_parameter(name, field, lookup, negated))
    return parameters


def _filter_parameter(name: str, field: FieldSpec, lookup: str,
                      negated: bool) -> dict[str, Any]:
    verb = 'Leaves out records' if negated else 'Records'
    description = f'{verb} whose {field.name} {_LOOKUP_DESCRIPTIONS[lookup]}.'
    if lookup == 'isnull':
        return _query(name, {'type': 'boolean'}, description)
    if lookup == 'in':
        # Comma-separated, never a repeated key: the server keeps only the
        # last of those.
        return _query(name,
                      {'type': 'array', 'minItems': 1,
                       'items': _item_schema(field, constraints=False)},
                      description, style='form', explode=False)
    return _query(name, _item_schema(field, constraints=False), description)


def _query(name: str, schema: dict[str, Any], description: str,
           **serialization: Any) -> dict[str, Any]:
    return {'name': name, 'in': 'query', 'required': False,
            'description': description, 'schema': schema, **serialization}


# --- IMPORT -------------------------------------------------------------------

#: The HTTP methods of each path, and the operation each one is.
_COLLECTION_METHODS = {'get': 'list', 'post': 'create'}
_ITEM_METHODS = {'get': 'get', 'put': 'update', 'patch': 'update',
                 'delete': 'delete'}
_HTTP_METHODS = frozenset({'get', 'put', 'post', 'delete', 'options', 'head',
                           'patch', 'trace'})

#: A schema's (type, format) back to the contract type it was written for.
_SCALAR_BY_SCHEMA = {(schema['type'], schema.get('format')): scalar
                     for scalar, schema in TYPE_SCHEMAS.items()}

if TYPE_CHECKING:
    #: One operation a path serves: ``(method, path, operation object)``.
    _Served = tuple[str, str, Any]


def from_openapi(document: Any) -> ServiceSpec:
    """The :class:`~remote_framework.contract.ServiceSpec` a document describes.

    Exact for anything :func:`to_openapi` writes. Prose -- descriptions,
    summaries, operation ids, tags -- is not contract and is not read, so it
    can be edited by hand. Everything else has to follow the binding, and
    every place it does not is reported at once, as a
    :class:`~remote_framework.exceptions.ContractError`.
    """
    return _Reader(document).service()


def loads(text: str | bytes) -> ServiceSpec:
    """:func:`from_openapi` for JSON text."""
    return from_openapi(json.loads(text))


# Any: it stands in for a value of whatever type the call would return.
_INVALID: Any = object()
_UNSET_DEFAULT = object()


def _from_wire(field_type: object, value: Any) -> Any:
    """A default read back from its JSON form, or ``_INVALID``."""
    if value is None or field_type in (bool, int, float, str):
        return value     # FieldSpec checks the type, with the same message
    try:
        if field_type is decimal.Decimal and isinstance(value, str):
            return decimal.Decimal(value)
        if field_type is datetime.datetime:
            return datetime.datetime.fromisoformat(value)
        if field_type is datetime.date:
            return datetime.date.fromisoformat(value)
        if field_type is uuid.UUID:
            return uuid.UUID(value)
    except (TypeError, ValueError, decimal.InvalidOperation):
        pass
    return _INVALID


class _Reader:
    """One pass over a document, collecting every problem before giving up."""

    def __init__(self, document: Any) -> None:
        self.document: dict[str, Any] = document if isinstance(document, dict) else {}
        self.problems: list[str] = []
        info = self.document.get('info')
        info = info if isinstance(info, dict) else {}
        # As written: checked when the ServiceSpec is built from them.
        self.name: Any = info.get('title')
        self.version: Any = info.get('version')
        self.deprecated: Any = info.get('x-remote-deprecated')
        self.sunset: Any = info.get('x-remote-sunset')

    def service(self) -> ServiceSpec:
        self._refuse_other_rules()
        schemas = self._mapping(self.document.get('components', {}),
                                'components').get('schemas', {})
        schemas = self._mapping(schemas, 'components.schemas')
        paths = self._mapping(self.document.get('paths', {}), 'paths')

        self._message_schemas = {name: schema for name, schema in schemas.items()
                                 if isinstance(schema, dict)
                                 and schema.get('x-remote-message') is True}
        self._error_schemas = {name: schema for name, schema in schemas.items()
                               if isinstance(schema, dict) and 'x-remote-error' in schema}
        self._event_schemas = {name: schema for name, schema in schemas.items()
                               if isinstance(schema, dict) and 'x-remote-event' in schema}
        self._messages: dict[str, MessageSpec | None] = {}
        self._reading: list[str] = []
        for name in self._message_schemas:
            self._message(name, f'schema {name}')
        self._errors = {name: self._read_error(name, schema)
                        for name, schema in self._error_schemas.items()}
        events = [self._read_event(name, schema)
                  for name, schema in self._event_schemas.items()]
        declared = self._declared_resources(schemas)
        served = self._served_paths(declared, paths)
        resources = [self._resource(name, declared[name], served.get(name, {}),
                                    schemas)
                     for name in declared]

        if not self.problems:
            try:
                return ServiceSpec(name=self.name, version=self.version,
                                   resources=[r for r in resources if r],
                                   deprecated=self.deprecated, sunset=self.sunset,
                                   events=[event for event in events if event])
            except ContractError as error:
                self.problems += cast('tuple[str, ...]', error.problems)
        raise ContractError(f'OpenAPI document {self.name!r}', self.problems)

    # --- the document as a whole ---

    def _refuse_other_rules(self) -> None:
        subject = f'OpenAPI document {self.name!r}'
        version = self.document.get('openapi')
        if not (isinstance(version, str) and version.startswith('3.1.')):
            raise ContractError(subject, [
                f"it declares OpenAPI {version!r}; this reads 3.1, the version "
                f"`remote export` writes"])

        binding = self.document.get('x-remote-binding')
        if binding is None:
            raise ContractError(subject, [
                "it has no x-remote-binding, so it was not written under the "
                "rules `remote export` follows: resources at /<version>/"
                "<name>s/, one query parameter per lookup, a page for list. A "
                "contract read from it would describe a service the client "
                "cannot talk to. Only documents written under the binding can "
                "be imported for now"])
        if binding not in READABLE_BINDINGS:
            raise ContractError(subject, [
                f"it was written under binding {binding!r}, and this version "
                f"of the library reads bindings "
                f"{', '.join(map(str, READABLE_BINDINGS))}"])
        self.binding = binding

        # Every path is checked against the version. Without a usable one,
        # each path would be reported as misplaced, and the real problem
        # would be the last line of a long list.
        identity = _service_identity_problems(self.name, self.version)
        if identity:
            raise ContractError(subject, [f'info: {p}' for p in identity])

    def _mapping(self, value: Any, where: str) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        self.problems.append(f'{where}: expected an object')
        return {}

    def _declared_resources(self, schemas: dict[str, Any]) -> dict[str, Any]:
        """Resource name -> its schema. Generated schemas carry a dot."""
        return {name: schema for name, schema in schemas.items()
                if '.' not in name and name not in self._message_schemas
                and name not in self._error_schemas and name not in self._event_schemas}

    # --- messages -------------

    def _message(self, name: str, where: str) -> MessageSpec | None:
        """The :class:`MessageSpec` of the schema ``name``, or ``None`` after a problem."""
        if name in self._messages:
            return self._messages[name]
        if name in self._reading:
            self.problems.append(f"{where}: {' -> '.join(self._reading + [name])} holds "
                                 f"itself; a message cannot, since it travels whole")
            return None
        schema = self._message_schemas.get(name)
        if schema is None:
            self.problems.append(f"{where}: refers to {name!r}, which is not a schema "
                                 f"marked x-remote-message in this document")
            return None
        self._reading.append(name)
        try:
            spec = self._read_message(name, schema)
        finally:
            self._reading.pop()
        self._messages[name] = spec
        return spec

    def _read_message(self, name: str, schema: dict[str, Any]) -> MessageSpec | None:
        where = f'schema {name}'
        properties = self._mapping(schema.get('properties', {}), f'{where}.properties')
        defaults = {key: value['default'] for key, value in properties.items()
                    if isinstance(value, dict) and 'default' in value}
        fields = [self._field(where, key, value, None, {}, set(), set(), defaults)
                  for key, value in properties.items()]
        if None in fields:
            return None
        complete = cast('list[FieldSpec]', fields)
        try:
            spec = MessageSpec(name=name, fields=complete)
        except ContractError as error:
            self.problems += [f'{where}: {problem}' for problem in error.problems]
            return None
        if sorted(schema.get('required', [])) != sorted(f.name for f in complete if f.required):
            self.problems.append(f"{where}: its required fields are not the ones their "
                                 f"defaults and nullability imply")
        return spec

    # --- business errors ---

    def _read_error(self, name: str, schema: dict[str, Any]) -> ErrorSpec | None:
        where = f'schema {name}'
        parts = self._mapping(schema.get('properties', {}), f'{where}.properties')
        code = self._mapping(parts.get('code', {}), f'{where}.code').get('const')
        data = self._mapping(parts.get('data', {}), f'{where}.data')
        fields = self._structure(where, data, 'its data', 'every answer carries')
        if fields is None:
            return None
        try:
            return ErrorSpec(name=name, code=cast('str', code), status=schema['x-remote-error'],
                             fields=fields)
        except ContractError as error:
            self.problems += [f'{where}: {problem}' for problem in error.problems]
            return None

    def _structure(self, where: str, schema: dict[str, Any], what: str,
                   carried: str) -> list[FieldSpec] | None:
        """The fields of an error or an event, which always carry them all."""
        properties = self._mapping(schema.get('properties', {}), f'{where}.properties')
        defaults = {key: value['default'] for key, value in properties.items()
                    if isinstance(value, dict) and 'default' in value}
        fields = [self._field(where, key, value, None, {}, set(), set(), defaults)
                  for key, value in properties.items()]
        if None in fields:
            return None
        if sorted(schema.get('required', [])) != sorted(properties):
            self.problems.append(f'{where}: every property of {what} has to be required, '
                                 f'since {carried} them all')
        return cast('list[FieldSpec]', fields)

    # --- events ---

    def _read_event(self, name: str, schema: dict[str, Any]) -> EventSpec | None:
        where = f'schema {name}'
        fields = self._structure(where, schema, 'an event', 'every one says')
        if fields is None:
            return None
        if not schema['x-remote-event']:
            self.problems.append(f'{where}: x-remote-event is the type of the event')
            return None
        try:
            return EventSpec(name=name, type=schema['x-remote-event'], fields=fields,
                             deprecated=schema.get('x-remote-deprecated'))
        except ContractError as error:
            self.problems += [f'{where}: {problem}' for problem in error.problems]
            return None

    def _listed_errors(self, where: str, operation: dict[str, Any]) -> list[ErrorSpec]:
        """The errors ``x-remote-errors`` names, each a schema of this document."""
        listed = operation.get('x-remote-errors', [])
        if not isinstance(listed, list):
            self.problems.append(f'{where}: x-remote-errors is a list of schema names')
            return []
        self.problems += [
            f"{where}: x-remote-errors names {name!r}, which is not a schema marked "
            f"x-remote-error in this document"
            for name in listed if not (isinstance(name, str) and name in self._errors)]
        return [error for name in listed if isinstance(name, str)
                for error in [self._errors.get(name)] if error is not None]

    def _operation_errors(self, where: str, operations: dict[str, list[_Served]],
                          ) -> dict[str, list[ErrorSpec]] | None:
        """Operation -> its errors. PUT and PATCH are one operation and have to agree."""
        errors: dict[str, list[ErrorSpec]] = {}
        for operation, served in operations.items():
            lists = [self._listed_errors(f'{method.upper()} {path}', o)
                     for method, path, o in served if isinstance(o, dict)]
            if any(sorted(e.name for e in other) != sorted(e.name for e in lists[0])
                   for other in lists[1:]):
                self.problems.append(f'{where}: the methods of {operation} name different '
                                     f'x-remote-errors')
            elif lists and lists[0]:
                errors[operation] = lists[0]
        return errors or None

    def _held_message(self, where: str,
                      schema: dict[str, Any]) -> tuple[MessageSpec, bool, bool] | None:
        """``(message, nullable, many)`` when ``schema`` holds a message;
        ``None`` when it holds something else; ``_INVALID`` after a problem."""
        nullable = many = False
        options = schema.get('anyOf')
        if isinstance(options, list):
            refs = [o for o in options if isinstance(o, dict) and '$ref' in o]
            if len(options) == 2 and len(refs) == 1 and {'type': 'null'} in options:
                schema, nullable = refs[0], True
            else:
                return None
        if schema.get('type') in ('array', ['array', 'null']):
            items = schema.get('items')
            if not (isinstance(items, dict) and '$ref' in items):
                return None
            many, nullable = True, schema.get('type') == ['array', 'null']
            schema = items
        ref = schema.get('$ref')
        if not isinstance(ref, str):
            return None
        prefix = '#/components/schemas/'
        if not ref.startswith(prefix):
            self.problems.append(f"{where}: refers to {ref}; this reads references to "
                                 f"its own components only")
            return _INVALID
        message = self._message(ref[len(prefix):], where)
        return _INVALID if message is None else (message, nullable, many)

    def _served_paths(self, declared: dict[str, Any],
                      paths: dict[str, Any]) -> dict[str, dict[str, list[_Served]]]:
        """Resource name -> {operation: (method, path, operation object)}."""
        expected: dict[str, tuple[str, dict[str, str]]] = {}
        batches: set[str] = set()
        for name, schema in declared.items():
            pk = schema.get('x-remote-primary-key') if isinstance(schema, dict) else None
            at = _declared_path(name, schema)
            expected[_collection_path(self.version, at)] = (name, _COLLECTION_METHODS)
            if isinstance(schema, dict) and 'x-remote-batch' in schema:
                batches |= {f'{_collection_path(self.version, at)}{segment}/'
                            for segment in BATCH_SEGMENTS}
            if isinstance(pk, str):
                expected[_item_path(self.version, at, pk)] = (name, _ITEM_METHODS)

        for path, item in paths.items():
            # An action says it of its own batch.
            owner = self._action_path(declared, path)
            post = item.get('post') if isinstance(item, dict) else None
            if owner is not None and isinstance(post, dict) and 'x-remote-batch' in post:
                at = _declared_path(owner[0], declared[owner[0]])
                batches.add(f'{_collection_path(self.version, at)}_batch_{owner[1]}/')

        served: dict[str, dict[str, list[_Served]]] = {}
        self.actions: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
        for path, item in paths.items():
            if path in batches:
                continue        # x-remote-batch and the operations say it all
            owner = self._action_path(declared, path)
            if owner is not None:
                name, action_name = owner
                operation = self._mapping(item, f'path {path}').get('post')
                if not isinstance(operation, dict):
                    self.problems.append(f'path {path}: an action is a POST')
                    continue
                self.actions.setdefault(name, []).append((action_name, path, operation))
                continue
            if path not in expected:
                self.problems.append(
                    f"path {path}: not where binding {self.binding} serves "
                    f"any resource of this document. A resource is served at "
                    f"/<version>/<name, lower-cased>s/, or at its x-remote-path "
                    f"instead of the name, and at /{{primary key}}/ under it")
                continue
            name, methods = expected[path]
            for method, operation in self._mapping(item, f'path {path}').items():
                if method not in _HTTP_METHODS:
                    continue       # summary, description, parameters, servers
                if method not in methods:
                    self.problems.append(
                        f"{method.upper()} {path}: binding {self.binding} "
                        f"serves no operation there")
                    continue
                served.setdefault(name, {}).setdefault(
                    methods[method], []).append((method, path, operation))
        return served

    def _action_path(self, declared: dict[str, Any], path: str) -> tuple[str, str] | None:
        """``(resource, action)`` when ``path`` is an action's, else ``None``."""
        for name, schema in declared.items():
            pk = schema.get('x-remote-primary-key') if isinstance(schema, dict) else None
            if not isinstance(pk, str):
                continue
            # On the collection: a literal segment where an item has its key.
            at = _declared_path(name, schema)
            base = _collection_path(self.version, at)
            rest = path[len(base):] if path.startswith(base) else ''
            if rest.endswith('/') and rest.count('/') == 1 and rest != '/' \
                    and '{' not in rest:
                return name, rest[:-1]
            base = _item_path(self.version, at, pk)
            rest = path[len(base):] if path.startswith(base) else ''
            if rest.endswith('/') and rest.count('/') == 1 and rest != '/':
                return name, rest[:-1]
        return None

    def _read_actions(self, name: str, schemas: dict[str, Any]) -> list[ActionSpec]:
        actions: list[ActionSpec] = []
        for action_name, path, operation in self.actions.get(name, []):
            where = f'POST {path}'
            responses = self._mapping(operation.get('responses', {}), where)
            returns: str | MessageSpec = 'record' if '200' in responses else 'nothing'
            answer = (((responses.get('200') or {}).get('content') or {})
                      .get('application/json') or {}).get('schema') or {}
            if isinstance(answer, dict) and answer.get('$ref', '').rsplit('/', 1)[-1] \
                    in self._message_schemas:
                message = self._message(answer['$ref'].rsplit('/', 1)[-1], where)
                if message is None:
                    continue
                returns = message
            body = (operation.get('requestBody') or {}).get('content', {}) \
                .get('application/json', {}).get('schema', {})
            params: list[FieldSpec] = []
            if body:
                schema = self._mapping(schemas.get(f'{name}.{action_name}', {}), where)
                required = schema.get('required', [])
                for param_name, value in self._mapping(
                        schema.get('properties', {}), where).items():
                    default = value.get('default', _UNSET_DEFAULT) if isinstance(
                        value, dict) else _UNSET_DEFAULT
                    field = self._field(where, param_name, value, None, {}, set(), set(),
                                        {} if default is _UNSET_DEFAULT
                                        else {param_name: default})
                    if field is not None:
                        params.append(field)
                if sorted(required) != sorted(p.name for p in params if p.required):
                    self.problems.append(f'{where}: its required parameters are not '
                                         f'the ones their defaults and nullability imply')
            try:
                actions.append(ActionSpec(
                    name=action_name, params=params, returns=returns,
                    idempotent=operation.get('x-remote-idempotent') is True,
                    callers=operation.get('x-remote-callers'),
                    batch=operation.get('x-remote-batch'),
                    errors=self._listed_errors(where, operation),
                    # The path says it: a key in it, or none.
                    on='record' if '{' in path else 'collection'))
            except ContractError as error:
                self.problems += [f'{where}: {p}' for p in error.problems]
        return actions

    # --- one resource ---

    def _resource(self, name: str, schema: Any, operations: dict[str, list[_Served]],
                  schemas: dict[str, Any]) -> ResourceSpec | None:
        where = f'schema {name}'
        schema = self._mapping(schema, where)
        properties = self._mapping(schema.get('properties', {}),
                                   f'{where}.properties')
        pk = schema.get('x-remote-primary-key')
        if not (isinstance(pk, str) and pk in properties):
            self.problems.append(
                f"{where}: x-remote-primary-key has to name one of its "
                f"properties, and names {pk!r}")
        required = schema.get('required', [])
        answered = {key for key, value in properties.items()
                    if not (isinstance(value, dict) and value.get('writeOnly') is True)}
        if not isinstance(required, list) or set(required) != answered:
            self.problems.append(
                f"{where}: every property has to be required but a writeOnly one, "
                f"since every declared field is in every answer but a write-only one")

        update = operations.get('update', [])
        if len(update) == 1:
            method, path, _ = update[0]
            self.problems.append(
                f"{method.upper()} {path}: update is both PUT and PATCH, and "
                f"this has only one of them")
        if not operations:
            self.problems.append(
                f"{where}: no path serves it, and a resource has at least one "
                f"operation")

        lookups, searchable, orderable = self._capabilities(
            name, properties, operations.get('list', []))

        defaults = self._defaults(name, schemas)
        fields: list[FieldSpec] = []
        for field_name, value_schema in properties.items():
            field = self._field(where, field_name, value_schema, pk, lookups,
                                searchable, orderable, defaults)
            if field is not None:
                fields.append(field)

        if len(fields) != len(properties) or not operations:
            return None
        page_size, max_page_size = self._page_sizes(operations.get('list', []))
        try:
            resource = ResourceSpec(name=name, fields=fields,
                                    operations=list(operations),
                                    page_size=page_size,
                                    max_page_size=max_page_size,
                                    path=_declared_path(name, schema),
                                    batch=schema.get('x-remote-batch'),
                                    cache=schema.get('x-remote-cache'),
                                    actions=self._read_actions(name, schemas),
                                    callers=self._callers(where, operations),
                                    errors=self._operation_errors(where, operations))
        except ContractError as error:
            self.problems += [f'{where}: {problem}' for problem in error.problems]
            return None
        if self.binding >= 2:
            self._check_write_schemas(resource, schemas)
        return resource

    def _callers(self, where: str,
                 operations: dict[str, list[_Served]]) -> dict[str, list[str]] | None:
        """Operation -> its ``x-remote-callers``, for the operations that have it.

        PUT and PATCH are one operation, update: they have to agree, or one of
        them would be open to callers the other refuses.
        """
        callers: dict[str, list[str]] = {}
        for operation, served in operations.items():
            lists = {tuple(sorted(cast('list[str]', o.get('x-remote-callers'))))
                     if isinstance(o.get('x-remote-callers'), list) else None
                     for _method, _path, o in served if isinstance(o, dict)}
            if len(lists) > 1:
                self.problems.append(f'{where}: the methods of {operation} name different '
                                     f'x-remote-callers')
                continue
            names = lists.pop() if lists else None
            if names is not None:
                callers[operation] = list(names)
        return callers or None

    def _page_sizes(self, listings: list[_Served]) -> tuple[Any, Any]:
        """``(page_size, max_page_size)`` from the ``limit`` parameter of list.

        Binding 1 wrote neither, and meant "every row" without a limit; read
        back, such a resource gets the contract's defaults.
        """
        for _method, _path, operation in listings:
            for parameter in (operation.get('parameters', [])
                              if isinstance(operation, dict) else []):
                if isinstance(parameter, dict) and parameter.get('name') == 'limit':
                    schema = parameter.get('schema', {})
                    if isinstance(schema, dict):
                        return (schema.get('default', DEFAULT_PAGE_SIZE),
                                schema.get('maximum', DEFAULT_MAX_PAGE_SIZE))
        return DEFAULT_PAGE_SIZE, DEFAULT_MAX_PAGE_SIZE

    def _defaults(self, name: str, schemas: dict[str, Any]) -> dict[str, Any]:
        """Field name -> its ``default`` as written, from the create or put body."""
        defaults: dict[str, Any] = {}
        if self.binding < 2:
            return defaults    # binding 1 had no defaults
        for body in ('Write', 'Create'):    # Create wins: it is the one that applies
            schema = schemas.get(f'{name}.{body}')
            properties = schema.get('properties', {}) if isinstance(schema, dict) else {}
            for field_name, value in properties.items():
                if isinstance(value, dict) and 'default' in value:
                    defaults[field_name] = value['default']
        return defaults

    def _check_write_schemas(self, resource: ResourceSpec, schemas: dict[str, Any]) -> None:
        """The write bodies have to be the ones this resource implies.

        They are derived from the fields, so a document whose ``required``
        list disagrees with them was edited by hand, or written under other
        rules. Reading it anyway would produce a contract that requires
        something other than what the document told its other readers.
        """
        expected = {key: value for key, value in _resource_schemas(resource).items()
                    if key.rsplit('.', 1)[-1] in ('Create', 'Write', 'Patch')}
        for key, schema in expected.items():
            written = schemas.get(key)
            if not isinstance(written, dict):
                self.problems.append(
                    f"schema {key}: missing, and binding {self.binding} writes "
                    f"it for every resource that allows that write")
                continue
            for part in ('properties', 'required'):
                if written.get(part, [] if part == 'required' else {}) != \
                        schema.get(part, [] if part == 'required' else {}):
                    self.problems.append(
                        f"schema {key}: its {part} are not the ones the fields "
                        f"imply (read_only, default, nullability). Export the "
                        f"contract again instead of editing the document")

    def _field(self, where: str, name: str, schema: Any, pk: object,
               lookups: dict[str, set[str]], searchable: set[str], orderable: set[str],
               defaults: dict[str, Any]) -> FieldSpec | None:
        schema = self._mapping(schema, f'{where}.{name}')
        held = self._held_message(f'{where}.{name}', schema)
        if held is _INVALID:
            return None
        if held is not None:
            message, nullable, many = held
            default: Any = NO_DEFAULT
            if name in defaults:
                default = () if defaults[name] == [] else defaults[name]
            try:
                return FieldSpec(
                    name=name, type=message, nullable=nullable, many=many,
                    read_only=(schema.get('readOnly') is True if self.binding >= 2 else None),
                    write_only=schema.get('writeOnly') is True,
                    default=default, deprecated=schema.get('x-remote-deprecated'),
                    min_items=schema.get('minItems') if many else None,
                    max_items=schema.get('maxItems') if many else None)
            except ContractError as error:
                self.problems += [f'{where}: {problem}' for problem in error.problems]
                return None
        written = schema.get('type')
        nullable = isinstance(written, list) and 'null' in written
        if nullable:
            others = [t for t in written if t != 'null']
            written = others[0] if len(others) == 1 else None
        many = written == 'array'
        item = self._mapping(schema.get('items', {}), f'{where}.{name}.items') \
            if many else schema
        if many:
            written = item.get('type')
        choices = tuple(value for value in item.get('enum', ()) if value is not None)
        field_type = _SCALAR_BY_SCHEMA.get((written, item.get('format')))
        if field_type is None:
            self.problems.append(
                f"{where}.{name}: type {schema.get('type')!r} with format "
                f"{schema.get('format')!r} is not one a contract carries")
            return None
        # Binding 1 had no readOnly: what it meant is what the contract's
        # default now says, read-only for the primary key and nothing else.
        read_only = (schema.get('readOnly') is True if self.binding >= 2
                     else None)
        default = NO_DEFAULT
        if name in defaults:
            written_default = defaults[name]
            if many and isinstance(written_default, list):
                default = tuple(_from_wire(field_type, value) for value in written_default)
                if _INVALID in default:
                    default = _INVALID
            else:
                default = _from_wire(field_type, written_default)
            if default is _INVALID:
                self.problems.append(
                    f"{where}.{name}: its default {defaults[name]!r} is not a "
                    f"{field_type.__name__} in the field's wire form")
                return None
        bounds = self._bounds(f'{where}.{name}', field_type, item)
        initial: Any = NO_DEFAULT
        if 'x-remote-initial' in schema:
            written = schema['x-remote-initial']
            if many and isinstance(written, list):
                initial = tuple(_from_wire(field_type, value) for value in written)
                if _INVALID in initial:
                    initial = _INVALID
            else:
                initial = _from_wire(field_type, written)
            if initial is _INVALID:
                self.problems.append(
                    f"{where}.{name}: its x-remote-initial {written!r} is not a "
                    f"{field_type.__name__} in the field's wire form")
                return None
        if bounds is None:
            return None
        try:
            return FieldSpec(
                name=name, type=field_type, nullable=nullable, pk=name == pk,
                lookups=sorted(lookups.get(name, ())),
                searchable=name in searchable, orderable=name in orderable,
                max_length=item.get('maxLength'), read_only=read_only,
                default=default, choices=choices, many=many,
                ref=item.get('x-remote-ref'), deprecated=schema.get('x-remote-deprecated'),
                min_length=item.get('minLength'), pattern=item.get('pattern'),
                initial=initial, write_only=schema.get('writeOnly') is True,
                min_items=schema.get('minItems') if many else None,
                max_items=schema.get('maxItems') if many else None, **bounds)
        except ContractError as error:
            self.problems += [f'{where}: {problem}' for problem in error.problems]
            return None

    def _bounds(self, where: str, field_type: type,
                item: dict[str, Any]) -> dict[str, Any] | None:
        """``ge``/``gt``/``le``/``lt`` from a value's schema, or ``None`` after a problem.

        A bound written in the other form -- ``minimum`` on a Decimal, which
        travels as a string, or ``x-remote-ge`` on an integer -- is refused,
        not dropped: dropping it would loosen the contract without a word.
        """
        exact = field_type is decimal.Decimal
        bounds: dict[str, Any] = {}
        for option, keyword in _BOUND_KEYWORDS.items():
            mine, other = ((f'x-remote-{option}', keyword) if exact
                           else (keyword, f'x-remote-{option}'))
            if other in item:
                self.problems.append(
                    f"{where}: {other} does not apply to {field_type.__name__}; "
                    f"its bound is written {mine}")
                return None
            if mine not in item:
                continue
            bound = item[mine]
            if exact:
                bound = _from_wire(decimal.Decimal, bound) if isinstance(bound, str) else _INVALID
                if bound is _INVALID:
                    self.problems.append(f"{where}: {mine} is a decimal number, as text")
                    return None
            bounds[option] = bound
        return bounds

    def _capabilities(self, resource: str, properties: dict[str, Any], listings: list[_Served],
                      ) -> tuple[dict[str, set[str]], set[str], set[str]]:
        """Lookups, searchable and orderable fields, read from list's parameters."""
        included: dict[str, set[str]] = {}
        excluded: dict[str, set[str]] = {}
        searchable: set[str] = set()
        orderable: set[str] = set()
        for _method, path, operation in listings:
            operation = self._mapping(operation, f'GET {path}')
            for parameter in operation.get('parameters', []):
                parameter = self._mapping(parameter, f'GET {path} parameter')
                name = parameter.get('name')
                where = f"GET {path} parameter {name!r}"
                if parameter.get('in') != 'query':
                    continue
                if not isinstance(name, str) or not name:
                    # Read on, it would fail as an AttributeError on the name.
                    self.problems.append(
                        f"GET {path}: a query parameter has no name, and OpenAPI "
                        f"requires one; nothing can be filtered by it")
                    continue
                if name in ('limit', 'offset', 'cursor'):
                    continue
                if name == 'ordering':
                    orderable |= self._ordering(where, parameter, properties)
                elif name == 'search':
                    searchable |= self._search(where, parameter, properties)
                else:
                    self._filter(where, name, parameter, properties,
                                 excluded if name.startswith(EXCLUDE_PREFIX) else included)

        for field in sorted(set(included) | set(excluded)):
            if included.get(field, set()) != excluded.get(field, set()):
                self.problems.append(
                    f"{resource}.{field}: its filters and their exclude__ twins "
                    f"differ; the whitelist governs both, so each lookup has "
                    f"both or neither")
        return included, searchable, orderable

    def _filter(self, where: str, name: str, parameter: dict[str, Any],
                properties: dict[str, Any], into: dict[str, set[str]]) -> None:
        path = name[len(EXCLUDE_PREFIX):] if name.startswith(EXCLUDE_PREFIX) else name
        field: str | None
        if path in properties:
            field, lookup = path, 'exact'
        else:
            field, _, lookup = path.rpartition('__')
            # `exact` travels as the bare field name, never as `x__exact`.
            if lookup == 'exact':
                field = None
        if field not in properties or lookup not in LOOKUPS:
            self.problems.append(
                f"{where}: names no field and lookup of this resource")
            return
        if lookup == 'in' and not (parameter.get('style') == 'form'
                                   and parameter.get('explode') is False):
            self.problems.append(
                f"{where}: 'in' has to be one comma-separated parameter "
                f"(style: form, explode: false). The server reads repeated "
                f"keys as the last value alone")
            return
        into.setdefault(field, set()).add(lookup)

    def _ordering(self, where: str, parameter: dict[str, Any],
                  properties: dict[str, Any]) -> set[str]:
        items = self._mapping(parameter.get('schema', {}), where).get('items', {})
        choices = self._mapping(items, where).get('enum', [])
        fields = {choice.lstrip('-') for choice in choices}
        unknown = sorted(fields - set(properties))
        if unknown:
            self.problems.append(f"{where}: orders by {', '.join(unknown)}, "
                                 f"which this resource does not have")
        one_way = sorted(f for f in fields
                         if f not in choices or f'-{f}' not in choices)
        if one_way:
            self.problems.append(
                f"{where}: {', '.join(one_way)} can be ordered one way only; "
                f"a field is orderable both ways or not at all")
        return fields & set(properties)

    def _search(self, where: str, parameter: dict[str, Any],
                properties: dict[str, Any]) -> set[str]:
        fields = parameter.get('x-remote-search-fields')
        if not isinstance(fields, list):
            self.problems.append(
                f"{where}: x-remote-search-fields has to list the fields the "
                f"search covers; the parameter alone does not say")
            return set()
        unknown = sorted(set(fields) - set(properties))
        if unknown:
            self.problems.append(f"{where}: searches {', '.join(unknown)}, "
                                 f"which this resource does not have")
        return set(fields) & set(properties)
