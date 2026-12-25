"""The client a contract generates: the ORM's query API, typed, without Django.

::

    catalog = client(Catalog)              # its URL from REMOTE_SERVICES['catalog']
    cheap = catalog.Product.objects.filter(price__lt=Decimal('10'))
    for product in cheap:                 # each one a Catalog.Product record
        product.price                      # a Decimal, not a string
    catalog.Product.get(7)                 # by key, at the item URL
    catalog.Product.create(name='axle', price=Decimal('2.50'))

Nothing is generated as code: the records are instances of the resource the
contract declares (``Catalog.Product``), so an editor and a type checker
know their fields from the declaration itself. They are also records of a
:class:`~remote_framework.remote_model.RemoteModel` bound to this client, so
they save and act on themselves::

    product = catalog.Product.get(7)
    product.price = Decimal('2.75')
    product.save()                          # PATCH {"price": "2.75"}

Three things a hand-written ``RemoteModel`` cannot do:

- **A query the contract does not allow fails before it leaves**, with the
  message the server would give: ``filter(name__startswith=...)`` on a field
  that only declares ``icontains`` raises :class:`InvalidFilter` with no
  request made.
- **Values come back as their types.** A ``Decimal`` from its string, a
  ``datetime`` with its offset, a ``UUID``.
- **The service's own configuration**, from ``REMOTE_SERVICES[name]``:
  URL, credential, signing key.

The transport, the policy and the binding are the HTTP backend's. A fake
(:func:`remote_framework.testing.fake`) hands out a client of its own with
``Fake.client()``.
"""

from __future__ import annotations

import functools
import sys
import types
import warnings
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, TypeVar, cast, overload

from .binding.rest import comparable, parse_value
from .contract import (
    FieldSpec,
    ServiceSpec,
    _is_value_of,
    constraint_problem,
    contract_of,
    count_problem,
    error_class,
    message_class,
)
from .exceptions import (
    ConfigurationError,
    InvalidFilter,
    ObjectDoesNotExist,
    RemoteNotFound,
    RemoteValidationError,
)
from .openapi import collection_path, filter_parameters
from .query import RemoteQuerySet
from .querystring import MatchesNothing, encode_filters
from .related import Relation, attach, relations, service_name, wanted
from .security import redact_structure
from .usage import tells_reads_of

if TYPE_CHECKING:
    from .backends.http import HttpBackend
    from .config import ServiceSettings
    from .contract import ActionSpec, DomainError, ErrorSpec, MessageSpec, ResourceSpec
    from .typed import TypedClient

    _C = TypeVar('_C', bound=TypedClient)

_T = TypeVar('_T')


def _from_wire(spec: FieldSpec, value: Any) -> Any:
    """A value from a response, as its contract type."""
    if value is None:
        return None
    if spec.many:
        return [_one_from_wire(spec, item) for item in value]
    return _one_from_wire(spec, value)


def _one_from_wire(spec: FieldSpec, value: Any) -> Any:
    if spec.message is not None:
        # An instance of the declared Message, as a record is one of its
        # Resource: `order.lines[0].quantity`.
        values = {field.name: _from_wire(field, value.get(field.name))
                  for field in spec.message.fields}
        return _value_class(spec.message)(**values)
    if spec.type in (bool, int, float, str):
        return value
    return parse_value(spec, str(value))


def business_error(errors: Iterable[ErrorSpec], status: int, body: Any) -> DomainError | None:
    """The declared error an answer is, or ``None`` when it is none of ``errors``.

    By its code alone. ``None`` too for values that do not read as the contract
    says: the caller then gets the error by status, with the body in it, rather
    than one with values that are not what its annotations promise.
    """
    if not isinstance(body, dict):
        return None
    spec = next((e for e in errors if e.code == body.get('code')), None)
    if spec is None:
        return None
    data = body.get('data')
    data = data if isinstance(data, dict) else {}
    try:
        values = {field.name: _from_wire(field, data.get(field.name)) for field in spec.fields}
    except (TypeError, ValueError, AttributeError):
        return None
    detail = body.get('detail')
    error = error_class(spec)(detail if isinstance(detail, str) else '', **values)
    error.status_code, error.response_data = status, redact_structure(body)
    return error


_VALUE_CLASSES: dict[MessageSpec, type] = {}


def _value_class(message: MessageSpec) -> type:
    """The class a message is answered as: its declaration, or for one read
    from OpenAPI a plain class with its fields."""
    declared = message_class(message)
    if declared is not None:
        return declared
    if message not in _VALUE_CLASSES:
        def __init__(self: Any, **values: Any) -> None:
            for field in message.fields:
                setattr(self, field.name, values.get(field.name))

        def as_dict(self: Any) -> dict[str, Any]:
            from .contract import _plain
            return {field.name: _plain(getattr(self, field.name)) for field in message.fields}

        _VALUE_CLASSES[message] = type(message.name, (), {
            '__init__': __init__, 'as_dict': as_dict, '__remote_message__': True,
            '__eq__': lambda self, other: type(other) is type(self)
            and other.as_dict() == self.as_dict(),
            '__hash__': None, '__repr__': lambda self: f'<{message.name}>'})
    return _VALUE_CLASSES[message]


class _ResourceModel:
    """What :class:`~remote_framework.query.RemoteQuerySet` and the HTTP
    backend need from a "model", for one resource of a contract.

    Called with a record as it came off the wire, it returns a record of the
    resource class, with every value in its contract type.
    """

    # Set by RecordManager on a model's adapter; ContractQuerySet reads it
    # with getattr, since a client's own adapter has none.
    DoesNotExist: type[Exception]

    def __init__(self, service: ServiceSpec, resource: ResourceSpec,
                 declaration: Callable[..., Any]) -> None:
        self.resource = resource
        self.remote_contract = service
        self.declaration = declaration
        self.__name__ = resource.name
        self._endpoint = collection_path(service, resource).lstrip('/')
        self._meta = types.SimpleNamespace(object_name=resource.name,
                                           pk=types.SimpleNamespace(name=resource.pk.name))

    @property
    def record_class(self) -> Any:
        """The class of the records: a model's ``_loaded`` is a method of it."""
        return getattr(self.declaration, '__self__', self.declaration)

    def __call__(self, **wire: Any) -> Any:
        values = {spec.name: _from_wire(spec, wire.get(spec.name))
                  for spec in self.resource.fields}
        return self.declaration(**values)

    def get_remote_endpoint(self) -> str:
        return self._endpoint

    def get_remote_base_url(self) -> None:
        return None


