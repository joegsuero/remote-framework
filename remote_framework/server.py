"""A DRF server generated from a contract: the binding, served.

::

    from remote_framework.server import serve

    urlpatterns = [
        path('api/', include(serve(Catalogo, Producto=Producto.objects.all()))),
    ]

Each resource is served where the binding puts it (``v1/productos/`` and
``v1/productos/<id>/``, ADR-005), with the operations the contract declares
and none other: anything else is a 405. What this adds over
``RemoteFrameworkMixin``:

- **Only the declared filters, lookup by lookup.** Anything else in the query
  string is a 400 that names what can be used. The mixin ignores an unknown
  parameter, which is how a filter nobody applied looks exactly like an empty
  result. dj-url-filter is not used at all.
- **Every answer to ``list`` is a page**, ``{count, next, previous,
  results}``; without a ``limit`` it holds every row.
- **Output validation.** Every record is checked against the contract before
  it leaves. One that breaks it -- a column longer than the contract says, a
  NULL the contract says never happens -- is a 500 and a log line naming the
  resource, the record and the field (never the value), rather than an answer
  that makes a client misread data. A security control fails loudly or not at
  all, and so does a contract.

What a write requires comes from the model, since the contract does not say
yet: an ``AutoField`` is read-only, a field without a default is required.
Decimal precision comes from the model field too.

``serve()`` checks everything it can when it is called, not on the first
request: every resource has a queryset, and every field is a model field of a
compatible type whose NULLs and lengths the contract can honour. Every problem
is reported at once, as ``ImproperlyConfigured``.

Needs the ``server`` extra (Django REST framework).
"""

import datetime
import decimal
import logging
import uuid

try:
    from django.conf import settings
    from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
    from django.db.models import Q
    from django.urls import path
    from django.utils.dateparse import parse_date, parse_datetime
    from rest_framework import mixins, serializers, viewsets
    from rest_framework.exceptions import APIException, ValidationError
    from rest_framework.fields import empty
    from rest_framework.filters import BaseFilterBackend
    from rest_framework.parsers import JSONParser
    from rest_framework.renderers import JSONRenderer
    from rest_framework.response import Response
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.server serves contracts with Django and Django REST "
        "framework, and one of them is not installed. Install the server extra: "
        "pip install 'django-remote-framework[server]'") from error

from .contract import _TYPE_NAMES, ServiceSpec, contract_of
from .mixins import RemoteLimitOffsetPagination
from .openapi import collection_path, filter_parameters
from .querystring import SEQUENCE_SEPARATOR
from .wire import record_problems

logger = logging.getLogger('remote_framework.server')

#: The contract type each Django field holds. Anything else -- a relation, a
#: JSON column, a file -- has no contract type yet.
MODEL_FIELD_TYPES = {
    'AutoField': int, 'BigAutoField': int, 'SmallAutoField': int,
    'IntegerField': int, 'BigIntegerField': int, 'SmallIntegerField': int,
    'PositiveIntegerField': int, 'PositiveBigIntegerField': int,
    'PositiveSmallIntegerField': int,
    'FloatField': float,
    'DecimalField': decimal.Decimal,
    'CharField': str, 'TextField': str, 'SlugField': str,
    'BooleanField': bool,
    'DateField': datetime.date,
    'DateTimeField': datetime.datetime,
    'UUIDField': uuid.UUID,
}

#: Query parameters that are not filters: pagination, read by the paginator,
#: and DRF's format override.
NOT_FILTERS = frozenset({'limit', 'offset', 'format'})

_OPERATION_MIXINS = (
    ('list', mixins.ListModelMixin),
    ('create', mixins.CreateModelMixin),
    ('get', mixins.RetrieveModelMixin),
    ('update', mixins.UpdateModelMixin),
    ('delete', mixins.DestroyModelMixin),
)

_PATH_CONVERTERS = {int: 'int', uuid.UUID: 'uuid', str: 'str'}


