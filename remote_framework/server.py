"""A DRF server generated from a contract: the binding, served.

::

    from remote_framework.server import serve

    urlpatterns = [
        path('api/', include(serve(Catalog, Product=Product.objects))),
    ]

Each resource is served where the binding puts it (``v1/products/`` and
``v1/products/<id>/``), with the operations the contract declares
and none other: anything else is a 405. What this added over
the DRF mixin that came before it (removed before 0.5.0):

- **Only the declared filters, lookup by lookup.** Anything else in the query
  string is a 400 that names what can be used. The mixin ignored an unknown
  parameter, which is how a filter nobody applied looks exactly like an empty
  result.
- **Every answer to ``list`` is a page** of the contract's size,
  ``{count, next, previous, results}``.
- **Output validation.** Every record is checked against the contract before
  it leaves. One that breaks it -- a column longer than the contract says, a
  NULL the contract says never happens -- is a 500 and a log line naming the
  resource, the record and the field (never the value), rather than an answer
  that makes a client misread data. A security control fails loudly or not at
  all, and so does a contract.

What a write requires comes from the contract. Everything that is
not HTTP and not storage -- reading the query string, page sizes, what a
write must carry, wire forms, output validation -- is the framework-free
:class:`~remote_framework.handler.ResourceHandler`; this module adds a
:class:`DjangoStore` over a queryset and a DRF ``ViewSet`` that turns requests
into handler calls, so the project's authentication, permissions and
throttling still apply. A decimal goes out at the scale of its
column.

``serve()`` checks everything it can when it is called, not on the first
request: every resource has a queryset, and every field is a model field of a
compatible type whose NULLs and lengths the contract can honour. Every problem
is reported at once, as ``ImproperlyConfigured``.

A field is served from the model field of its name. ``sources=`` names another,
of this model or of one that a relation leads to::

    serve(Inventory, Stock=Stock.objects,
          sources={'Stock': {'item_sku': 'item__sku'}})

It is said here and not in the contract, because where a value is kept is the
service's business: a client that knew would break when it moves.

Needs the ``server`` extra (Django REST framework).
"""

from __future__ import annotations

import builtins
import datetime
import decimal
import logging
import uuid
from collections.abc import Callable, Mapping
from contextvars import Token
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

try:
    from django.conf import settings
    from django.core.exceptions import (
        FieldDoesNotExist,
        ImproperlyConfigured,
        ObjectDoesNotExist,
    )
    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.core.validators import DecimalValidator
    from django.db import IntegrityError, connections, router, transaction
    from django.db.models import Manager, Q, QuerySet, prefetch_related_objects
    from django.urls import path
    from django.utils.timezone import now as django_now
    from rest_framework import viewsets
    from rest_framework.exceptions import APIException
    from rest_framework.parsers import JSONParser
    from rest_framework.renderers import JSONRenderer
    from rest_framework.response import Response
    from rest_framework.utils.urls import remove_query_param, replace_query_param
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.server serves contracts with Django and Django REST "
        "framework, and one of them is not installed. Install the server extra: "
        "pip install 'remote-framework[server]'") from error

from .binding.rest import HEALTH_PATH, READY_PATH, QueryRefused, parse_list
from .columns import INTEGERS, answered, held, not_held
from .context import reset_caller, set_caller
from .contract import _TYPE_NAMES, ServiceSpec, contract_of
from .effects import run_blocking
from .exceptions import ConfigurationError
from .handler import (  # noqa: F401 -- ContractViolation re-exported
    Conflict,
    ContractViolation,
    HandlerError,
    InvalidInput,
    NotFound,
    ResourceHandler,
    StillReferenced,
    Store,
    Write,
    deprecation_headers,
    from_json,
    take_steps,
    to_wire,
)
from .idempotency import store_for
from .limits import Limiter, limiter_for
from .openapi import batched, collection_path
from .serving import only_updates, refusal_headers
from .usage import READS_HEADER, usage_for
from .wire import UNCHANGED_HEADER

if TYPE_CHECKING:
    from .binding.rest import Query
    from .contract import FieldSpec, MessageSpec, ResourceSpec
    from .usage import Usage

logger = logging.getLogger('remote_framework.server')

