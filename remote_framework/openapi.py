"""A contract as an OpenAPI 3.1 document: the REST binding, written down.

A contract says what a service offers. This module says how that travels over
HTTP, and writes it in the form other tools read: code generators, gateways,
API catalogues, a reviewer looking at a diff. It is also the specification a
server generated from the contract will have to meet, so each rule here is one
the server, the client and the fakes share. The reasons behind them are in
``.context/decisions/ADR-005-openapi.md``.

- Paths are ``/v1/productos/`` and ``/v1/productos/{id}/``: the major version,
  then the resource name lower-cased with an ``s``, as ``RemoteModel`` already
  derives an endpoint.
- ``list`` is a GET on the collection and always answers a page:
  ``{count, next, previous, results}``. ``create`` is a POST there; ``get``,
  ``update`` (PUT and PATCH) and ``delete`` act on the item.
- Each allowed lookup is one query parameter: the bare field name for
  ``exact``, ``precio__lt`` for the rest, and the same with ``exclude__`` in
  front to negate it. A sequence travels comma-separated, as
  :mod:`remote_framework.querystring` sends it.
- A ``Decimal`` is a string, a ``datetime`` is RFC 3339 with its offset, and a
  nullable field is ``[type, "null"]``.

The same contract always produces the same document, byte for byte, so the
exported file can be committed and its diff read.
"""

import datetime
import decimal
import json
import uuid

from .querystring import EXCLUDE_PREFIX

OPENAPI_VERSION = '3.1.0'

#: Which set of the rules above a document follows. Importing a document
#: needs to know, the day a rule changes, which one it was written under.
BINDING_VERSION = 1

#: How each contract type is written. A Decimal is a string: as a JSON number
#: it becomes a float in most parsers and loses digits past the 17th, which is
#: exactly what the client's own encoder used to do.
TYPE_SCHEMAS = {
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


def collection_path(service, resource):
    """Where a resource's collection is served."""
    return f'/{service.version}/{resource.name.lower()}s/'


def item_path(service, resource):
    """Where one record of a resource is served."""
    return f'{collection_path(service, resource)}{{{resource.pk.name}}}/'


def to_openapi(service):
    """The OpenAPI 3.1 document for a :class:`~remote_framework.contract.ServiceSpec`.

    A plain dict of JSON-compatible values, in a fixed order.
    """
    paths = {}
    schemas = {}
    for resource in service.resources:
        schemas.update(_resource_schemas(resource))
        paths.update(_resource_paths(service, resource))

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
        'info': {'title': service.name, 'version': service.version},
        'x-remote-binding': BINDING_VERSION,
        'tags': [{'name': resource.name} for resource in service.resources],
        'paths': paths,
        'components': {'schemas': schemas},
    }


def dumps(service):
    """:func:`to_openapi` as JSON text, ending in a newline, stable to the byte."""
    return json.dumps(to_openapi(service), indent=2, ensure_ascii=False) + '\n'


# --- SCHEMAS ----------------------------------------------------------------


def _value_schema(field, nullable=None):
    """The schema of a field's value; ``nullable`` overrides the field's own."""
    if nullable is None:
        nullable = field.nullable
    schema = dict(TYPE_SCHEMAS[field.type])
    if field.max_length is not None:
        schema['maxLength'] = field.max_length
    if nullable:
        schema['type'] = [schema['type'], 'null']
    return schema


def _ref(name):
    return {'$ref': f'#/components/schemas/{name}'}