def serve(service, **querysets):
    """URL patterns serving ``service``, one queryset per resource.

    ``service`` is a class decorated with ``@service``, or its ``ServiceSpec``.
    Mount the patterns under the prefix the clients' ``base_url`` ends in.
    """
    spec = service if isinstance(service, ServiceSpec) else contract_of(service)
    if not isinstance(spec, ServiceSpec):
        raise ImproperlyConfigured(
            f'{service!r} is a resource. serve() takes the service, the class '
            f'decorated with @service')

    problems = _configuration_problems(spec, querysets)
    if problems:
        listing = '\n'.join(f'  - {problem}' for problem in problems)
        raise ImproperlyConfigured(
            f'{spec.name} {spec.version} cannot be served:\n{listing}')

    patterns = []
    for resource in spec.resources:
        viewset = _viewset(resource, querysets[resource.name])
        route = collection_path(spec, resource).lstrip('/')
        name = f'{spec.name}-{spec.version}-{resource.name.lower()}'

        collection = {method: action for method, action, operation in (
            ('get', 'list', 'list'), ('post', 'create', 'create'))
            if operation in resource.operations}
        if collection:
            patterns.append(path(route, viewset.as_view(collection),
                                 name=f'{name}-collection'))

        item = {method: action for method, action, operation in (
            ('get', 'retrieve', 'get'), ('put', 'update', 'update'),
            ('patch', 'partial_update', 'update'), ('delete', 'destroy', 'delete'))
            if operation in resource.operations}
        if item:
            pk = resource.pk
            patterns.append(path(
                f'{route}<{_PATH_CONVERTERS[pk.type]}:{pk.name}>/',
                viewset.as_view(item), name=f'{name}-item'))
    return patterns


# --- CHECKS AT STARTUP ---------------------------------------------------------


def _configuration_problems(spec, querysets):
    problems = []
    names = [resource.name for resource in spec.resources]
    problems += [
        f"{unknown}: no resource of {spec.name} {spec.version} has that name. "
        f"It has {', '.join(names)}"
        for unknown in sorted(set(querysets) - set(names))]

    for resource in spec.resources:
        queryset = querysets.get(resource.name)
        if queryset is None:
            problems.append(
                f'{resource.name}: no queryset. Pass '
                f'{resource.name}=<Model>.objects.all() to serve()')
            continue
        model = getattr(queryset, 'model', None)
        if model is None or not callable(getattr(queryset, 'all', None)):
            problems.append(f'{resource.name}: {type(queryset).__name__} is '
                            f'not a queryset')
            continue
        for field in resource.fields:
            field_problems = _field_problems(resource, field, model)
            problems += field_problems
            if not field_problems:
                problems += _write_problems(resource, field, model)

    datetimes = [f'{resource.name}.{field.name}' for resource in spec.resources
                 for field in resource.fields if field.type is datetime.datetime]
    if datetimes and not settings.USE_TZ:
        problems.append(
            f"{', '.join(datetimes)} travel as date-times with their offset, "
            f"and with USE_TZ=False Django stores them without one: the server "
            f"cannot know which offset to send. Set USE_TZ=True")
    return problems