#: The contract type each Django field holds. Anything else -- a relation, a
#: JSON column, a file -- has no contract type yet.
MODEL_FIELD_TYPES: dict[str, type] = {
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

_PATH_CONVERTERS: dict[type, str] = {int: 'int', uuid.UUID: 'uuid', str: 'str'}


def serve(service: Any,
          actions: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
          hooks: Mapping[str, Mapping[str, Callable[..., Any]]] | None = None,
          idempotency: Any = True,
          scopes: Mapping[str, Mapping[str, Callable[[], Any]]] | None = None,
          limits: Any = True,
          sources: Mapping[str, Mapping[str, str]] | None = None,
          **querysets: Any) -> list[Any]:
    """URL patterns serving ``service``, one manager or queryset per resource.

    ``service`` is a class decorated with ``@service``, or its ``ServiceSpec``.
    Mount the patterns under the prefix the clients' ``base_url`` ends in.
    Pass the manager, ``Product=Product.objects``: it is asked again on each
    request. A queryset is built once, here, so what its manager read to build
    it -- the tenant of the request, say -- is what every request gets.
    ``actions`` maps a resource name to ``{action: implementation}``,
    ``hooks`` to ``{'create' | 'update' | 'delete': function}``.
    ``idempotency`` is where answers to ``Idempotency-Key`` writes are kept:
    this process's own by default, a shared one such as
    ``DjangoCacheIdempotencyStore()`` behind several workers, or ``False``
    for none.
    ``scopes`` maps a resource name to ``{field: function}``: whose records a
    request may see (:mod:`remote_framework.scopes`).
    ``limits`` is how many requests each caller may make, as
    ``REMOTE_MODEL_RATE_LIMITS`` says by default (:mod:`remote_framework.limits`).
    ``sources`` maps a resource name to ``{field: model field}``, for a field
    whose column has another name (``{'code': 'sku'}``) or is in another table
    (``{'item_sku': 'item__sku'}``, which no write can carry).
    """
    spec = service if isinstance(service, ServiceSpec) else contract_of(service)
    if not isinstance(spec, ServiceSpec):
        raise ImproperlyConfigured(
            f'{service!r} is a resource. serve() takes the service, the class '
            f'decorated with @service')

    sources = sources or {}
    problems = _configuration_problems(spec, querysets, sources)
    for taken in ('actions', 'hooks', 'idempotency', 'scopes', 'limits', 'sources'):
        if taken in {resource.name for resource in spec.resources}:
            problems.append(f"a resource called {taken!r} cannot be passed to serve(), "
                            f"whose {taken}= argument has that name")
    _warn_of_frozen_scopes(spec, querysets)
    names = [resource.name for resource in spec.resources]
    problems += [f'{what} for {name}: no resource of {spec.name} {spec.version} has that '
                 f'name' for what, given in (('hooks', hooks), ('scopes', scopes),
                                               ('sources', sources))
                 for name in sorted(set(given or {}) - set(names))]
    if problems:
        listing = '\n'.join(f'  - {problem}' for problem in problems)
        raise ImproperlyConfigured(
            f'{spec.name} {spec.version} cannot be served:\n{listing}')

    kept, limiter = store_for(idempotency), limiter_for(spec.name, limits)
    usage = usage_for(spec)
    if limiter is not None and limiter.asynchronous:
        raise ImproperlyConfigured(
            f'{spec.name} {spec.version} cannot be served: the rate limit store is '
            f'asynchronous, and Django serves it without an event loop. Make its take() plain')
    patterns: list[Any] = []
    for resource in spec.resources:
        try:
            viewset = _viewset(resource, querysets[resource.name],
                               (actions or {}).get(resource.name), spec,
                               hooks=(hooks or {}).get(resource.name), idempotency=kept,
                               scope=(scopes or {}).get(resource.name), limiter=limiter,
                               usage=usage, sources=sources.get(resource.name))
        except ConfigurationError as error:
            raise ImproperlyConfigured(str(error))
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
        # Before the item: Django matches on the path alone, and a text key
        # would otherwise take the action's name for a record's.
        # Any other method is the item's, with the action's name as its key,
        # as the ASGI and WSGI doors serve it: only POST runs the action.
        for segment, operation in batched(resource).items():
            patterns.append(path(
                f'{route}{segment}/', viewset.as_view({**item, 'post': 'batch'}),
                {'batch_of': operation, resource.pk.name: segment},
                name=f'{name}-{operation}-batch'))
        for act in resource.actions:
            if act.on_collection:
                patterns.append(path(
                    f'{route}{act.name}/',
                    viewset.as_view({**item, 'post': 'act_on_collection'}),
                    {'action_name': act.name, resource.pk.name: act.name},
                    name=f'{name}-{act.name}'))
        if item:
            pk = resource.pk
            patterns.append(path(
                f'{route}<{_PATH_CONVERTERS[pk.type]}:{pk.name}>/',
                viewset.as_view(item), name=f'{name}-item'))
        for act in resource.actions:
            if act.on_collection:
                continue
            pk = resource.pk
            patterns.append(path(
                f'{route}<{_PATH_CONVERTERS[pk.type]}:{pk.name}>/{act.name}/',
                viewset.as_view({'post': 'act'}), {'action_name': act.name},
                name=f'{name}-{act.name}'))
    patterns.append(path(HEALTH_PATH.lstrip('/'), _health_view(spec),
                         name=f'{spec.name}-{spec.version}-health'))
    patterns.append(path(READY_PATH.lstrip('/'), _ready_view(spec, querysets, kept, sources),
                         name=f'{spec.name}-{spec.version}-ready'))
    return patterns


def _health_view(spec: ServiceSpec) -> Callable[[Any], Any]:
    """``GET <mount>/_health``, as the other doors answer it.

    A plain Django view, outside DRF's authentication: a liveness probe cannot
    sign. ``RemoteSignatureMiddleware`` still covers it if its prefixes do, so
    a project that probes it leaves it out of
    ``REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES`` or signs the probe.
    """
    from django.http import JsonResponse
    from django.views.decorators.http import require_safe

    @require_safe
    def health(request: Any) -> Any:
        return JsonResponse({'status': 'ok', 'service': spec.name, 'version': spec.version})
    return health


def _ready_view(spec: ServiceSpec, querysets: Mapping[str, Any],
                idempotency: Any,
                sources: Mapping[str, Mapping[str, str]]) -> Callable[[Any], Any]:
    """``GET <mount>/_ready``, as the other doors answer it.

    Each resource's table, and the shared stores the settings name. A
    request body is limited by Django itself, ``DATA_UPLOAD_MAX_MEMORY_SIZE``.
    """
    from django.http import JsonResponse
    from django.views.decorators.http import require_safe

    from .serving import ReadyChecks, readiness

    stores = {resource.name: DjangoStore(resource, querysets[resource.name],
                                         sources=sources.get(resource.name))
              for resource in spec.resources}
    built: list[tuple[str, Callable[[], Any]]] | None = None

    @require_safe
    def ready(request: Any) -> Any:
        nonlocal built
        if built is None:
            checks = ReadyChecks()
            for name, store in stores.items():
                checks.add(f'{name} store', store)
            checks.add('idempotency store', idempotency)
            checks.add_shared()
            built = checks.found
        answer = run_blocking(readiness(spec, built))
        return JsonResponse(answer.data, status=answer.status)
    return ready


# --- CHECKS AT STARTUP ---------------------------------------------------------


def _warn_of_frozen_scopes(spec: ServiceSpec, querysets: Mapping[str, Any]) -> None:
    """Say which querysets may hold the conditions of one request for all of them.

    A manager that filters by the current tenant does it when the queryset is
    made. ``serve(Item=Item.objects.all())`` makes it once: during the first
    request if that is what loads the URLs, and then every tenant reads the
    rows of the first. Whether a manager looks at the request cannot be known
    from here, so this is a warning and not a refusal.
    """
    for resource in spec.resources:
        queryset = querysets.get(resource.name)
        if not isinstance(queryset, QuerySet) or not queryset.query.where:
            continue
        for manager in queryset.model._meta.managers:
            if type(manager).get_queryset is not Manager.get_queryset:
                logger.warning(
                    '%s of %s %s is served from a queryset built once, when serve() was '
                    'called, and %s.%s adds conditions of its own to every queryset. If they '
                    'depend on the request, such as its tenant, every request gets those of '
                    'that moment, and one tenant reads the records of another. Pass the '
                    'manager, which is asked on each request: %s=%s.%s',
                    resource.name, spec.name, spec.version, queryset.model.__name__,
                    manager.name, resource.name, queryset.model.__name__, manager.name)
                break


def _configuration_problems(spec: ServiceSpec, querysets: Mapping[str, Any],
                            sources: Mapping[str, Mapping[str, str]]) -> list[str]:
    problems: list[str] = []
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
                f'{resource.name}=<Model>.objects to serve()')
            continue
        model = getattr(queryset, 'model', None)
        if model is None or not callable(getattr(queryset, 'all', None)):
            problems.append(f'{resource.name}: {type(queryset).__name__} is '
                            f'not a queryset')
            continue
        given = sources.get(resource.name) or {}
        problems += _source_problems(resource, model, given)
        for field in resource.fields:
            problems += (_field_problems(resource, field, model, given.get(field.name))
                         or _write_problems(resource, field, model, given.get(field.name)))

    datetimes = [f'{resource.name}.{field.name}' for resource in spec.resources
                 for field in resource.fields if field.type is datetime.datetime]
    if datetimes and not settings.USE_TZ:
        problems.append(
            f"{', '.join(datetimes)} travel as date-times with their offset, "
            f"and with USE_TZ=False Django stores them without one: the server "
            f"cannot know which offset to send. Set USE_TZ=True")
    return problems