def _refuse_out_of_bounds(subject: str, specs: Iterable[FieldSpec],
                          values: Mapping[str, Any]) -> None:
    """Raise :class:`RemoteValidationError` before sending a value the contract rules out.

    Only what the contract can judge from here: an enumeration's choices and
    a field's bounds, lengths and pattern, on values of the declared type. A
    value of another type is left for the service to refuse, which it does
    in its own words. ``status_code`` is ``None``: nothing was sent.
    """
    errors: dict[str, list[str]] = {}
    for spec in specs:
        problem = _out_of_bounds(spec, values.get(spec.name))
        if problem:
            errors[spec.name] = [problem]
    _refuse(subject, errors)


def _refuse(subject: str, errors: dict[str, list[str]]) -> None:
    if errors:
        raise RemoteValidationError(
            f'{subject}: not sent, the contract rules out '
            + '; '.join(f'{name} ({messages[0]})' for name, messages in errors.items()),
            response_data=errors)


def _out_of_bounds(spec: FieldSpec, value: Any) -> str | None:
    """Why the contract rules ``value`` out, judged from here, or ``None``."""
    if value is None:
        return None
    if spec.many and isinstance(value, (list, tuple)):
        counted = count_problem(spec, len(value))
        if counted:
            return counted
    items = value if spec.many and isinstance(value, (list, tuple)) else [value]
    for index, item in enumerate(items):
        if spec.message is not None:
            # Inside a message too: a line with quantity=0 never leaves.
            if hasattr(item, 'as_dict'):
                item = item.as_dict()
            if not isinstance(item, dict):
                continue
            declared = {field.name for field in spec.message.fields}
            inner = [f'{name}: not a field of {spec.message.name}' for name in item
                     if name not in declared]
            inner += [f'{field.name}: {problem}' for field in spec.message.fields
                     for problem in [_out_of_bounds(field, item.get(field.name))] if problem]
            if inner:
                return (f'element {index}: ' if spec.many else '') + '; '.join(inner)
            continue
        if not (spec.constrained or spec.choices) or not _is_value_of(spec.type, item):
            continue
        problem = ('not one of the choices the contract lists'
                   if spec.choices and item not in spec.choices
                   else constraint_problem(spec, item))
        if problem:
            return problem
    return None


def _keyed(idempotency_key: str | None) -> dict[str, str]:
    # Passed only when given: a backend written before idempotency keys still serves
    # every call that does not ask for a key.
    return {} if idempotency_key is None else {'idempotency_key': idempotency_key}


_WARNED: set[tuple[str, str]] = set()


#: The longest condition an update carries: servers and proxies cap what all the
#: headers of a request may take, many of them at 8 KB.
MAX_CONDITION = 4096


def on_condition(resource: ResourceSpec,
                 if_unchanged: Mapping[str, Any] | None) -> dict[str, str]:
    """``if_unchanged=`` for the backend: the values as they travel, or nothing."""
    from .codec import dumps
    from .handler import to_wire
    if if_unchanged is None:
        return {}
    if not if_unchanged:
        # An empty one would write whatever the record holds.
        raise ValueError('if_unchanged={} names no field: give the value read of each one '
                         'the update was decided on')
    _refuse(resource.name, comparable(resource, if_unchanged))
    text = dumps({name: to_wire(resource.field(name), value)
                  for name, value in if_unchanged.items()}, sort_keys=True)
    if len(text) > MAX_CONDITION:
        raise ValueError(f'if_unchanged= takes {len(text)} bytes and travels in a header: '
                         f'name only the fields the update was decided on')
    return {'if_unchanged': text}


def _warn_deprecated(resource: ResourceSpec, names: Iterable[str]) -> None:
    """Say once per process that a deprecated field is still being used."""
    for name in names:
        try:
            spec = resource.field(name)
        except KeyError:
            continue
        if spec.deprecated and (resource.name, name) not in _WARNED:
            _WARNED.add((resource.name, name))
            warnings.warn(f'{resource.name}.{name} is deprecated: {spec.deprecated}',
                          DeprecationWarning, stacklevel=4)


def checked_action(resource: ResourceSpec, name: str,
                   params: Mapping[str, Any] | None) -> ActionSpec:
    """The ``ActionSpec`` of ``name``, once ``params`` are what it takes, or only
    that it exists for ``None``.

    Unknown or missing parameters are :class:`InvalidFilter`, and a value the
    contract rules out is :class:`RemoteValidationError`, both before any
    request. The generated client and ``RemoteModel(contract=...)`` share it.
    """
    try:
        spec = resource.action(name)
    except KeyError:
        raise InvalidFilter(
            f"{resource.name} has no action {name!r}; it has "
            f"{', '.join(a.name for a in resource.actions) or 'none'}")
    if params is None:
        return spec
    declared = {param.name for param in spec.params}
    unknown = sorted(set(params) - declared)
    missing = [p.name for p in spec.params if p.required and p.name not in params]
    if unknown or missing:
        raise InvalidFilter(
            f"{resource.name}.{name}() takes {', '.join(sorted(declared)) or 'nothing'}"
            + (f"; unknown: {', '.join(unknown)}" if unknown else '')
            + (f"; missing: {', '.join(missing)}" if missing else ''))
    _refuse_out_of_bounds(f'{resource.name}.{name}()', spec.params, params)
    return spec


def acted(model: Callable[..., Any], spec: ActionSpec, result: Any) -> Any:
    """An action's answer as the caller gets it: a record of ``model``, the
    declared message, or ``None``."""
    if spec.returns == 'nothing' or not isinstance(result, dict):
        return None
    if spec.message is not None:
        return _from_wire(FieldSpec(name=spec.name, type=spec.message), result)
    return model(**result)


def require(resource: ResourceSpec, operation: str) -> None:
    """:class:`InvalidFilter` unless the contract allows ``operation``."""
    if operation not in resource.operations:
        raise InvalidFilter(
            f"{resource.name} does not allow '{operation}'; it allows "
            f"{', '.join(resource.operations)}")