def _field_problems(resource, field, model):
    where = f'{resource.name}.{field.name}'
    try:
        column = model._meta.get_field(field.name)
    except FieldDoesNotExist:
        return [f'{where}: {model.__name__} has no field {field.name}. A '
                f'contract field is served from the model field of the same '
                f'name']
    if column.is_relation:
        return [f'{where}: {model.__name__}.{field.name} is a relation, and '
                f'relations are not part of the contract yet']

    kind = column.get_internal_type()
    holds = MODEL_FIELD_TYPES.get(kind)
    if holds is None:
        return [f'{where}: {model.__name__}.{field.name} is a {kind}, which has '
                f'no contract type']
    if holds is not field.type:
        return [f'{where}: the contract says {_TYPE_NAMES[field.type]}, and '
                f'{model.__name__}.{field.name} is a {kind}, which holds '
                f'{_TYPE_NAMES[holds]}']

    problems = []
    if column.null and not field.nullable:
        problems.append(
            f'{where}: the column admits NULL and the contract says it is '
            f'never null, so a row holding one could never be sent. Declare it '
            f'Optional[{_TYPE_NAMES[field.type]}], or make the column NOT NULL')
    if field.max_length is not None:
        longest = getattr(column, 'max_length', None)
        if longest is None or longest > field.max_length:
            holding = f'up to {longest}' if longest else 'any number of'
            problems.append(
                f'{where}: the column holds {holding} characters and the '
                f'contract says at most {field.max_length}, so a longer row '
                f'could never be sent. Align the two')
    if field.pk and not (column.primary_key or column.unique):
        problems.append(
            f'{where}: it identifies records, and {model.__name__}.{field.name} '
            f'is not unique: one URL could name several rows')
    return problems


#: Model fields whose value the database assigns.
_AUTO_FIELDS = ('AutoField', 'BigAutoField', 'SmallAutoField')


def _write_problems(resource, field, model):
    """Where the model would contradict what the contract says a write does.

    The contract decides what a write requires (ADR-011), and the model has to
    be able to honour it; each of these would otherwise fail on every create,
    or silently drop what a client sent.
    """
    column = model._meta.get_field(field.name)
    where = f'{resource.name}.{field.name}'
    writes = any(op in resource.operations for op in ('create', 'update'))
    creates = 'create' in resource.operations
    assigned = (column.get_internal_type() in _AUTO_FIELDS
                or column.has_default()
                or getattr(column, 'auto_now', False)
                or getattr(column, 'auto_now_add', False))
    problems = []
    if field.pk and field.read_only and creates and not assigned:
        problems.append(
            f'{where}: the contract says the server assigns it, and '
            f'{model.__name__}.{field.name} is neither generated by the '
            f'database nor given a default, so every create would fail. Declare '
            f'it Field(pk=True, read_only=False) if the client chooses it')
    elif not field.read_only and writes and not column.editable:
        problems.append(
            f'{where}: the contract says a client writes it, and '
            f'{model.__name__}.{field.name} is not editable (auto_now, '
            f'editable=False): what a client sends would be dropped without '
            f'a word. Declare it Field(read_only=True)')
    elif (field.read_only and not field.pk and creates and not assigned
          and not column.null):
        problems.append(
            f'{where}: the contract says the server sets it, and '
            f'{model.__name__}.{field.name} has no default, is not automatic '
            f'and does not admit NULL, so every create would fail. Give the '
            f'column a default, or make the field writable')
    return problems


# --- THE VIEWS -----------------------------------------------------------------


class ContractViolation(APIException):
    """The service produced a record that breaks its own contract.

    A 500 on purpose: the fault is the server's, and sending the record would
    only move the failure to a client that cannot see why. The details go to
    the log; the answer says only where to look.
    """

    status_code = 500
    default_detail = ('The service produced a record that breaks its own '
                      'contract, and did not send it. The details are in its '
                      'log.')
    default_code = 'contract_violation'


class _ContractSerializer(serializers.ModelSerializer):
    contract_resource = None

    def get_fields(self):
        """The model's fields, with what a write requires taken from the contract.

        Set on the built fields rather than through ``extra_kwargs``, where DRF
        drops or rejects some combinations depending on what the model says
        (a falsy default beside a model default asserts). The model no longer
        has a say: that is the point of ADR-011.
        """
        fields = super().get_fields()
        updating = self.instance is not None
        for spec in self.contract_resource.fields:
            field = fields[spec.name]
            # The key travels in the URL of an update; a body cannot move a
            # record to another identity.
            if spec.read_only or (spec.pk and updating):
                field.read_only, field.required, field.default = True, False, empty
            elif spec.has_default:
                field.read_only, field.required, field.default = False, False, spec.default
                field.allow_null = spec.nullable
            elif spec.nullable:
                # Omitted means null, as the contract says, whatever default
                # the column has.
                field.read_only, field.required, field.default = False, False, None
                field.allow_null = True
            else:
                field.read_only, field.required, field.default = False, True, empty
        return fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        problems = record_problems(self.contract_resource, data)
        if problems:
            logger.error(
                '%s %r breaks the contract, so it was not sent: %s',
                self.contract_resource.name,
                getattr(instance, 'pk', None), '; '.join(problems))
            raise ContractViolation()
        return data