@dataclass(frozen=True)
class _Source:
    """Where the value of a contract field is, from a record of the model."""

    #: The model field that holds it, and the model that has that field.
    column: Any
    model: Any
    #: What the ORM calls it in a filter or an ordering: ``item__sku``.
    lookup: str
    #: The relations followed to it, as the ORM names them (``item``) and as
    #: the instance does, which for the far end of a ``OneToOneField`` can differ.
    relations: tuple[str, ...]
    steps: tuple[str, ...]
    #: The attribute that holds it, on the instance the last step leads to. For
    #: a ``ForeignKey`` it is the key (``category_id``) and never the related
    #: instance, which would cost a query per row.
    attribute: str
    #: Whether the record itself holds it, so that a write can carry it.
    own: bool
    #: The column of the record that says which other record is read, if one does.
    anchor: str | None
    #: Whether some relation on the way may lead nowhere.
    optional: bool

    @property
    def null(self) -> bool:
        return self.optional or bool(self.column.null)

    @property
    def called(self) -> str:
        return f'{self.model.__name__}.{self.column.name}'

    def of(self, instance: Any) -> Any:
        for step in self.steps:
            try:
                instance = getattr(instance, step)
            except ObjectDoesNotExist:
                return None
            if instance is None:
                return None
        return getattr(instance, self.attribute)


class _NoSource(FieldDoesNotExist):
    """Why a name leads to no value of a record."""


def _source_of(model: Any, path: str) -> _Source:
    """The column ``path`` leads to from ``model``: ``sku``, ``item__sku``.

    Only through relations that lead to one record. Through one that leads to
    many, a record has many values of the field, and a filter on it repeats
    the record once for each.
    """
    *hops, last = path.split('__')
    at, relation, optional = model, None, False
    followed: list[Any] = []
    for hop in hops:
        relation = _model_field(at, hop)
        if not relation.is_relation or relation.related_model is None:
            raise _NoSource(f'{at.__name__}.{hop} is not a relation to another model, so '
                            f'nothing can be read through it')
        if not (relation.many_to_one or relation.one_to_one):
            raise _NoSource(f'{at.__name__}.{hop} leads to many records, and a field holds '
                            f'the value of one. Serve them as a resource of their own')
        followed.append(relation)
        # The far end of a OneToOneField is no column: nobody promises a row there.
        optional = optional or not relation.concrete or relation.null
        at = relation.related_model
    column = _model_field(at, last)
    anchor = followed[0].attname if followed and followed[0].concrete else None
    attribute = getattr(column, 'attname', column.name)
    if relation is not None and relation.concrete and column is relation.target_field:
        # item__id is the item_id that the record already holds: no join for it.
        followed.pop()
        attribute = relation.attname
    names = tuple(each.name for each in followed)
    return _Source(
        column=column, model=at, lookup='__'.join((*names, attribute)), relations=names,
        steps=tuple(each.name if each.concrete else each.get_accessor_name()
                    for each in followed),
        attribute=attribute, own=not hops, anchor=anchor, optional=optional)


def _model_field(model: Any, name: str) -> Any:
    try:
        return model._meta.get_field(name)
    except FieldDoesNotExist:
        raise _NoSource(f'{model.__name__} has no field {name}') from None


def _source_problems(resource: ResourceSpec, model: Any,
                     given: Mapping[str, str]) -> list[str]:
    """What is wrong with ``sources`` itself, before any field is looked at."""
    names = [field.name for field in resource.fields]
    problems = [f'sources for {resource.name}.{name}: the contract has no such field. It has '
                f'{", ".join(names)}' for name in sorted(set(given) - set(names))]
    written: dict[str, str] = {}
    writes = any(op in resource.operations for op in ('create', 'update'))
    for field in resource.fields:
        if field.read_only or not writes:
            continue
        try:
            source = _source_of(model, str(given.get(field.name, field.name)))
        except _NoSource:
            continue        # _field_problems says it
        first = written.setdefault(source.lookup, field.name) if source.own else field.name
        if first != field.name:
            problems.append(
                f'{resource.name}.{field.name}: {source.called} already stores '
                f'{resource.name}.{first}, and a write that carried both would keep one of '
                f'them without a word. Declare one Field(read_only=True)')
    return problems