def refuse_unwritable(resource: ResourceSpec, values: Mapping[str, Any]) -> None:
    """:class:`RemoteValidationError` for a value the contract rules out in a write,
    and for a name it does not declare."""
    _refuse(resource.name, {name: [f'not a field of {resource.name}']
                            for name in values
                            if name not in {spec.name for spec in resource.fields}})
    # Read-only fields are ignored by the service, so not judged here.
    _refuse_out_of_bounds(resource.name, [f for f in resource.fields if not f.read_only],
                          values)


#: Keys in one request of ``in_bulk()``: a hundred UUIDs are under 4 KB of URL.
KEYS_PER_REQUEST = 100


def _asking(model: Any, fresh: bool) -> dict[str, bool]:
    """``fresh=True`` for a backend's read, only where there is something to skip: a
    backend of your own need not know the word."""
    return {'fresh': True} if fresh and model.resource.cache is not None else {}


def _nth(key: str | None, index: int) -> str | None:
    """The key of the request that starts at record ``index`` of a call."""
    return None if key is None else f'{key}-{index}'


def _numbered(key: str | None,
              records: Iterable[_T]) -> Iterator[tuple[str | None, _T]]:
    return ((_nth(key, index), record) for index, record in enumerate(records))


def _without(values: Mapping[str, Any], name: str) -> dict[str, Any]:
    return {key: value for key, value in values.items() if key != name}


def _batches(items: list[Any], size: int) -> Iterator[tuple[int, list[Any]]]:
    """``(index of its first, items)`` for each request: at most ``size`` of them,
    and under the largest body a service reads, or it would answer 413.

    The same items are always cut at the same places, which is what lets a
    call with an ``idempotency_key`` be made again.
    """
    from .codec import dumps
    from .serving import max_body_size
    most = (max_body_size() or 1048576) - 64         # what goes around the items
    start = held = 0
    for index, item in enumerate(items):
        # Over what travels, which escapes less: never under.
        length = len(dumps(item).encode()) + 2
        if index > start and (index - start >= size or held + length > most):
            yield start, items[start:index]
            start, held = index, 0
        held += length
    if items:
        yield start, items[start:]


def _written(resource: ResourceSpec, obj: Any) -> dict[str, Any]:
    """What creating ``obj`` sends: a dict of values, a record, or a model's."""
    if isinstance(obj, Mapping):
        return dict(obj)
    if hasattr(obj, '_get_serializable_data'):      # a Django RemoteModel
        return obj._get_serializable_data()
    if hasattr(obj, '_to_send') and not obj._remote_saved:
        return obj._to_send()
    if hasattr(obj, 'as_dict'):
        values = obj.as_dict()
        # A write-only field reads back as None, which is not its value.
        return {spec.name: values[spec.name] for spec in resource.fields
                if spec.name in values and not spec.read_only
                and not (spec.write_only and values[spec.name] is None)}
    raise TypeError(f'{resource.name}: {type(obj).__name__} is neither a dict of values nor '
                    f'a record')


