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

:func:`from_openapi` reads such a document back into the contract it
describes, exactly: ``from_openapi(to_openapi(spec)) == spec``. It reads only
documents written under this binding. One that follows other rules would
become a contract the client could not talk to, so it is refused, saying
which rule it breaks.
"""

import datetime
import decimal
import json
import uuid

from .contract import (
    LOOKUPS,
    FieldSpec,
    ResourceSpec,
    ServiceSpec,
    _service_identity_problems,
)
from .exceptions import ContractError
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
    return _collection_path(service.version, resource.name)


def item_path(service, resource):
    """Where one record of a resource is served."""
    return _item_path(service.version, resource.name, resource.pk.name)


def _collection_path(version, resource_name):
    return f'/{version}/{resource_name.lower()}s/'


def _item_path(version, resource_name, pk_name):
    return f'{_collection_path(version, resource_name)}{{{pk_name}}}/'


def filter_parameters(resource):
    """Every filter parameter of ``list``: name -> ``(field, lookup, negated)``.

    The one list both ends use: the export declares exactly these, and the
    generated server accepts exactly these. ``exact`` is the bare field name;
    each lookup has an ``exclude__`` twin, since the whitelist governs both.
    """
    parameters = {}
    for field in resource.fields:
        for negated in (False, True):
            for lookup in field.lookups:
                name = field.name if lookup == 'exact' else f'{field.name}__{lookup}'
                if negated:
                    name = EXCLUDE_PREFIX + name
                parameters[name] = (field, lookup, negated)
    return parameters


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
            # Also implied by the item path, but a resource offering neither
            # get, update nor delete has no item path, and its identity would
            # otherwise not survive an export and import.
            'x-remote-primary-key': resource.pk.name,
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

    for name, (field, lookup, negated) in filter_parameters(resource).items():
        parameters.append(_filter_parameter(name, field, lookup, negated))
    return parameters


def _filter_parameter(name, field, lookup, negated):
    verb = 'Leaves out records' if negated else 'Records'
    description = f'{verb} whose {field.name} {_LOOKUP_DESCRIPTIONS[lookup]}.'
    if lookup == 'isnull':
        return _query(name, {'type': 'boolean'}, description)
    if lookup == 'in':
        # Comma-separated, never a repeated key: the server keeps only the
        # last of those.
        return _query(name,
                      {'type': 'array', 'minItems': 1,
                       'items': _value_schema(field, nullable=False)},
                      description, style='form', explode=False)
    return _query(name, _value_schema(field, nullable=False), description)


def _query(name, schema, description, **serialization):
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


def from_openapi(document):
    """The :class:`~remote_framework.contract.ServiceSpec` a document describes.

    Exact for anything :func:`to_openapi` writes. Prose -- descriptions,
    summaries, operation ids, tags -- is not contract and is not read, so it
    can be edited by hand. Everything else has to follow the binding, and
    every place it does not is reported at once, as a
    :class:`~remote_framework.exceptions.ContractError`.
    """
    return _Reader(document).service()


def loads(text):
    """:func:`from_openapi` for JSON text."""
    return from_openapi(json.loads(text))


class _Reader:
    """One pass over a document, collecting every problem before giving up."""

    def __init__(self, document):
        self.document = document if isinstance(document, dict) else {}
        self.problems = []
        info = self.document.get('info')
        info = info if isinstance(info, dict) else {}
        self.name = info.get('title')
        self.version = info.get('version')

    def service(self):
        self._refuse_other_rules()
        schemas = self._mapping(self.document.get('components', {}),
                                'components').get('schemas', {})
        schemas = self._mapping(schemas, 'components.schemas')
        paths = self._mapping(self.document.get('paths', {}), 'paths')

        declared = self._declared_resources(schemas)
        served = self._served_paths(declared, paths)
        resources = [self._resource(name, declared[name], served.get(name, {}))
                     for name in declared]

        if not self.problems:
            try:
                return ServiceSpec(name=self.name, version=self.version,
                                   resources=[r for r in resources if r])
            except ContractError as error:
                self.problems += error.problems
        raise ContractError(f'OpenAPI document {self.name!r}', self.problems)

    # --- the document as a whole ---

    def _refuse_other_rules(self):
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
        if binding != BINDING_VERSION:
            raise ContractError(subject, [
                f"it was written under binding {binding!r}, and this version "
                f"of the library reads binding {BINDING_VERSION}"])

        # Every path is checked against the version. Without a usable one,
        # each path would be reported as misplaced, and the real problem
        # would be the last line of a long list.
        identity = _service_identity_problems(self.name, self.version)
        if identity:
            raise ContractError(subject, [f'info: {p}' for p in identity])

    def _mapping(self, value, where):
        if isinstance(value, dict):
            return value
        self.problems.append(f'{where}: expected an object')
        return {}

    def _declared_resources(self, schemas):
        """Resource name -> its schema. Generated schemas carry a dot."""
        return {name: schema for name, schema in schemas.items()
                if '.' not in name}

    def _served_paths(self, declared, paths):
        """Resource name -> {operation: (method, path, operation object)}."""
        expected = {}
        for name, schema in declared.items():
            pk = schema.get('x-remote-primary-key') if isinstance(schema, dict) else None
            expected[_collection_path(self.version, name)] = (name, _COLLECTION_METHODS)
            if isinstance(pk, str):
                expected[_item_path(self.version, name, pk)] = (name, _ITEM_METHODS)

        served = {}
        for path, item in paths.items():
            if path not in expected:
                self.problems.append(
                    f"path {path}: not where binding {BINDING_VERSION} serves "
                    f"any resource of this document. A resource is served at "
                    f"/<version>/<name, lower-cased>s/ and at /{{primary key}}/ "
                    f"under it")
                continue
            name, methods = expected[path]
            for method, operation in self._mapping(item, f'path {path}').items():
                if method not in _HTTP_METHODS:
                    continue       # summary, description, parameters, servers
                if method not in methods:
                    self.problems.append(
                        f"{method.upper()} {path}: binding {BINDING_VERSION} "
                        f"serves no operation there")
                    continue
                served.setdefault(name, {}).setdefault(
                    methods[method], []).append((method, path, operation))
        return served

    # --- one resource ---

    def _resource(self, name, schema, operations):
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
        if not isinstance(required, list) or set(required) != set(properties):
            self.problems.append(
                f"{where}: every property has to be required, since every "
                f"declared field is in every answer")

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

        fields = []
        for field_name, value_schema in properties.items():
            field = self._field(where, field_name, value_schema, pk, lookups,
                                searchable, orderable)
            if field is not None:
                fields.append(field)

        if len(fields) != len(properties) or not operations:
            return None
        try:
            return ResourceSpec(name=name, fields=fields,
                                operations=list(operations))
        except ContractError as error:
            self.problems += [f'{where}: {problem}' for problem in error.problems]
            return None

    def _field(self, where, name, schema, pk, lookups, searchable, orderable):
        schema = self._mapping(schema, f'{where}.{name}')
        written = schema.get('type')
        nullable = isinstance(written, list) and 'null' in written
        if nullable:
            others = [t for t in written if t != 'null']
            written = others[0] if len(others) == 1 else None
        field_type = _SCALAR_BY_SCHEMA.get((written, schema.get('format')))
        if field_type is None:
            self.problems.append(
                f"{where}.{name}: type {schema.get('type')!r} with format "
                f"{schema.get('format')!r} is not one a contract carries")
            return None
        try:
            return FieldSpec(
                name=name, type=field_type, nullable=nullable, pk=name == pk,
                lookups=sorted(lookups.get(name, ())),
                searchable=name in searchable, orderable=name in orderable,
                max_length=schema.get('maxLength'))
        except ContractError as error:
            self.problems += [f'{where}: {problem}' for problem in error.problems]
            return None

    def _capabilities(self, resource, properties, listings):
        """Lookups, searchable and orderable fields, read from list's parameters."""
        included, excluded = {}, {}
        searchable, orderable = set(), set()
        for _method, path, operation in listings:
            operation = self._mapping(operation, f'GET {path}')
            for parameter in operation.get('parameters', []):
                where = f"GET {path} parameter {parameter.get('name')!r}"
                if not isinstance(parameter, dict) or parameter.get('in') != 'query':
                    continue
                name = parameter.get('name')
                if name in ('limit', 'offset'):
                    continue
                if name == 'ordering':
                    orderable |= self._ordering(where, parameter, properties)
                elif name == 'search':
                    searchable |= self._search(where, parameter, properties)
                else:
                    self._filter(where, name, parameter, properties,
                                 excluded if name.startswith(EXCLUDE_PREFIX)
                                 else included)

        for field in sorted(set(included) | set(excluded)):
            if included.get(field, set()) != excluded.get(field, set()):
                self.problems.append(
                    f"{resource}.{field}: its filters and their exclude__ twins "
                    f"differ; the whitelist governs both, so each lookup has "
                    f"both or neither")
        return included, searchable, orderable

    def _filter(self, where, name, parameter, properties, into):
        path = name[len(EXCLUDE_PREFIX):] if name.startswith(EXCLUDE_PREFIX) else name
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

    def _ordering(self, where, parameter, properties):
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

    def _search(self, where, parameter, properties):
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