def _field_problems(resource: ResourceSpec, field: FieldSpec, model: Any,
                    path: str | None = None) -> list[str]:
    where = f'{resource.name}.{field.name}'
    if path is not None and not isinstance(path, str):
        return [f"{where}: its source is the name of a model field, such as 'item__sku', and "
                f"not {type(path).__name__}"]
    try:
        source = _source_of(model, path or field.name)
    except _NoSource as error:
        return [f'{where}: {error}' + ('' if path else
                '. A contract field is served from the model field of the same name, or from '
                'the one that sources= names')]
    if field.pk and not source.own:
        return [f'{where}: it identifies records, and {path} is a column of another one: '
                f'several records could share it']
    column = source.column
    if source.optional and not field.nullable:
        # Said before the column's own NULL, which has another remedy.
        return [f'{where}: {path} goes through a relation that may be empty, and the contract '
                f'says it is never null. Declare it '
                f"Optional[{_TYPE_NAMES.get(cast('type', field.type), '...')}]"]
    if column.is_relation:
        return _relation_problems(where, field, source)

    kind = column.get_internal_type()
    if field.stored_as_json:
        # Stored as JSON and not a list: it holds a message.
        what = 'a list' if field.many else f"a {cast('MessageSpec', field.message).name}"
        if kind != 'JSONField':
            return [f'{where}: the contract says it is {what}, and '
                    f'{source.called} is a {kind}. It is '
                    f'stored in a JSONField, in its wire form']
        if column.null and not field.nullable:
            return [f'{where}: the column admits NULL and the contract says '
                    f'{what} is never null there. Make the column NOT NULL, or '
                    f'declare it Optional[...]']
        return []
    holds = MODEL_FIELD_TYPES.get(kind)
    if holds is None:
        return [f'{where}: {source.called} is a {kind}, which has '
                f'no contract type']
    if holds is not field.type:
        return [f'{where}: the contract says {_TYPE_NAMES[field.type]}, and '
                f'{source.called} is a {kind}, which holds '
                f'{_TYPE_NAMES[holds]}']

    problems: list[str] = []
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
            f'{where}: it identifies records, and {source.called} '
            f'is not unique: one URL could name several rows')
    return problems


def _relation_problems(where: str, field: FieldSpec, source: _Source) -> list[str]:
    """A ForeignKey can serve a reference, and nothing else can be a relation."""
    column = source.column
    if (field.ref is None or not column.concrete
            or not (column.many_to_one or column.one_to_one)):
        return [f'{where}: {source.called} is a relation, and only a '
                f'ForeignKey serving a Field(ref=...) can be one in a contract']
    if field.ref_service is not None:
        # Another service's records are not rows of this database: a key of
        # theirs is a plain column, and a ForeignKey here points elsewhere.
        return [f'{where}: {field.ref} is a resource of another service, and '
                f'{source.called} is a ForeignKey into this database. '
                f'Store the key in a plain column']
    target = column.target_field
    # Any: an identity test against it would narrow field.type to Optional.
    holds: Any = MODEL_FIELD_TYPES.get(target.get_internal_type())
    if holds is not field.type:
        return [f'{where}: the contract says the key is a '
                f'{_TYPE_NAMES[field.type]}, and {source.called} '
                f'points at a {target.get_internal_type()}']
    if column.null and not field.nullable:
        return [f'{where}: the column admits NULL and the contract says it is '
                f'never null. Declare it Optional[{_TYPE_NAMES[field.type]}], or '
                f'make the column NOT NULL']
    return []


#: Model fields whose value the database assigns.
_AUTO_FIELDS = ('AutoField', 'BigAutoField', 'SmallAutoField')


def _write_problems(resource: ResourceSpec, field: FieldSpec, model: Any,
                    path: str | None = None) -> list[str]:
    """Where the model would contradict what the contract says a write does.

    The contract decides what a write requires, and the model has to
    be able to honour it; each of these would otherwise fail on every create,
    or silently drop what a client sent.
    """
    source = _source_of(model, path or field.name)
    column = source.column
    where = f'{resource.name}.{field.name}'
    writes = any(op in resource.operations for op in ('create', 'update'))
    if not source.own:
        if writes and not field.read_only:
            return [f'{where}: the contract says a client writes it, and {path} belongs to '
                    f'another record, which a write of this one does not change. Declare it '
                    f'Field(read_only=True)']
        if field.has_initial:
            return [f'{where}: the contract gives it an initial= value, and {path} belongs to '
                    f'another record, so there is nowhere to store it. Drop initial=']
        return []
    creates = 'create' in resource.operations
    assigned = (column.get_internal_type() in _AUTO_FIELDS
                or field.has_initial
                or column.has_default()
                or getattr(column, 'auto_now', False)
                or getattr(column, 'auto_now_add', False))
    problems: list[str] = []
    if field.pk and field.read_only and creates and not assigned:
        problems.append(
            f'{where}: the contract says the server assigns it, and '
            f'{source.called} is neither generated by the '
            f'database nor given a default, so every create would fail. Declare '
            f'it Field(pk=True, read_only=False) if the client chooses it')
    elif not field.read_only and writes and not column.editable:
        problems.append(
            f'{where}: the contract says a client writes it, and '
            f'{source.called} is not editable (auto_now, '
            f'editable=False): what a client sends would be dropped without '
            f'a word. Declare it Field(read_only=True)')
    elif (field.read_only and not field.pk and creates and not assigned
          and not column.null):
        problems.append(
            f'{where}: the contract says the server sets it, and '
            f'{source.called} has no default, is not automatic '
            f'and does not admit NULL, so every create would fail. Give the '
            f'column a default, or make the field writable')
    return problems


# --- STORAGE: A DJANGO QUERYSET -------------------------------------------------


def _too_wide(column: Any, value: decimal.Decimal) -> builtins.list[str]:
    """Why a ``DecimalField`` cannot hold ``value``, or nothing.

    Asked because the database does not say so the same way everywhere:
    PostgreSQL refuses a value with too many digits and rounds one with too
    many decimals, and SQLite stores the first, after which no query that
    reads the row works.
    """
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):       # NaN, infinity: the contract's to refuse
        return []
    # 1.500 fits where 1.5 does: a client may send back what it read elsewhere.
    while exponent < 0 and digits and digits[-1] == 0:
        digits, exponent = digits[:-1], exponent + 1
    try:
        DecimalValidator(column.max_digits, column.decimal_places)(
            decimal.Decimal((sign, digits, exponent)))
    except DjangoValidationError as error:
        return [str(message) for message in error.messages]
    return []