class ContractQuerySet(RemoteQuerySet):
    """A queryset that knows what the contract allows, and checks it first."""

    _searching: bool
    _fresh = False
    _related: Mapping[str, Relation] = types.MappingProxyType({})
    #: What the relations of the records kept here gave, so that going over
    #: them twice asks once, as for the records themselves.
    _found: Mapping[str, Mapping[Any, Any]] | None = None

    def search(self, *terms: object) -> ContractQuerySet:
        """Records where every word appears in some ``searchable`` field.

        ``catalog.Product.objects.search('hammer steel')``; terms of
        several calls add up. Refused before the request on a resource with
        no searchable field. The server always accepted ``?search=``; the
        client had no way to send it.
        """
        resource = self.model.resource
        searched = [spec.name for spec in resource.fields if spec.searchable]
        if not searched:
            raise InvalidFilter(f'{resource.name} has no searchable field')
        words = [word for term in terms for word in str(term).split()]
        clone = self._clone()
        if words:
            previous = clone._filters.get('search')
            clone._filters['search'] = ' '.join(([previous] if previous else []) + words)
            clone._searching = True
        return clone

    def _clone(self) -> ContractQuerySet:
        clone = super()._clone()
        clone._searching = getattr(self, '_searching', False)
        clone._related = self._related
        clone._fresh = self._fresh
        return clone

    def fresh(self) -> ContractQuerySet:
        """The same records, asked of the service even where its contract has
        ``cache=`` and this client read them a moment ago."""
        clone = self._clone()
        clone._fresh = True
        return clone

    def _asking(self) -> dict[str, Any]:
        return _asking(self.model, self._fresh)

    # --- records of another resource ---

    def with_related(self, **resources: Any) -> ContractQuerySet:
        """The same records, each with those it refers to, read all at once.

        ::

            orders = shop.Order.objects.with_related(product=catalog.Product)
            for order in orders:
                order.related['product'].name

        Each name is a field with ``ref=`` in the contract, and its value the
        resource it refers to, in whichever service: from its client, a
        ``RemoteModel`` or a queryset of either, which may have filters and a
        ``with_related()`` of its own. ``related`` holds ``None`` for a null
        key and for a record that does not exist or the caller may not see.

        A key inside a list is reached with ``__``, and gives the records by
        key: ``with_related(lines__product=catalog.Product)`` and then
        ``order.related['lines__product'][line.product]``.

        That is one more request for every hundred different keys of a
        resource, not one per record. If its service fails, so does the query.
        """
        clone = self._clone()
        clone._related = {**self._related, **relations(
            self.model.resource, service_name(self.model),
            getattr(self.model, 'record_class', self.model), resources)}
        return clone

    def _gives_records(self) -> bool:
        return (not self._raw_mode and self._values_fields is None
                and self._values_list_fields is None)

    def _record(self, item: dict[str, Any]) -> Any:
        return self._beside([super()._record(item)])[0]

    def _beside(self, records: list[Any], keep: bool = False) -> list[Any]:
        """``records``, with what they refer to; ``keep`` for the ones kept here."""
        if not self._related:
            return records
        found = self._found if keep else None
        if found is None:
            found = {}
            for group, keys in wanted(self._related.values(), records):
                there = group[0].target.in_bulk(keys)
                found.update({relation.path: there for relation in group})
            if keep:
                self._found = found
        attach(records, self._related.values(), found)
        return records

    async def _abeside(self, records: list[Any], keep: bool = False) -> list[Any]:
        """:meth:`_beside`, awaited."""
        if not self._related:
            return records
        found = self._found if keep else None
        if found is None:
            found = {}
            for group, keys in wanted(self._related.values(), records):
                there = await group[0].target.ain_bulk(keys)
                found.update({relation.path: there for relation in group})
            if keep:
                self._found = found
        attach(records, self._related.values(), found)
        return records

    def _models(self, items: list[dict[str, Any]]) -> list[Any]:
        if not self._gives_records():
            raise InvalidFilter('with_related() leaves what it loads in each record, and '
                                'values(), values_list() and raw() give none')
        return [self._materialise(item) for item in items]

    def _answered(self, items: list[dict[str, Any]]) -> Iterator[Any]:
        if not self._related:
            return super()._answered(items)
        return iter(self._beside(self._models(items), keep=items is self._cached_raw))

    async def _aanswered(self, items: list[dict[str, Any]]) -> AsyncIterator[Any]:
        records = (await self._abeside(self._models(items), keep=items is self._cached_raw)
                   if self._related else map(self._materialise, items))
        for record in records:
            yield record

    def _alone(self) -> ContractQuerySet:
        """The same records without what they refer to, for their keys, and as they
        are now: a write goes to what is there."""
        clone = self.fresh()
        clone._related = {}
        clone._cached_raw = self._cached_raw
        return clone

    def create(self, **values: Any) -> Any:
        """A new record, refused before the request if the contract rules it out."""
        resource = self.model.resource
        require(resource, 'create')
        _warn_deprecated(resource, values)
        refuse_unwritable(resource, values)
        return super().create(**values)

    def bulk_create(self, objs: Iterable[Any], batch_size: int | None = None, *,
                    idempotency_key: str | None = None) -> list[Any]:
        """The records the service creates from ``objs``, in their order.

        Each is a dict of values, a record of the resource, or a model not yet
        saved. All are checked against the contract before any is sent.

        A resource with ``batch=`` in its contract gets them that many to a
        request (``batch_size`` if it is fewer), and each request creates all
        of its records or none. Any other gets one request per record. Either
        way an error stops there, with the requests before it done, and with
        an ``idempotency_key`` the call can be made again whole, with the same
        records and ``batch_size``, and only creates what was left.
        """
        records, size = self._to_create(objs), self._together(batch_size)
        if size is None:
            return [self._backend.create(self.model, values, **_keyed(key))
                    for key, values in _numbered(idempotency_key, records)]
        return [record for at, batch in _batches(records, size)
                for record in self._created(self._backend.batch(
                    self.model, 'create', batch, **_keyed(_nth(idempotency_key, at))))]

    async def abulk_create(self, objs: Iterable[Any], batch_size: int | None = None, *,
                           idempotency_key: str | None = None) -> list[Any]:
        """:meth:`bulk_create`, awaited."""
        records, size = self._to_create(objs), self._together(batch_size)
        if size is None:
            return [await self._backend.acreate(self.model, values, **_keyed(key))
                    for key, values in _numbered(idempotency_key, records)]
        return [record for at, batch in _batches(records, size)
                for record in self._created(await self._backend.abatch(
                    self.model, 'create', batch, **_keyed(_nth(idempotency_key, at))))]

    def _created(self, answer: Mapping[str, Any]) -> list[Any]:
        return [self.model(**record) for record in answer['records']]

    def _together(self, batch_size: int | None) -> int | None:
        return self._many_at_once(self.model.resource.batch, batch_size)

    def _many_at_once(self, most: int | None, batch_size: int | None) -> int | None:
        """How many records go in one request, or ``None`` for one request each."""
        if batch_size is not None and batch_size < 1:
            raise ValueError(f'batch_size={batch_size}: at least one record at a time')
        if most is None or not hasattr(self._backend, 'batch'):
            return None
        return most if batch_size is None else min(batch_size, most)

    def _to_create(self, objs: Iterable[Any]) -> list[dict[str, Any]]:
        require(self.model.resource, 'create')
        records = [_written(self.model.resource, obj) for obj in objs]
        self._refuse_any(records)
        return records

    def _refuse_any(self, records: Iterable[Mapping[str, Any]]) -> None:
        """Refuse all of ``records`` for what the contract rules out in any."""
        resource = self.model.resource
        errors: dict[str, list[str]] = {}
        for index, values in enumerate(records):
            _warn_deprecated(resource, values)
            try:
                refuse_unwritable(resource, values)
            except RemoteValidationError as error:
                errors.update({f'record {index}: {name}': messages
                               for name, messages in error.error_dict.items()})
        _refuse(resource.name, errors)

    # --- an action on many ---

    def bulk_act(self, name: str, items: Iterable[Mapping[str, Any]],
                 batch_size: int | None = None, *,
                 idempotency_key: str | None = None) -> list[Any] | None:
        """Run the action ``name`` on many records: what it answers for each, in
        their order, or ``None`` for an action that answers nothing.

        Each of ``items`` is a dict with the key of the record and the
        action's parameters::

            stock.bulk_act('reserve', [{'sku': 'TRN-1', 'quantity': 2},
                                       {'sku': 'BUL-8', 'quantity': 1}])

        An action with ``batch=`` in its contract gets them that many to a
        request, and each request runs it on all of its records or on none:
        one that refuses, and a key no record has, leave the others as they
        were. Any other action gets one request per record. Either way an
        error stops there, with the requests before it done, and with an
        ``idempotency_key`` the call can be made again whole, as
        :meth:`bulk_create`'s can.
        """
        spec, asked = self._to_act(name, items)
        size = self._many_at_once(spec.batch, batch_size)
        if size is None:
            answers = [acted(self.model, spec, self._backend.act(
                self.model, pk, spec, params, **_keyed(key)))
                for key, (pk, params) in _numbered(idempotency_key, self._apart(asked))]
        else:
            answers = [one for at, batch in _batches(asked, size)
                       for one in self._all_acted(spec, self._backend.batch(
                           self.model, name, batch, **_keyed(_nth(idempotency_key, at))))]
        return None if spec.returns == 'nothing' else answers

    async def abulk_act(self, name: str, items: Iterable[Mapping[str, Any]],
                        batch_size: int | None = None, *,
                        idempotency_key: str | None = None) -> list[Any] | None:
        """:meth:`bulk_act`, awaited."""
        spec, asked = self._to_act(name, items)
        size = self._many_at_once(spec.batch, batch_size)
        if size is None:
            answers = [acted(self.model, spec, await self._backend.aact(
                self.model, pk, spec, params, **_keyed(key)))
                for key, (pk, params) in _numbered(idempotency_key, self._apart(asked))]
        else:
            answers = [one for at, batch in _batches(asked, size)
                       for one in self._all_acted(spec, await self._backend.abatch(
                           self.model, name, batch, **_keyed(_nth(idempotency_key, at))))]
        return None if spec.returns == 'nothing' else answers

    def _to_act(self, name: str, items: Iterable[Mapping[str, Any]],
                ) -> tuple[ActionSpec, list[dict[str, Any]]]:
        """The action, and ``items`` once they are what it takes."""
        resource = self.model.resource
        key, asked = resource.pk.name, [dict(item) for item in items]
        spec = checked_action(resource, name, None)
        if spec.on_collection:
            raise TypeError(f'{resource.name}.{name}() runs on the collection and not on '
                            f'records: call it once, with its parameters')
        errors: dict[str, list[str]] = {}
        for index, item in enumerate(asked):
            if item.get(key) is None:
                raise InvalidFilter(f'record {index}: {resource.name}.{name}() runs on one '
                                    f'record each time, and its {key} says which')
            try:
                checked_action(resource, name, _without(item, key))
            except InvalidFilter as error:
                raise InvalidFilter(f'record {index}: {error}') from None
            except RemoteValidationError as error:
                errors.update({f'record {index}: {field}': messages
                               for field, messages in error.error_dict.items()})
        _refuse(f'{resource.name}.{name}()', errors)
        return spec, asked

    def _apart(self, asked: list[dict[str, Any]]) -> list[tuple[Any, dict[str, Any]]]:
        """Each item as its key and the parameters."""
        key = self.model.resource.pk.name
        return [(item[key], _without(item, key)) for item in asked]

    def _all_acted(self, spec: ActionSpec, answer: Any) -> list[Any]:
        if not isinstance(answer, dict):
            return []
        return [acted(self.model, spec, one)
                for one in answer['records' if spec.message is None else 'answers']]

    # --- changing and deleting many ---

    def update(self, **values: Any) -> int:
        """Change the named fields of every record of the queryset; how many.

        The records are read first and then written by their key, with
        ``batch=`` in the contract many to a request and otherwise one: a
        record that stops matching the filter in between is changed all the
        same, and one deleted in between is not counted.
        """
        self._changing(values)
        return self._write_by_key('update', values, None) if values else 0

    async def aupdate(self, **values: Any) -> int:
        """:meth:`update`, awaited."""
        self._changing(values)
        return await self._awrite_by_key('update', values, None) if values else 0

    def delete(self) -> int:
        """Delete every record of the queryset; how many. Sent as :meth:`update` is."""
        require(self.model.resource, 'delete')
        return self._write_by_key('delete', {}, None)

    async def adelete(self) -> int:
        """:meth:`delete`, awaited."""
        require(self.model.resource, 'delete')
        return await self._awrite_by_key('delete', {}, None)

    def bulk_update(self, objs: Iterable[Any], fields: Iterable[str],
                    batch_size: int | None = None) -> int:
        """Write ``fields`` of each of ``objs``, which are records or dicts with
        their key; how many were written.

        Sent as :meth:`bulk_create` sends its records: with ``batch=`` in the
        contract many to a request, all or none of each request.
        """
        return self._write_by_key('update', None, batch_size, self._to_update(objs, fields))

    async def abulk_update(self, objs: Iterable[Any], fields: Iterable[str],
                           batch_size: int | None = None) -> int:
        """:meth:`bulk_update`, awaited."""
        return await self._awrite_by_key('update', None, batch_size,
                                         self._to_update(objs, fields))

    def _changing(self, values: Mapping[str, Any]) -> None:
        resource = self.model.resource
        require(resource, 'update')
        _warn_deprecated(resource, values)
        refuse_unwritable(resource, values)

    def _to_update(self, objs: Iterable[Any], fields: Iterable[str]) -> list[dict[str, Any]]:
        resource = self.model.resource
        require(resource, 'update')
        key, names = resource.pk.name, list(dict.fromkeys(fields))
        if not names or key in names:
            raise ValueError(f'bulk_update() takes the names of the fields to write, and '
                             f'{key} says which record: it cannot be one of them')
        unknown = sorted(set(names) - {spec.name for spec in resource.fields})
        if unknown:
            raise InvalidFilter(f'{", ".join(unknown)}: not a field of {resource.name}')
        records = [{name: obj[name] if isinstance(obj, Mapping) else getattr(obj, name)
                    for name in (key, *names)} for obj in objs]
        self._refuse_any(records)
        return records

    def _write_by_key(self, operation: str, values: Mapping[str, Any] | None,
                      batch_size: int | None, items: list[Any] | None = None) -> int:
        name, size = self.model.resource.pk.name, self._together(batch_size)
        if items is None:
            items = self._each([getattr(record, name) for record in self._alone()],
                               operation, values)
        if size is not None:
            return sum(self._backend.batch(self.model, operation, batch)['count']
                       for _, batch in _batches(items, size))
        written = 0
        for item in items:
            try:
                if operation == 'delete':
                    self._backend.delete(self.model, item)
                else:
                    self._backend.patch(self.model, item[name], _without(item, name))
            except RemoteNotFound:
                continue        # deleted since it was read
            written += 1
        return written

    async def _awrite_by_key(self, operation: str, values: Mapping[str, Any] | None,
                             batch_size: int | None, items: list[Any] | None = None) -> int:
        name, size = self.model.resource.pk.name, self._together(batch_size)
        if items is None:
            items = self._each([getattr(record, name) async for record in self._alone()],
                               operation, values)
        if size is not None:
            return sum([(await self._backend.abatch(self.model, operation, batch))['count']
                        for _, batch in _batches(items, size)])
        written = 0
        for item in items:
            try:
                if operation == 'delete':
                    await self._backend.adelete(self.model, item)
                else:
                    await self._backend.apatch(self.model, item[name], _without(item, name))
            except RemoteNotFound:
                continue
            written += 1
        return written

    def _each(self, keys: list[Any], operation: str,
              values: Mapping[str, Any] | None) -> list[Any]:
        if operation == 'delete':
            return keys
        return [{**(values or {}), self.model.resource.pk.name: key} for key in keys]

    def in_bulk(self, id_list: Iterable[Any] | None = None,
                field_name: str | None = None) -> dict[Any, Any]:
        """The records with those keys, by key; every one without ``id_list``.

        A key no record has is left out. ``field_name`` looks them up by another
        field. Either has to be ``filterable=['in']`` in the contract. The keys
        travel a hundred at a time, so any number of them fits in a URL.
        """
        name = field_name or self.model.resource.pk.name
        return {getattr(record, name): record
                for queryset in self._by_keys(name, id_list) for record in queryset}

    async def ain_bulk(self, id_list: Iterable[Any] | None = None,
                       field_name: str | None = None) -> dict[Any, Any]:
        """:meth:`in_bulk`, awaited."""
        name = field_name or self.model.resource.pk.name
        return {getattr(record, name): record
                for queryset in self._by_keys(name, id_list) async for record in queryset}

    def _by_keys(self, name: str, keys: Iterable[Any] | None) -> list[ContractQuerySet]:
        if keys is None:
            return [self._clone()]
        if self._limit is not None or self._offset:
            raise TypeError('in_bulk() of a slice: which of the keys were in it would '
                            'depend on the order. Take the keys, then slice')
        keys = list(dict.fromkeys(keys))
        return [self.filter(**{f'{name}__in': keys[start:start + KEYS_PER_REQUEST]})
                for start in range(0, len(keys), KEYS_PER_REQUEST)]

    def get(self, **kwargs: Any) -> Any:
        """One record. By its key alone, ``get(pk=7)``, fetched from its own
        URL (or RPC) rather than found by a filter the contract may not
        declare -- which is how a form or the admin asks for one."""
        resource = self.model.resource
        keys = {'pk', 'remote_id', resource.pk.name}
        if len(kwargs) != 1 or not keys & set(kwargs) or self._filters or self._excludes \
                or 'get' not in resource.operations:
            return super().get(**kwargs)
        try:
            record = self._backend.get(self.model, next(iter(kwargs.values())),
                                       **self._asking())
        except RemoteNotFound:
            raise getattr(self.model, 'DoesNotExist', ObjectDoesNotExist)(
                f'{resource.name} matching query does not exist.') from None
        return self._beside([record])[0]

    def _fetch_raw(self) -> list[dict[str, Any]]:
        if self._cached_raw is None:
            self._check()
        return super()._fetch_raw()

    async def _afetch_raw(self) -> list[dict[str, Any]]:
        if self._cached_raw is None:
            self._check()
        return await super()._afetch_raw()

    def _check(self) -> None:
        resource = self.model.resource
        merged = dict(self._filters)
        merged.update({f'exclude__{key}': value for key, value in self._excludes.items()})
        try:
            encoded = encode_filters(merged, repeat=True)
        except MatchesNothing:
            return        # answered empty without a request; nothing to check
        declared = filter_parameters(resource)
        _warn_deprecated(resource, [declared[name][0].name for name in encoded
                                    if name in declared]
                         + [name.lstrip('-') for name in self._ordering])
        # `search` is put there by search(), which checked the resource; the
        # same word in a filter() is a filter that does not exist.
        searched = 'search' in self._filters and getattr(self, '_searching', False)
        refused = sorted(name for name in encoded if name not in declared
                         and not (name == 'search' and searched))
        orderable = {spec.name for spec in resource.fields if spec.orderable}
        disordered = [name for name in self._ordering if name.lstrip('-') not in orderable]
        problems: list[str] = []
        if refused:
            problems.append(
                f"{', '.join(refused)}: not a filter of {resource.name}, which "
                f"allows {', '.join(sorted(declared)) or 'none'}")
        if disordered:
            problems.append(
                f"{resource.name} cannot be ordered by {', '.join(disordered)}; it "
                f"can be ordered by {', '.join(sorted(orderable)) or 'nothing'}")
        if problems:
            # Before the request, and the same refusal the server would send:
            # a query the contract does not allow is a bug in the caller, not
            # something to learn about from a 400.
            raise InvalidFilter('; '.join(problems))