def _serializer(resource, model):
    extra_kwargs = {}
    for field in resource.fields:
        if field.type is decimal.Decimal:
            # A string whatever COERCE_DECIMAL_TO_STRING says: as a JSON
            # number it would reach most clients as a float.
            extra_kwargs[field.name] = {'coerce_to_string': True}
        elif field.type in (datetime.date, datetime.datetime):
            # Whatever DATE(TIME)_FORMAT the project sets for its own API.
            extra_kwargs[field.name] = {'format': 'iso-8601'}
    meta = type('Meta', (), {'model': model,
                             'fields': [field.name for field in resource.fields],
                             'extra_kwargs': extra_kwargs})
    return type(f'{resource.name}ContractSerializer', (_ContractSerializer,),
                {'Meta': meta, 'contract_resource': resource})


def _viewset(resource, queryset):
    bases = tuple(mixin for operation, mixin in _OPERATION_MIXINS
                  if operation in resource.operations)
    return type(f'{resource.name}ContractViewSet', bases + (viewsets.GenericViewSet,), {
        'queryset': queryset,
        'serializer_class': _serializer(resource, queryset.model),
        'lookup_field': resource.pk.name,
        'lookup_url_kwarg': resource.pk.name,
        'filter_backends': [ContractFilter],
        'pagination_class': ContractPagination,
        # JSON both ways: the binding is JSON, and a browsable HTML page or a
        # form-encoded body is not something a client of it sends or reads.
        'renderer_classes': [JSONRenderer],
        'parser_classes': [JSONParser],
        'contract_resource': resource,
        'contract_filters': filter_parameters(resource),
    })


# --- LIST: FILTERS, SEARCH, ORDERING, PAGES ------------------------------------


class ContractFilter(BaseFilterBackend):
    """The query string of ``list``, read exactly as the contract declares it.

    Anything it does not declare is a 400. Ignored, an unknown parameter
    would be a filter the client believes applied and the server never did.
    """

    def filter_queryset(self, request, queryset, view):
        if getattr(view, 'action', None) != 'list':
            # get, update and delete address one record by its URL.
            return queryset

        resource = view.contract_resource
        parameters = view.contract_filters
        errors = {}
        ordering = None
        for name, values in request.query_params.lists():
            if name in NOT_FILTERS:
                continue
            if len(values) > 1:
                errors[name] = [
                    'sent more than once. A parameter carries one value; a '
                    'sequence goes comma-separated in one parameter']
                continue
            value = values[0]
            try:
                if name == 'ordering':
                    ordering = _ordering(resource, value)
                elif name == 'search':
                    queryset = queryset.filter(_search(resource, value))
                elif name in parameters:
                    field, lookup, negated = parameters[name]
                    condition = {f'{field.name}__{lookup}':
                                 _parse(field, lookup, value)}
                    queryset = (queryset.exclude(**condition) if negated
                                else queryset.filter(**condition))
                else:
                    errors[name] = [_unknown(resource, parameters)]
            except ValueError as error:
                errors[name] = [str(error)]
        if errors:
            raise ValidationError(errors)

        if ordering:
            # The primary key breaks ties, so that pages do not shuffle rows
            # between them.
            if resource.pk.name not in {name.lstrip('-') for name in ordering}:
                ordering.append(resource.pk.name)
            return queryset.order_by(*ordering)
        if not queryset.ordered:
            return queryset.order_by(resource.pk.name)
        return queryset