class DjangoStore(Store):
    """A :class:`~remote_framework.handler.Store` over a Django queryset or manager.

    A manager is asked for its queryset on every use, so one that filters by
    the request's tenant does it for each request.

    Each condition is applied as its own ``filter()`` or ``exclude()``, which
    is what chained calls mean in the ORM: ``exclude(a=1).exclude(b=2)`` leaves
    out either, where ``exclude(a=1, b=2)`` would only leave out both.

    ``sources`` is what ``serve()`` takes for one resource: ``{field: model
    field}``. What is read through a relation comes in the query that reads the
    record, joined to it, and never in one of its own.
    """

    def __init__(self, resource: Any, queryset: Any,
                 sources: Mapping[str, str] | None = None) -> None:
        from .handler import _resource_spec
        resource = _resource_spec(resource)
        self.resource = resource
        self.queryset = queryset
        self.model = queryset.model
        given = dict(sources or {})
        problems = _source_problems(resource, self.model, given)
        for spec in resource.fields:
            if spec.name in given:
                problems += (_field_problems(resource, spec, self.model, given[spec.name])
                             or _write_problems(resource, spec, self.model, given[spec.name]))
        if problems:
            raise ConfigurationError('\n'.join(problems))
        self._sources = {spec.name: _source_of(self.model, given.get(spec.name, spec.name))
                         for spec in resource.fields}
        self._pk = self._sources[resource.pk.name].lookup
        # As the ORM names them, for the join, and as an instance does.
        self._joins = sorted({'__'.join(source.relations)
                              for source in self._sources.values() if source.relations})
        self._steps = sorted({'__'.join(source.steps)
                              for source in self._sources.values() if source.steps})
        #: See :attr:`~remote_framework.handler.Store.read_elsewhere`.
        self.read_elsewhere = {
            name: frozenset(other for other, held in self._sources.items()
                            if held.own and held.attribute == source.anchor)
            for name, source in self._sources.items() if not source.own}

    def ready(self) -> bool:
        """Whether the queryset's database answers, and has the table."""
        # Nobody else does it where no Django request is served: the gRPC door
        # asks from one thread that stays, and a connection the database dropped
        # in a restart would say "not ready" for ever after. Not inside a
        # transaction (ATOMIC_REQUESTS, a TestCase): closing it there loses it.
        connection = connections[self.queryset.db]
        if not connection.in_atomic_block:
            connection.close_if_unusable_or_obsolete()
        self.queryset.exists()
        return True

    def _record(self, instance: Any) -> dict[str, Any]:
        return {spec.name: self._stored(spec, self._sources[spec.name].of(instance))
                for spec in self.resource.fields}

    def _rows(self) -> Any:
        """The queryset, with the other records its fields are read from."""
        rows = self.queryset.all()
        return rows.select_related(*self._joins) if self._joins else rows

    @staticmethod
    def _stored(spec: FieldSpec, value: Any) -> Any:
        # A list or a message lives in a JSONField in its wire form, so that a
        # decimal or a date inside survives JSON; read back as Python values.
        if spec.stored_as_json:
            return from_json(spec, value)
        return value

    def _column_values(self, values: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, value in values.items():
            source = self._sources.get(name)
            if source is None:          # a column of the model that a hook sets
                out[name] = value
                continue
            if not source.own:
                raise ConfigurationError(
                    f'{self.resource.name}.{name} is read from {source.called}, and a hook or '
                    f'an action gave it a value to store. It is not a column of this record: '
                    f'leave it out of what the function returns, and change it where it is')
            spec = self.resource.field(name)
            out[source.attribute] = (to_wire(spec, value) if spec.stored_as_json
                                     and value is not None else value)
        return out

    def _holds(self, name: str) -> tuple[tuple[int, int] | None, bool]:
        """The first and last integer the column of the field ``name`` holds, if it
        holds integers, and whether this database keeps U+0000 in a text."""
        connection = connections[self.queryset.db]
        nul = connection.vendor != 'postgresql'
        column = self._sources[name].column
        kind = (column.target_field if column.is_relation else column).get_internal_type()
        if MODEL_FIELD_TYPES.get(kind) is not int:
            return None, nul
        lowest, highest = connection.ops.integer_field_range(kind)
        if lowest is None or highest is None:       # SQLite: eight bytes, whatever it is called
            return (INTEGERS[8] if connection.vendor == 'sqlite' else None), nul
        return (lowest, highest), nul

    def _one(self, pk: Any) -> Any:
        if not held([pk], *self._holds(self.resource.pk.name)):
            return None
        return self._rows().filter(**{self._pk: pk}).first()

    pages_by_cursor = True

    def _past(self, query: Query) -> Q:
        """The rows past ``query.after``: after it in the first column of the
        ordering, or level there and after it in the next, and so on."""
        # Where the database puts a null, which is where ORDER BY did.
        nulls_last = connections[self.queryset.db].features.nulls_order_largest
        past = Q(pk__in=[])
        for name, value in reversed(builtins.list(zip(query.ordering, query.after or (), strict=True))):
            field = name.lstrip('-')
            source = self._sources[field]
            column = source.lookup
            nulls_ahead = nulls_last if not name.startswith('-') else not nulls_last
            if value is None:
                past &= Q(**{f'{column}__isnull': True})
                if not nulls_ahead:
                    past |= Q(**{f'{column}__isnull': False})
                continue
            beyond = 'lt' if name.startswith('-') else 'gt'
            # Not `beyond or (level and past)`, which is the same rows: a range
            # on the first column is what lets an index start at the place.
            past = Q(**{f'{column}__{beyond}e': value}) & (
                Q(**{f'{column}__{beyond}': value}) | past)
            if nulls_ahead and source.null:
                past |= Q(**{f'{column}__isnull': True})
        return past

    def list(self, query: Query, limit: int,
             offset: int) -> tuple[list[dict[str, Any]], int | None]:
        rows = self._rows()
        nul = connections[self.queryset.db].vendor != 'postgresql'
        for condition in query.conditions:
            column = self._sources[condition.field].lookup
            between, _ = self._holds(condition.field)
            every = answered(condition.lookup, condition.value, between, nul)
            if every is False:
                rows = rows if condition.negated else rows.none()
                continue
            # The ORM knows integers past a column too, and answers "less than
            # five billion" with the nulls as well.
            keyword = ({f'{column}__isnull': False} if every else
                       {f'{column}__in': held(condition.value, between, nul)}
                       if condition.lookup == 'in' else
                       {f'{column}__{condition.lookup}': condition.value})
            rows = rows.exclude(**keyword) if condition.negated else rows.filter(**keyword)
        for term in query.search:
            either = Q()
            for name in query.searched_fields:
                either |= Q(**{f'{self._sources[name].lookup}__icontains': term})
            rows = (rows.filter(either) if answered('icontains', term, None, nul) is None
                    else rows.none())
        # By the key column: ordering by a ForeignKey's name would order by
        # the related model's own ordering, which the contract knows nothing of.
        rows = rows.order_by(*[('-' if name.startswith('-') else '')
                               + self._sources[name.lstrip('-')].lookup
                               for name in query.ordering])
        count = None
        if query.after is None:
            count = rows.count()
        else:
            rows = rows.filter(self._past(query))
        page = [] if limit == 0 else rows[offset:offset + limit]
        return [self._record(instance) for instance in page], count

    def get(self, pk: Any) -> dict[str, Any] | None:
        instance = self._one(pk)
        return None if instance is None else self._record(instance)

    #: What :func:`~remote_framework.handler.with_the_write` asks runs inside
    #: one ``transaction.atomic()`` with the write.
    runs_steps_with_the_write = True

    def _with_steps(self, write: Callable[[], Any],
                    record_of: Callable[[Any], dict[str, Any] | None],
                    steps: builtins.list[Callable[[Any, Any], Any]] | None = None) -> Any:
        """``write()``, and in its transaction each step on ``record_of(result)``."""
        steps = take_steps() if steps is None else steps
        if not steps:
            return write()
        db = self.queryset.db
        with transaction.atomic(using=db):
            result = write()
            record = record_of(result)
            if record is not None:
                for step in steps:
                    step(record, connections[db])
        return result

    def create(self, values: dict[str, Any]) -> dict[str, Any]:
        return self._create(values)

    def _create(self, values: dict[str, Any],
                steps: builtins.list[Callable[[Any, Any], Any]] | None = None
                ) -> dict[str, Any]:
        def write() -> dict[str, Any]:
            return self._record(self._insert(values))
        return cast('dict[str, Any]', self._with_steps(write, lambda record: record, steps))

    def _insert(self, values: dict[str, Any]) -> Any:
        instance = self.model(**self._column_values(values))
        self._written(lambda: instance, lambda: self._save(instance))
        return instance

    def update(self, pk: Any, values: dict[str, Any],
               expected: dict[str, Any] | None = None) -> dict[str, Any] | None:
        return cast('dict[str, Any] | None', self._with_steps(
            lambda: self._update(pk, values, expected), lambda record: record))

    def get_many(self, pks: builtins.list[Any]) -> builtins.list[dict[str, Any]]:
        return [self._record(instance) for instance in self._rows().filter(
            **{f'{self._pk}__in': held(pks, *self._holds(self.resource.pk.name))})]

    def write_many(self, writes: builtins.list[Write]) -> builtins.list[Any]:
        with transaction.atomic(using=self.queryset.db):
            done: list[Any] = []
            created: dict[int, Any] = {}
            for write in writes:
                with write.named():
                    if write.kind == 'create' and self._steps and not write.steps:
                        self._refuse(write)
                        created[len(done)] = self._insert(write.values)
                        done.append(None)
                    else:
                        done.append(self._write(write))
            if created:
                # What they are answered with is in other records: read for all
                # of them at once, and not one by one as each is created.
                prefetch_related_objects(builtins.list(created.values()), *self._steps)
                for index, instance in created.items():
                    done[index] = self._record(instance)
            return done

    def _refuse(self, write: Write) -> None:
        refused = self.check(write.values, write.pk)
        if refused:
            raise InvalidInput(refused)

    def _write(self, write: Write) -> Any:
        if write.kind != 'delete':
            self._refuse(write)
        if write.kind == 'create':
            return self._create(write.values, write.steps)
        done = (self._delete(write.pk, write.steps) if write.kind == 'delete' else
                self._with_steps(lambda: self._update(write.pk, write.values, write.expected),
                                 lambda record: record, write.steps))
        if not done and write.expected is not None:
            raise Conflict(f'{self.resource.name} {write.pk} was deleted since it was read')
        return done or None

    def _update(self, pk: Any, values: dict[str, Any],
                expected: dict[str, Any] | None) -> dict[str, Any] | None:
        if expected:
            return self._update_if_unchanged(pk, values, expected)
        instance = self._one(pk)
        if instance is None:
            return None
        for name, value in self._column_values(values).items():
            setattr(instance, name, value)
        self._written(lambda: instance, lambda: self._save(instance))
        return self._record(instance)

    def _update_if_unchanged(self, pk: Any, values: dict[str, Any],
                             expected: dict[str, Any]) -> dict[str, Any] | None:
        """``UPDATE ... WHERE pk AND <what was read>``, as one statement.

        ``QuerySet.update()`` and not ``save()``: reading the row, comparing
        in Python and saving leaves a window between the two that only a row
        lock closes, and SQLite has none (``select_for_update`` is a no-op
        there). The cost is that ``save()``, its signals and an overridden
        ``_save`` do not run for an action's write; ``auto_now`` columns are
        set here as ``save()`` would. Lists and messages (``JSONField``) are
        left out of the condition, as in every store.

        A value of another record cannot be in the condition either: with a
        join, the statement becomes ``WHERE id IN (SELECT ...)``, and
        PostgreSQL does not ask the subquery again after waiting for another
        write, which is then lost. So it is compared here, just before, and
        the condition is that the record still refers to the same one.
        """
        held: dict[str, Any] = {}
        joined: dict[_Source, Any] = {}
        for name, value in expected.items():
            source = self._sources[name]
            if self.resource.field(name).stored_as_json:
                continue
            if source.relations:
                joined[source] = value
            else:
                held[source.lookup] = value
        given_back = [name for name in values if name in self.read_elsewhere]
        if joined or given_back:
            instance = self._one(pk)
            if instance is None:
                return None
            # An action may answer the whole record it was shown. Another
            # record's value, as it is there, is nothing to store.
            values = {name: value for name, value in values.items()
                      if name not in given_back or value != self._stored(
                          self.resource.field(name), self._sources[name].of(instance))}
            if any(source.of(instance) != value for source, value in joined.items()):
                raise Conflict(f'{self.resource.name} {pk} changed since it was read')
            held.update({source.anchor: getattr(instance, source.anchor)
                         for source in joined if source.anchor is not None})
        columns = self._column_values(values)
        for field in self.model._meta.concrete_fields:
            if getattr(field, 'auto_now', False) and field.attname not in columns:
                columns[field.attname] = django_now()
        condition: dict[str, Any] = {self._pk: pk}
        for column, value in held.items():
            if value is None:
                condition[f'{column}__isnull'] = True
            else:
                condition[column] = value
        found = self.queryset.all().filter(**condition)

        def as_written() -> Any:
            instance = self._one(pk)
            for column, value in columns.items() if instance is not None else ():
                setattr(instance, column, value)
            return instance

        # With nothing to set, update() runs no query and answers 0, which
        # would read as a conflict nobody caused.
        if not (self._written(as_written, lambda: found.update(**columns)) if columns
                else found.exists()):
            if self._one(pk) is None:
                return None
            raise Conflict(f'{self.resource.name} {pk} changed since it was read')
        return self.get(pk)

    def delete(self, pk: Any) -> bool:
        return self._delete(pk)

    def _delete(self, pk: Any,
                steps: builtins.list[Callable[[Any, Any], Any]] | None = None) -> bool:
        before: list[dict[str, Any]] = []

        def write() -> bool:
            instance = self._one(pk)
            if instance is None:
                return False
            # As it was, for the steps: after delete() it has no key.
            before.append(self._record(instance))
            try:
                with transaction.atomic(using=self.queryset.db):
                    instance.delete()
            except IntegrityError as error:         # PROTECT and RESTRICT are ones too
                raise StillReferenced(f'{self.resource.name} {pk} was not deleted: other '
                                      f'records point at it') from error
            return True
        return bool(self._with_steps(write, lambda deleted: before[0] if deleted else None,
                                     steps))

    # builtins.list: in this class `list` is the method.
    def check(self, values: dict[str, Any],
              pk: Any = None) -> dict[str, builtins.list[str]]:
        # Uniqueness is a refusal of the request, not a server error: asked
        # before saving, as DRF's validators did, and answered with a 400.
        # What a column cannot hold first: the database refuses to be asked
        # whether it is taken.
        refused = self._not_held(values)
        instance = self._one(pk) if pk is not None else None
        if instance is None:
            instance = self.model()
        for name, value in self._column_values(values).items():
            setattr(instance, name, value)
        sent = {self._sources[name].column.name if name in self._sources else name
                for name in values if name not in refused}
        unchecked = [f.name for f in self.model._meta.fields if f.name not in sent]
        try:
            instance.validate_unique(exclude=unchecked)
        except DjangoValidationError as error:
            return {**self._refusals(error), **refused}
        return refused

    def _not_held(self, values: Mapping[str, Any]) -> dict[str, builtins.list[str]]:
        """What the columns could not hold of what a client sent, by field.

        Only what a client may write: a value the service sets is not the
        client's to correct, and a 400 would blame it.
        """
        refused: dict[str, builtins.list[str]] = {}
        for spec in self.resource.fields:
            value = values.get(spec.name)
            if value is None or spec.read_only:
                continue
            column = self._sources[spec.name].column
            between, nul = self._holds(spec.name)
            if spec.stored_as_json:
                problems = not_held(to_wire(spec, value), nul=nul)
            elif column.is_relation:
                # _base_manager, as the database's own check: every row, also
                # those a default manager hides.
                target = column.related_model
                problems = not_held(value, between=between, nul=nul) or (
                    [] if target._base_manager.using(self.queryset.db).filter(
                        **{column.target_field.name: value}).exists()
                    else [f'no {spec.ref} has the key {value}'])
            elif spec.type is decimal.Decimal:
                problems = _too_wide(column, value)
            else:
                # A TextField's max_length is its form's, not its column's.
                text = column.get_internal_type() == 'TextField'
                problems = not_held(value, between=between, nul=nul,
                                    longest=None if text else column.max_length)
            if problems:
                refused[spec.name] = problems
        return refused

    def _refusals(self, error: DjangoValidationError) -> dict[str, builtins.list[str]]:
        """A model's own refusal, by contract field.

        What it says of a column that is not in the contract, or of the record
        as a whole, goes under ``non_field_errors``: the caller knows no other
        name for it.
        """
        by_name = (error.message_dict if hasattr(error, 'error_dict')
                   else {'': error.messages})
        # By the model's name for it, which is the only one the model says. Where
        # two fields share a column, by the one that writes it.
        known = {source.column.name: name for name, source in sorted(
            self._sources.items(), key=lambda each: not self.resource.field(each[0]).read_only)
            if source.own}
        refused: dict[str, builtins.list[str]] = {}
        for name, messages in by_name.items():
            refused.setdefault(known.get(name, 'non_field_errors'), []).extend(
                str(message) for message in messages)
        return refused

    def _written(self, instance_of: Callable[[], Any], write: Callable[[], Any]) -> Any:
        """``write()``, with what the model or the database refuses as a 400.

        A ``ValidationError`` is the model's ``save()`` saying no. An
        ``IntegrityError`` may be a value already taken: ``Meta.constraints``
        are not asked before, because what they compare can be filled by
        ``save()`` itself (the tenant of the request), and two requests at
        once can both pass a question asked before. So the instance that was being
        written, ``instance_of()``, is asked afterwards which rule it breaks. If it
        knows of none, the error is not the client's and goes on as it was.
        """
        try:
            # Its own transaction, or a savepoint of the one that is open:
            # PostgreSQL answers nothing more in one where a statement failed.
            with transaction.atomic(using=router.db_for_write(self.model)):
                return write()
        except DjangoValidationError as error:
            raise InvalidInput(self._refusals(error)) from error
        except IntegrityError as error:
            instance = instance_of()
            if instance is None:
                raise
            try:
                instance.validate_unique()
                instance.validate_constraints()
            except DjangoValidationError as refusal:
                raise InvalidInput(self._refusals(refusal)) from error
            raise

    def _save(self, instance: Any) -> None:
        instance.save()


# --- THE VIEWS: A DRF SHELL OVER THE HANDLER -------------------------------------


class _BodyTooLarge(APIException):
    status_code = 413
    default_code = 'body_too_large'


class _ContractViewSet(viewsets.ViewSet):
    """Turns a DRF request into a handler call, and the result into a response.

    A ``ViewSet`` and not a bare view so that the project's ``REST_FRAMEWORK``
    authentication, permissions and throttling apply unchanged.
    """

    # Set on each subclass by _viewset(); None only on this base.
    contract_handler: ResourceHandler = cast(ResourceHandler, None)
    contract_service: ServiceSpec = cast(ServiceSpec, None)
    contract_limiter: Limiter | None = None
    # JSON both ways: the binding is JSON, and a browsable HTML page or a
    # form-encoded body is not something a client of it sends or reads.
    renderer_classes = [JSONRenderer]
    parser_classes = [JSONParser]

    def _key(self, kwargs: Mapping[str, Any]) -> Any:
        return kwargs[self.contract_handler.resource.pk.name]

    def initial(self, request: Any, *args: Any, **kwargs: Any) -> None:
        # Before anything reads the body: a declared length over the limit is
        # answered 413 as at every other door. Django's own
        # DATA_UPLOAD_MAX_MEMORY_SIZE still bounds what it reads.
        from .serving import declared_too_large, max_body_size
        limit = max_body_size()
        if declared_too_large(request.META.get('CONTENT_LENGTH'), limit):
            raise _BodyTooLarge(f'The request body is larger than {limit} bytes, the most '
                                f'this service reads.')
        super().initial(request, *args, **kwargs)
        # DRF authenticates in initial(); the handler runs after it, inside
        # dispatch, so the caller is known by then and cleared by
        # finalize_response(), which dispatch() reaches on every path.
        self._caller_token: Token[str | None] = set_caller(_caller(request))
        if self.contract_handler.usage is not None:
            self.contract_handler.usage.told(request.headers.get(READS_HEADER))
        if self.contract_limiter is not None:
            run_blocking(self.contract_limiter.admit())
        if request.method not in ('PUT', 'PATCH'):
            only_updates(request.headers)

    def finalize_response(self, request: Any, response: Any, *args: Any, **kwargs: Any) -> Any:
        token = self.__dict__.pop('_caller_token', None)
        if token is not None:
            if self.contract_handler.usage is not None:
                run_blocking(self.contract_handler.usage.flush())
            reset_caller(token)
        response = super().finalize_response(request, response, *args, **kwargs)
        for name, value in deprecation_headers(self.contract_service):
            response[name] = value
        return response

    def list(self, request: Any, **kwargs: Any) -> Any:
        query = parse_list(self.contract_handler.resource,
                           request.query_params.lists())
        page = self.contract_handler.list(query)
        url = request.build_absolute_uri()
        for name in ('limit', 'offset', 'cursor'):
            url = remove_query_param(url, name)

        def link(place: dict[str, Any]) -> str:
            at = url
            for name, value in place.items():
                at = replace_query_param(at, name, value)
            return at
        return Response(page.body(link))

    def retrieve(self, request: Any, **kwargs: Any) -> Any:
        return Response(self.contract_handler.get(self._key(kwargs)))

    def create(self, request: Any, **kwargs: Any) -> Any:
        return Response(self.contract_handler.create(request.data, **_once(request)),
                        status=201)

    def batch(self, request: Any, batch_of: str, **kwargs: Any) -> Any:
        answer = self.contract_handler.batch(batch_of, request.data, **_once(request))
        if answer is None:
            return Response(status=204)
        return Response(answer, status=201 if batch_of == 'create' else 200)

    def update(self, request: Any, **kwargs: Any) -> Any:
        return Response(self.contract_handler.update(
            self._key(kwargs), request.data,
            if_unchanged=request.headers.get(UNCHANGED_HEADER)))

    def partial_update(self, request: Any, **kwargs: Any) -> Any:
        return Response(self.contract_handler.update(self._key(kwargs), request.data,
                                                     partial=True,
                                                     if_unchanged=request.headers.get(
                                                         UNCHANGED_HEADER)))

    def destroy(self, request: Any, **kwargs: Any) -> Any:
        self.contract_handler.delete(self._key(kwargs))
        return Response(status=204)

    def act(self, request: Any, action_name: str, **kwargs: Any) -> Any:
        result = self.contract_handler.act(self._key(kwargs), action_name,
                                           request.data if request.body else None,
                                           **_once(request))
        return Response(status=204) if result is None else Response(result)

    def act_on_collection(self, request: Any, action_name: str, **kwargs: Any) -> Any:
        result = self.contract_handler.act(None, action_name,
                                           request.data if request.body else None,
                                           **_once(request))
        return Response(status=204) if result is None else Response(result)

    def handle_exception(self, exc: Exception) -> Any:
        if isinstance(exc, (InvalidInput, QueryRefused)):
            return Response(exc.errors, status=400)
        if isinstance(exc, NotFound):
            return Response({'detail': str(exc)}, status=404)
        if isinstance(exc, HandlerError):
            return Response(exc.body(), status=exc.status,
                            headers=dict(refusal_headers(exc)))
        return super().handle_exception(exc)


def _caller(request: Any) -> str | None:
    """Who is calling: the key id that signed the request
    (``RemoteSignatureMiddleware``), else the user DRF authenticated, as text;
    or ``None``."""
    caller = getattr(request, 'signed_by', None)
    user = getattr(request, 'user', None)
    if caller is None and getattr(user, 'is_authenticated', False):
        caller = getattr(user, 'pk', None) or str(user)
    return None if caller is None else str(caller)


def _once(request: Any) -> dict[str, Any]:
    """A write's ``Idempotency-Key`` and its caller."""
    return {'idempotency_key': request.headers.get('Idempotency-Key'),
            'caller': _caller(request)}


def _viewset(resource: ResourceSpec, queryset: Any,
             actions: Mapping[str, Callable[..., Any]] | None = None,
             service: ServiceSpec | None = None,
             hooks: Mapping[str, Callable[..., Any]] | None = None,
             idempotency: Any = None,
             scope: Mapping[str, Callable[[], Any]] | None = None,
             limiter: Limiter | None = None,
             usage: Usage | None = None,
             sources: Mapping[str, str] | None = None) -> type[_ContractViewSet]:
    handler = ResourceHandler(resource, DjangoStore(resource, queryset, sources), actions=actions,
                              hooks=hooks, idempotency=idempotency, scope=scope, usage=usage)
    if handler.asynchronous:
        raise ConfigurationError(
            f'{resource.name} cannot be served by serve(): '
            f'{", ".join(handler.asynchronous)} '
            f'{"is" if len(handler.asynchronous) == 1 else "are"} asynchronous, and a DRF '
            f'view has no event loop to await them on. Serve the contract with '
            f'asgi_app() or contract_router(), or make them plain functions')
    return type(f'{resource.name}ContractViewSet', (_ContractViewSet,),
                {'contract_handler': handler, 'contract_service': service,
                 'contract_limiter': limiter})