class ResourceClient:
    """One resource of a service, through the contract's client."""

    # The backend is Any: an HTTP, async or gRPC backend, or a test double,
    # each with the a*-methods and act() this calls by name.
    def __init__(self, model: Any, backend: Any) -> None:
        self._model = model
        self._backend = backend
        self.resource = model.resource

    @property
    def objects(self) -> ContractQuerySet:
        """A fresh queryset over the resource."""
        return ContractQuerySet(self._model, backend=self._backend)

    def _require(self, operation: str) -> None:
        require(self.resource, operation)

    def get(self, pk: Any) -> Any:
        """The record with key ``pk``, fetched from its item URL."""
        self._require('get')
        return self._backend.get(self._model, pk)

    async def aget(self, pk: Any) -> Any:
        self._require('get')
        return await self._backend.aget(self._model, pk)

    def _again(self, pk: Any) -> Any:
        """:meth:`get`, never from what was read before: what ``refresh()`` means."""
        self._require('get')
        return self._backend.get(self._model, pk, **_asking(self._model, True))

    async def _aagain(self, pk: Any) -> Any:
        self._require('get')
        return await self._backend.aget(self._model, pk, **_asking(self._model, True))

    async def acreate(self, idempotency_key: str | None = None, **values: Any) -> Any:
        self._require('create')
        _warn_deprecated(self.resource, values)
        self._writable(values)
        return await self._backend.acreate(self._model, values, **_keyed(idempotency_key))

    def create(self, idempotency_key: str | None = None, **values: Any) -> Any:
        """A new record from ``values``.

        ``idempotency_key`` makes it safe to send again: the request is
        retried after a network failure, and the service answers a repeat
        with the record it created the first time. Derive it from
        what makes the write one write -- ``f'order-{order.id}'`` -- so that
        a repeat from your own code is recognised too.
        """
        self._require('create')
        _warn_deprecated(self.resource, values)
        self._writable(values)
        return self._backend.create(self._model, values, **_keyed(idempotency_key))

    def update(self, pk: Any, if_unchanged: Mapping[str, Any] | None = None,
               **values: Any) -> Any:
        """Change the named fields of one record (a PATCH).

        ``if_unchanged`` maps the fields the change was decided on to the
        values read: if the record holds others by now, nothing is written
        and it is a :class:`~remote_framework.exceptions.RemoteConflict`::

            stock = inventory.Stock.get(sku)
            inventory.Stock.update(sku, units=stock.units - 1,
                                   if_unchanged={'units': stock.units})
        """
        self._require('update')
        _warn_deprecated(self.resource, values)
        self._writable(values)
        return self._backend.patch(self._model, pk, values,
                                   **on_condition(self.resource, if_unchanged))

    async def aupdate(self, pk: Any, if_unchanged: Mapping[str, Any] | None = None,
                      **values: Any) -> Any:
        self._require('update')
        _warn_deprecated(self.resource, values)
        self._writable(values)
        return await self._backend.apatch(self._model, pk, values,
                                          **on_condition(self.resource, if_unchanged))

    def delete(self, pk: Any) -> None:
        self._require('delete')
        self._backend.delete(self._model, pk)

    async def adelete(self, pk: Any) -> None:
        self._require('delete')
        await self._backend.adelete(self._model, pk)

    def _writable(self, values: Mapping[str, Any]) -> None:
        refuse_unwritable(self.resource, values)

    def _action(self, name: str, params: Mapping[str, Any], pk: Any) -> ActionSpec:
        spec = checked_action(self.resource, name, params)
        if spec.on_collection and pk is not None:
            raise TypeError(f'{self.resource.name}.{name}() runs on the collection and '
                            f'takes no key: call it with its parameters alone')
        if not spec.on_collection and pk is None:
            raise TypeError(f'{self.resource.name}.{name}() runs on one record: '
                            f'its key comes first, {name}(<pk>, ...)')
        return spec

    def _acted(self, spec: ActionSpec, result: Any) -> Any:
        return acted(self._model, spec, result)

    # Positional only: an action may have a parameter called `name`.
    def act(self, name: str, /, pk: Any, idempotency_key: str | None = None,
            **params: Any) -> Any:
        """Run the action ``name`` on the record ``pk``: the record after it, or ``None``.

        The parameters are checked against the contract before the request.
        How the action travels is the backend's (``backend.act``): an
        idempotent one is retried after a network failure under one
        ``Idempotency-Key``, any other is sent once -- unless the
        caller gives its own ``idempotency_key``, after which any action is
        retried, and a repeat is answered without running again::

            inventory.Stock.reserve(sku, quantity=2,
                                           idempotency_key=f'order-{order.id}')
        """
        spec = self._action(name, params, pk)
        return self._acted(spec, self._backend.act(self._model, pk, spec, params,
                                                   **_keyed(idempotency_key)))

    async def aact(self, name: str, /, pk: Any, idempotency_key: str | None = None,
                   **params: Any) -> Any:
        """:meth:`act`, awaited: ``await catalog.Order.aact('cancel', 7)``."""
        spec = self._action(name, params, pk)
        return self._acted(spec, await self._backend.aact(self._model, pk, spec, params,
                                                          **_keyed(idempotency_key)))

    def bulk_act(self, name: str, items: Iterable[Mapping[str, Any]],
                 batch_size: int | None = None, *,
                 idempotency_key: str | None = None) -> list[Any] | None:
        """Run the action ``name`` on many records (:meth:`ContractQuerySet.bulk_act`);
        ``inventory.Stock.bulk_reserve(items)`` is the same for ``reserve``."""
        return self.objects.bulk_act(name, items, batch_size, idempotency_key=idempotency_key)

    async def abulk_act(self, name: str, items: Iterable[Mapping[str, Any]],
                        batch_size: int | None = None, *,
                        idempotency_key: str | None = None) -> list[Any] | None:
        """:meth:`bulk_act`, awaited."""
        return await self.objects.abulk_act(name, items, batch_size,
                                            idempotency_key=idempotency_key)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        # catalog.Order.cancel(7, reason='...') for each declared action,
        # and acancelar(...) awaited, the a- prefix of aget and acreate.
        resource = self.__dict__.get('resource')
        if resource is not None:
            actions = {a.name: a for a in resource.actions}
            # One on the collection takes no key: catalog.Order.quote(lines=...).
            if name in actions:
                if actions[name].on_collection:
                    return lambda **params: self.act(name, None, **params)
                return lambda pk, **params: self.act(name, pk, **params)
            if name.startswith('a') and name[1:] in actions:
                if actions[name[1:]].on_collection:
                    return lambda **params: self.aact(name[1:], None, **params)
                return lambda pk, **params: self.aact(name[1:], pk, **params)
            for prefix, many in (('bulk_', self.bulk_act), ('abulk_', self.abulk_act)):
                acting = actions.get(name.removeprefix(prefix)) if name.startswith(prefix) \
                    else None
                if acting is not None and not acting.on_collection:
                    return functools.partial(many, acting.name)
        raise AttributeError(name)