def _unknown(resource, parameters):
    offered = sorted(parameters)
    if any(field.orderable for field in resource.fields):
        offered.append('ordering')
    if any(field.searchable for field in resource.fields):
        offered.append('search')
    if not offered:
        return (f'not a parameter of {resource.name}, which takes no filters. '
                f'It was refused rather than ignored, so that a filter nobody '
                f'applied is not mistaken for an empty result')
    return (f"not a parameter of {resource.name}, which takes "
            f"{', '.join(offered)}. It was refused rather than ignored, so that "
            f"a filter nobody applied is not mistaken for an empty result")


def _ordering(resource, value):
    orderable = [field.name for field in resource.fields if field.orderable]
    names = [part.strip() for part in value.split(',') if part.strip()]
    refused = [name for name in names if name.lstrip('-') not in orderable
               or name.startswith('--')]
    if refused:
        allowed = ', '.join(orderable) if orderable else 'nothing'
        raise ValueError(f"cannot order {resource.name} by {', '.join(refused)}; "
                         f"it can be ordered by {allowed}, each with an "
                         f"optional - to reverse it")
    return names


def _search(resource, value):
    searchable = [field.name for field in resource.fields if field.searchable]
    if not searchable:
        raise ValueError(f'{resource.name} is not searchable')
    # As DRF's SearchFilter: every word has to appear in some searched field.
    condition = Q()
    for term in value.split():
        either = Q()
        for name in searchable:
            either |= Q(**{f'{name}__icontains': term})
        condition &= either
    return condition


def _parse(field, lookup, text):
    if lookup == 'isnull':
        return _boolean(text)
    if lookup == 'in':
        return [_value(field, part) for part in text.split(SEQUENCE_SEPARATOR)]
    return _value(field, text)


def _boolean(text):
    lowered = text.lower()
    if lowered not in ('true', 'false'):
        raise ValueError('not a boolean: send true or false')
    return lowered == 'true'


def _value(field, text):
    try:
        parsed = _PARSERS[field.type](text)
    except (ValueError, ArithmeticError):
        parsed = None
    # NaN and infinities parse, and then fail in the database instead.
    if isinstance(parsed, (float, decimal.Decimal)) and not (
            parsed == parsed and abs(parsed) != float('inf')):
        parsed = None
    if parsed is None:
        raise ValueError(f'not a valid {_TYPE_NAMES[field.type]}')
    return parsed


_PARSERS = {
    bool: _boolean,
    int: int,
    float: float,
    decimal.Decimal: decimal.Decimal,
    str: str,
    datetime.date: parse_date,          # None, or ValueError, when invalid
    datetime.datetime: parse_datetime,
    uuid.UUID: uuid.UUID,
}


class ContractPagination(RemoteLimitOffsetPagination):
    """Every answer is a page, as the binding says.

    Without a ``limit`` the page holds every row and ``next`` is null: paging
    by default would be safer for the server, but the client does not follow
    ``next`` yet and would take the first page for the whole answer.
    """

    def paginate_queryset(self, queryset, request, view=None):
        errors = {}
        for name in (self.limit_query_param, self.offset_query_param):
            value = request.query_params.get(name)
            if value is not None and not (value.isdigit()):
                errors[name] = ['has to be a whole number, 0 or more']
        if errors:
            raise ValidationError(errors)

        page = super().paginate_queryset(queryset, request, view)
        if page is not None:
            return page
        self.request = request
        self.limit = None
        self.offset = self.get_offset(request)
        self.count = self.get_count(queryset)
        return list(queryset[self.offset:])

    def get_paginated_response(self, data):
        if self.limit is None:
            return Response({'count': self.count, 'next': None,
                             'previous': None, 'results': data})
        return super().get_paginated_response(data)