def _resource_schemas(resource):
    properties = {field.name: _value_schema(field) for field in resource.fields}
    schemas = {
        resource.name: {
            'type': 'object',
            'properties': properties,
            # Every declared field is in every answer; a nullable one may be
            # null, not absent. Extra properties are allowed on purpose: a
            # field added to the contract is a compatible change only if an
            # old client does not reject the answer that carries it.
            'required': [field.name for field in resource.fields],
        },
        f'{resource.name}.Page': {
            'type': 'object',
            'properties': {
                'count': {'type': 'integer', 'minimum': 0},
                'next': {'type': ['string', 'null'], 'format': 'uri'},
                'previous': {'type': ['string', 'null'], 'format': 'uri'},
                'results': {'type': 'array', 'items': _ref(resource.name)},
            },
            'required': ['count', 'results'],
        },
    }
    if any(op in resource.operations for op in _WRITE_OPERATIONS):
        schemas[f'{resource.name}.Write'] = {
            'type': 'object',
            'properties': dict(properties),
            # Nothing is required: which fields a write must carry -- and
            # whether the primary key is the client's or the server's to set
            # -- is not part of the contract yet.
            'description': f'The fields a write to {resource.name} may carry.',
        }
    return schemas


# --- PATHS ------------------------------------------------------------------


def _resource_paths(service, resource):
    ops = resource.operations
    collection = {}
    if 'list' in ops:
        collection['get'] = _list_operation(resource)
    if 'create' in ops:
        collection['post'] = _write_operation(
            resource, 'create', f'Create a {resource.name}.', status='201')

    item = {}
    if 'get' in ops:
        item['get'] = _operation(
            resource, 'get', f'Fetch one {resource.name}.',
            {'200': _json_response(f'The {resource.name}.', _ref(resource.name)),
             '404': _not_found(resource)})
    if 'update' in ops:
        item['put'] = _write_operation(
            resource, 'update', f'Replace a {resource.name}.', missing=True)
        item['patch'] = _write_operation(
            resource, 'partial_update', f'Change some fields of a {resource.name}.',
            missing=True)
    if 'delete' in ops:
        item['delete'] = _operation(
            resource, 'delete', f'Delete a {resource.name}.',
            {'204': {'description': 'Deleted.'}, '404': _not_found(resource)})

    paths = {}
    if collection:
        paths[collection_path(service, resource)] = collection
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


def _operation(resource, action, summary, responses, **extra):
    return {
        'operationId': f'{resource.name}_{action}',
        'summary': summary,
        'tags': [resource.name],
        **extra,
        'responses': responses,
    }


def _json_response(description, schema):
    return {'description': description,
            'content': {'application/json': {'schema': schema}}}


def _not_found(resource):
    return _json_response(f'No {resource.name} has that {resource.pk.name}.',
                          _ref(ERROR_SCHEMA))


def _write_operation(resource, action, summary, status='200', missing=False):
    responses = {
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
            'schema': _ref(f'{resource.name}.Write')}},
    })


def _list_operation(resource):
    return _operation(
        resource, 'list', f'List {resource.name} records.',
        {'200': _json_response(f'A page of {resource.name} records.',
                               _ref(f'{resource.name}.Page'))},
        parameters=_list_parameters(resource))


def _list_parameters(resource):
    parameters = [
        _query('limit', {'type': 'integer', 'minimum': 0},
               'How many records to return. 0 returns the count alone.'),
        _query('offset', {'type': 'integer', 'minimum': 0},
               'How many records to skip.'),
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

    for field in resource.fields:
        for prefix, verb in (('', 'Records'), (EXCLUDE_PREFIX, 'Leaves out records')):
            for lookup in field.lookups:
                parameters.append(_filter_parameter(field, lookup, prefix, verb))
    return parameters


def _filter_parameter(field, lookup, prefix, verb):
    name = field.name if lookup == 'exact' else f'{field.name}__{lookup}'
    description = f'{verb} whose {field.name} {_LOOKUP_DESCRIPTIONS[lookup]}.'
    if lookup == 'isnull':
        return _query(prefix + name, {'type': 'boolean'}, description)
    if lookup == 'in':
        # Comma-separated, never a repeated key: the server keeps only the
        # last of those.
        return _query(prefix + name,
                      {'type': 'array', 'minItems': 1,
                       'items': _value_schema(field, nullable=False)},
                      description, style='form', explode=False)
    return _query(prefix + name, _value_schema(field, nullable=False),
                  description)


def _query(name, schema, description, **serialization):
    return {'name': name, 'in': 'query', 'required': False,
            'description': description, 'schema': schema, **serialization}