class ServiceClient:
    """Every resource of a service: ``catalog.Product``, ``catalog.Category``."""

    def __init__(self, service: type | ServiceSpec, backend: Any) -> None:
        spec = (service if isinstance(service, ServiceSpec)
            else cast('ServiceSpec', contract_of(service)))
        declarations = {} if isinstance(service, ServiceSpec) else {
            name: value for name, value in vars(service).items()
            if isinstance(value, type) and getattr(value, '__remote_contract__', None)
            in spec.resources}
        self.spec = spec
        self.backend = backend
        if getattr(backend, 'tells_reads_of', True) is None:
            # One of the caller's own, which does not know what it is for.
            backend.tells_reads_of = tells_reads_of(spec)
        self._resources: dict[str, ResourceClient] = {}
        from .remote_model import bound_model
        for resource in spec.resources:
            declaration = declarations.get(resource.name)
            # Records that save and act on themselves: a model of
            # the declaration bound to this client's backend.
            model = bound_model(spec, resource, declaration, backend)
            adapter = (model.objects._adapter if model is not None else
                       _ResourceModel(spec, resource, declaration or _record_class(resource)))
            self._resources[resource.name] = ResourceClient(adapter, backend)

    def ping(self) -> Any:
        """Ask the service whether it is up: its ``/_health`` answer, or the
        ``Remote*`` error that says why not. Through the backend's whole policy
        (deadline, retries, circuit breaker), so it fails as a call would."""
        return self.backend.health()

    async def aping(self) -> Any:
        return await self.backend.ahealth()

    def __getattr__(self, name: str) -> ResourceClient:
        resources = self.__dict__.get('_resources', {})
        if name in resources:
            return resources[name]
        raise AttributeError(f'{self.spec.name} has no resource {name!r}')


def _record_class(resource: ResourceSpec) -> type:
    """A record type for a contract with no declaration behind it (one read
    from OpenAPI): a plain class with the resource's fields."""
    def __init__(self: Any, **values: Any) -> None:
        for spec in resource.fields:
            setattr(self, spec.name, values.get(spec.name))

    def __repr__(self: Any) -> str:
        return f'<{resource.name} {resource.pk.name}={getattr(self, resource.pk.name)!r}>'

    def __eq__(self: Any, other: object) -> bool:
        return type(other) is type(self) and all(
            getattr(other, spec.name) == getattr(self, spec.name) for spec in resource.fields)

    return type(resource.name, (), {'__init__': __init__, '__repr__': __repr__,
                                    '__eq__': __eq__, '__hash__': None})


TRANSPORTS = ('http', 'grpc')


def transport_of(config: ServiceSettings) -> str:
    """'http' or 'grpc' for a service's settings: its ``transport`` key, else
    its URL's scheme. Contradicting the URL is refused rather than guessed."""
    from .backends.grpc_url import is_grpc_url
    url = config.get_value('REMOTE_MODEL_BASE_URL')
    chosen = config.get_value('REMOTE_MODEL_TRANSPORT')
    implied = 'grpc' if is_grpc_url(url) else 'http'
    if chosen is None:
        return implied
    if chosen not in TRANSPORTS:
        raise ConfigurationError(
            f"transport {chosen!r} for {getattr(config, 'name', 'this service')}: "
            f"it is one of {', '.join(TRANSPORTS)}")
    if url and chosen != implied:
        raise ConfigurationError(
            f"{getattr(config, 'name', 'this service')} says transport={chosen!r} and its "
            f"url {url!r} says {implied}: a gRPC url is grpc:// or grpcs://")
    return chosen


def _declaration_of(service: Any) -> Any:
    """The ``@service`` class behind a typed client's, or ``service`` as it is."""
    if isinstance(service, type) and issubclass(service, ServiceClient):
        declared = getattr(service, '__remote_declaration__', None)
        if declared is None:
            raise TypeError(f'{service.__name__} is the client of no service. Write one with '
                            f'`remote export --client`, or pass the @service class')
        return declared
    return service


def backend_for(service: type | ServiceSpec, asynchronous: bool = False,
                config: ServiceSettings | None = None) -> HttpBackend:
    """The backend ``REMOTE_SERVICES[<name>]`` asks for: HTTP (``AsyncHttpBackend``
    when ``asynchronous``) or gRPC, whose backend is awaitable as it is.

    ``client()`` and FastAPI's ``remote_client()`` both choose here, so moving
    a service from ``https://`` to ``grpcs://`` is one line of settings.
    """
    from .config import service_settings
    service = _declaration_of(service)
    spec = (service if isinstance(service, ServiceSpec)
            else cast('ServiceSpec', contract_of(service)))
    if config is None:
        backend = backend_for(service, asynchronous, service_settings(spec.name))
        # A test with a fake of the service open refuses it (pipeline.FAKED).
        backend.from_settings_of = spec.name
        return backend
    backend = _transport_for(service, asynchronous, config)
    backend.tells_reads_of = tells_reads_of(spec)
    return backend


def _transport_for(service: Any, asynchronous: bool, config: ServiceSettings) -> HttpBackend:
    if transport_of(config) == 'grpc':
        from .backends.grpc_backend import GrpcBackend
        return GrpcBackend(service, config=config,
                           lock=config.get_value('REMOTE_MODEL_PROTOBUF_LOCK'))
    if asynchronous:
        from .backends.async_http import AsyncHttpBackend
        return AsyncHttpBackend(config=config)
    from .backends.http import HttpBackend
    return HttpBackend(config=config)


@overload
def client(service: type[_C], backend: Any = None, asynchronous: bool = False) -> _C: ...  # type: ignore[overload-overlap]  # typed: first
@overload
def client(service: type | ServiceSpec, backend: Any = None,
           asynchronous: bool = False) -> ServiceClient: ...
def client(service: Any, backend: Any = None, asynchronous: bool = False) -> Any:
    """The client of ``service``: a class decorated with ``@service``, or its spec.

    Or the typed client ``remote export --client`` wrote for it,
    ``client(CatalogClient)``: the same client, with every field, action and
    filter known to the type checker and the editor.

    ``backend`` defaults to the one ``REMOTE_SERVICES[<service name>]`` asks
    for (:func:`backend_for`): HTTP, or gRPC for a ``grpc(s)://`` url or
    ``transport='grpc'``. ``asynchronous=True`` gives the awaitable one.
    """
    if backend is None:
        backend = backend_for(service, asynchronous=asynchronous)
    typed = isinstance(service, type) and issubclass(service, ServiceClient)
    return (service if typed else ServiceClient)(_declaration_of(service), backend)


__all__ = ['ContractQuerySet', 'ResourceClient', 'ServiceClient', 'backend_for', 'client',
           'transport_of']


class _CallableModule(types.ModuleType):
    """This module, callable as :func:`client`.

    ``from remote_framework import client`` finds this submodule before the
    package can offer the function of the same name: Python binds a loaded
    submodule as the package's attribute. Calling the module calls the
    function, so both spellings work.
    """

    def __call__(self, service: type | ServiceSpec, backend: Any = None,
                 asynchronous: bool = False) -> ServiceClient:
        return client(service, backend, asynchronous=asynchronous)


sys.modules[__name__].__class__ = _CallableModule
