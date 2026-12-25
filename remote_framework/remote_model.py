"""``RemoteModel`` without Django: a record of a contract that saves itself.

::

    from remote_framework import RemoteModel

    class Stock(RemoteModel, contract=Inventory.Stock):
        def libre(self):                       # methods of your own
            return self.quantity - self.reservada

    stock = Stock.objects.get(pk='axle-8')
    stock.quantity = 12
    stock.save()                          # PATCH {"quantity": 12}, and nothing else
    stock.reserve(quantity=2)            # the contract's action, on the record
    stock.refresh()
    Stock(sku='axle-9', quantity=3).save()   # a create

The model is also the declaration: ``Stock`` subclasses
``Inventory.Stock``, so ``isinstance(stock, Inventory.Stock)``
holds and an editor knows its fields from the annotations the contract was
declared with. Nothing is generated as code. :func:`~remote_framework.client.client`
answers records of a model built the same way, bound to its backend, so a
record it returns saves itself too.

What a model adds to a plain record of the declaration:

- ``objects``: the generated client's queryset, which refuses before the
  request a filter, an ordering or an operation the contract does not declare.
- ``save()`` sends what changed since the record was read: a PATCH of those
  fields only, or no request at all. A record built in code is created.
- ``delete()``, ``refresh()``, and a method per action of the contract.
- ``asave()``, ``adelete()``, ``arefresh()`` and ``a<action>()``, awaited, on an
  asynchronous backend.

``remote_framework.RemoteModel`` is this one, and needs no framework at all.
The Django adapter, for forms and the admin, is
``remote_framework.django.RemoteModel``.
"""

from __future__ import annotations

import copy
import datetime
import decimal
import threading
import uuid
import weakref
from collections.abc import Callable, Coroutine, Iterable, Mapping
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar, cast

from .client import ContractQuerySet, ResourceClient, _ResourceModel
from .contract import ActionSpec, FieldSpec, Resource, ResourceSpec, ServiceSpec, contract_of
from .exceptions import (
    ConfigurationError,
    MultipleObjectsReturned,
    ObjectDoesNotExist,
    RemoteValidationError,
)
from .related import forget
from .usage import watched_fields

_M = TypeVar('_M', bound='RemoteModel')

#: What a model has of its own. A field or an action of the contract under one
#: of these names would hide it, or be hidden by it, so the model refuses the
#: contract rather than guess which one ``record.save`` means.
MODEL_NAMES = frozenset({
    'objects', 'save', 'asave', 'delete', 'adelete', 'refresh', 'arefresh', 'pk',
    'as_dict', 'changed_fields', 'resource', 'remote_contract', 'DoesNotExist',
    'MultipleObjectsReturned',
})

#: The models declared with ``contract=``, for ``with fake(Inventory):`` to
#: find, as it finds Django's in the app registry. Weak: a model defined in a
#: test goes when the test does. Models that client() builds are not here:
#: they are bound to the backend they were built with.
_DECLARED: weakref.WeakSet[type[RemoteModel]] = weakref.WeakSet()


def declared_models(service_name: str) -> list[type[RemoteModel]]:
    """The models declared with ``contract=`` for the service ``service_name``."""
    return [model for model in list(_DECLARED)
            if _service_spec(model.remote_contract).name == service_name]


def _service_spec(contract: Any) -> ServiceSpec:
    return contract if isinstance(contract, ServiceSpec) else contract_of(contract)


def _name_problems(resource: ResourceSpec) -> list[str]:
    """Why ``resource`` cannot be a model: names that collide with the model's own."""
    fields = {spec.name for spec in resource.fields}
    actions = [spec.name for spec in resource.actions]
    problems = [f'{name}: a field with the name of a model attribute'
                for name in sorted(fields & MODEL_NAMES)]
    problems += [f'{name}: an action with the name of a model attribute'
                 for name in actions if name in MODEL_NAMES]
    for name in actions:
        awaited = 'a' + name
        if awaited in fields or awaited in actions or awaited in MODEL_NAMES:
            problems.append(f'{name}: its awaited form, {awaited}(), is already a name '
                            f'of the resource or of the model')
    return problems


def _body_problems(attrs: Mapping[str, Any], resource: ResourceSpec) -> list[str]:
    """Attributes of the class body that the contract decides."""
    taken = {spec.name: 'a field of the contract' for spec in resource.fields}
    for spec in resource.actions:
        taken[spec.name] = taken['a' + spec.name] = 'an action of the contract'
    for name in ('objects', 'resource', 'remote_contract', 'DoesNotExist'):
        taken[name] = 'set from the contract'
    return [f'{name}: {why}; the model takes it from {resource.name}, so a value here '
            f'could only contradict it' for name, why in taken.items() if name in attrs]


def _declared(name: str, contract: object) -> tuple[Any, ResourceSpec, type]:
    """``(service class, resource spec, declaration)`` for ``contract=``."""
    if not (isinstance(contract, type) and issubclass(contract, Resource)
            and '__remote_contract__' in contract.__dict__):
        raise TypeError(
            f'{name}: contract= takes a Resource of a service, such as '
            f'Inventory.Stock, not {contract!r}')
    service_class = contract.__dict__.get('__remote_service__')
    if service_class is None:
        raise TypeError(
            f'{name}: {contract.__name__} is not declared inside a @service class. A '
            f'remote model needs its service: the name picks the REMOTE_SERVICES '
            f'section and the version is part of the URL')
    return service_class, contract_of(contract), contract


def _action_method(name: str) -> Callable[..., Any]:
    def act(self: RemoteModel, idempotency_key: str | None = None, **params: Any) -> Any:
        return self._act(name, params, idempotency_key)
    act.__name__ = act.__qualname__ = name
    act.__doc__ = (f"Run the contract's action {name!r} on this record: the record after "
                   f"it (this one, updated), the message it answers, or None.")
    return act


def _awaited_action_method(name: str) -> Callable[..., Coroutine[Any, Any, Any]]:
    async def act(self: RemoteModel, idempotency_key: str | None = None,
                  **params: Any) -> Any:
        return await self._aact(name, params, idempotency_key)
    act.__name__ = act.__qualname__ = 'a' + name
    act.__doc__ = f':meth:`{name}`, awaited.'
    return act


def _collection_action_method(name: str) -> classmethod[Any, Any, Any]:
    def act(cls: type[RemoteModel], /, idempotency_key: str | None = None, **params: Any) -> Any:
        return cls.objects._resource_client().act(
            name, None, idempotency_key=idempotency_key, **params)
    act.__name__ = act.__qualname__ = name
    act.__doc__ = (f"Run the contract's action {name!r} on the collection, with no "
                   f"record: the message it answers, or None.")
    return classmethod(act)


def _awaited_collection_action_method(name: str) -> classmethod[Any, Any, Any]:
    async def act(cls: type[RemoteModel], /, idempotency_key: str | None = None,
                  **params: Any) -> Any:
        return await cls.objects._resource_client().aact(
            name, None, idempotency_key=idempotency_key, **params)
    act.__name__ = act.__qualname__ = 'a' + name
    act.__doc__ = f':meth:`{name}`, awaited.'
    return classmethod(act)


def _refuse_django_body(name: str, attrs: Mapping[str, Any]) -> None:
    """Stop a Django model written against ``remote_framework.RemoteModel``.

    That name was once the Django model. A class body with a ``Meta``
    or a Django field means code written for it: without this it would become
    a plain base, or a model with no admin and no forms, and fail somewhere
    far from the import that has to change.
    """
    django_fields = sorted(attr for attr, value in attrs.items()
                           if hasattr(value, 'contribute_to_class'))
    if 'Meta' not in attrs and not django_fields:
        return
    found = f'Django fields ({", ".join(django_fields)})' if django_fields else 'a Meta'
    raise TypeError(
        f'{name} has {found}, so it is a Django model, and '
        'remote_framework.RemoteModel is now the model that needs no framework. '
        'Import the Django one with "from remote_framework.django import RemoteModel".')


class RemoteModelMeta(type):
    """The metaclass of :class:`RemoteModel`: ``contract=`` becomes the model.

    The declaration joins the bases, so the model is one of its records; each
    action becomes a method that calls the service; and the model gets its
    own ``objects``. A class without ``contract=`` whose bases carry none is a
    plain base of models, for methods several models share.
    """

    # Set on each class by __new__ below, not on the metaclass.
    resource: ResourceSpec | None
    objects: RecordManager
    DoesNotExist: type

    def __new__(mcs, name: str, bases: tuple[type, ...], attrs: dict[str, Any],
                contract: object = None,
                _binding: tuple[Any, ResourceSpec, type | None, Any] | None = None,
                ) -> RemoteModelMeta:
        _refuse_django_body(name, attrs)
        inherited = next((base.resource for base in bases
                          if isinstance(base, RemoteModelMeta) and base.resource is not None),
                         None)
        backend: Any = None
        declaration: type | None
        if contract is not None or _binding is not None:
            if inherited is not None:
                raise TypeError(f'{name}: its base is already a model of {inherited.name}; '
                                f'a model has one contract')
            if _binding is not None:
                service, resource, declaration, backend = _binding
            else:
                service, resource, declaration = _declared(name, contract)
            problems = _body_problems(attrs, resource) + _name_problems(resource)
            if problems:
                raise ConfigurationError(
                    f'{name} cannot be a model of {resource.name}:\n'
                    + '\n'.join(f'  - {problem}' for problem in problems))
            attrs = dict(attrs)
            for spec in resource.actions:
                if spec.on_collection:
                    # A class's method: there is no record to run it on.
                    attrs[spec.name] = _collection_action_method(spec.name)
                    attrs['a' + spec.name] = _awaited_collection_action_method(spec.name)
                else:
                    attrs[spec.name] = _action_method(spec.name)
                    attrs['a' + spec.name] = _awaited_action_method(spec.name)
            attrs.update(resource=resource, remote_contract=service,
                         **watched_fields(_service_spec(service), resource))
            if declaration is not None:
                # After the given bases: their methods (RemoteModel's save,
                # __init__ and __eq__ among them) win over the declaration's.
                bases = bases + (declaration,)
        cls = super().__new__(mcs, name, bases, attrs)
        if cls.resource is not None:
            # Each model its own, so that catching Stock.DoesNotExist
            # does not catch Order's, as with Django's models.
            cls.DoesNotExist = type('DoesNotExist', (cls.DoesNotExist,), {
                '__module__': cls.__module__, '__qualname__': f'{cls.__qualname__}.DoesNotExist'})
            cls.objects = RecordManager(cast('type[RemoteModel]', cls), backend)
            if _binding is None:
                _DECLARED.add(cast('type[RemoteModel]', cls))
        return cls

    def __init__(cls, name: str, bases: tuple[type, ...], attrs: dict[str, Any],
                 contract: object = None,
                 _binding: tuple[Any, ResourceSpec, type | None, Any] | None = None) -> None:
        super().__init__(name, bases, attrs)


class RecordManager:
    """``Model.objects``: where a model's queries start, and where its backend lives.

    The backend is the one ``REMOTE_SERVICES[<service name>]`` asks for, built
    on first use as :func:`~remote_framework.client.client` builds it, or the
    one the model was bound to. :meth:`set_backend` replaces it until undone;
    :meth:`remote_framework.testing.Fake.attach` uses it.
    """

    # Backends are Any, as in ResourceClient: HTTP, async, gRPC or a test double.
    def __init__(self, model: type[RemoteModel], backend: Any = None) -> None:
        self.model = model
        self._bound = backend
        self._backend_override: Any = None
        self._built: Any = None
        self._lock = threading.Lock()
        self._adapter = _ResourceModel(_service_spec(model.remote_contract), model.resource,
                                       model._loaded)
        # What ContractQuerySet raises for get(pk=...) with nothing there.
        self._adapter.DoesNotExist = model.DoesNotExist

    def set_backend(self, backend: Any) -> None:
        """Send the model's requests to ``backend``; ``None`` goes back to its own."""
        self._backend_override = backend

    @property
    def backend(self) -> Any:
        """The backend the model's requests go through now."""
        if self._backend_override is not None:
            return self._backend_override
        if self._bound is not None:
            return self._bound
        with self._lock:
            if self._built is None:
                from .client import backend_for
                self._built = backend_for(self.model.remote_contract)
            return self._built

    def get_queryset(self) -> ContractQuerySet:
        """A fresh queryset over the model's resource."""
        return ContractQuerySet(self._adapter, backend=self.backend)

    def all(self) -> ContractQuerySet:
        return self.get_queryset()

    def create(self, idempotency_key: str | None = None, **values: Any) -> Any:
        """A record the service creates from ``values``, as ``Model(**values).save()``.

        ``idempotency_key`` makes it safe to send again.
        """
        return self._resource_client().create(idempotency_key=idempotency_key, **values)

    async def acreate(self, idempotency_key: str | None = None, **values: Any) -> Any:
        return await self._resource_client().acreate(idempotency_key=idempotency_key, **values)

    def _resource_client(self) -> ResourceClient:
        return ResourceClient(self._adapter, self.backend)

    def __getattr__(self, name: str) -> Any:
        # filter, exclude, get, order_by, search, count, first...: the queryset's.
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self.get_queryset(), name)

    def __repr__(self) -> str:
        return f'<RecordManager of {self.model.__name__}>'


#: What cannot be changed in place, so that keeping it is keeping its value.
_UNCHANGEABLE = frozenset({type(None), bool, int, float, str, decimal.Decimal,
                           datetime.date, datetime.datetime, uuid.UUID})


def _apart(value: Any) -> Any:
    """``value`` as it is now, whatever is done to it later."""
    return value if type(value) in _UNCHANGEABLE else copy.deepcopy(value)


def _starting_value(spec: FieldSpec) -> Any:
    """What a field of a record built in code holds until it is given a value."""
    if spec.has_default:
        value = spec.default
    elif spec.has_initial:
        value = spec.initial
    else:
        return None
    # A list default is kept as a tuple in the contract; a record holds a
    # list, its own, as one read from the service does.
    return list(value) if spec.many and isinstance(value, tuple) else copy.deepcopy(value)


class RemoteModel(metaclass=RemoteModelMeta):
    """A record of a contract's resource that reads, saves and acts on itself.

    Declared with the resource it is a record of::

        class Stock(RemoteModel, contract=Inventory.Stock):
            pass

    The fields, the key, the actions and the service (whose name picks the
    ``REMOTE_SERVICES`` section) all come from the contract; the class body
    holds only what is yours. See the module's documentation.
    """

    #: The ``ResourceSpec`` the model is a record of.
    # None only on a plain base, which __new__ refuses to instantiate, so a
    # record's class always has one.
    resource: ClassVar[ResourceSpec] = None  # type: ignore[assignment]
    #: The ``@service`` class the resource is declared in (a ``ServiceSpec``
    #: for a contract read from OpenAPI, which has no class).
    remote_contract: ClassVar[Any] = None
    DoesNotExist: ClassVar[type[ObjectDoesNotExist]] = ObjectDoesNotExist
    MultipleObjectsReturned = MultipleObjectsReturned

    if TYPE_CHECKING:
        # The fields come from the declaration, which the metaclass adds to
        # the bases at runtime where a type checker cannot follow.
        def __getattr__(self, name: str) -> Any: ...

    def __init_subclass__(cls, **kwargs: Any) -> None:
        # Not the declaration's __init_subclass__: Resource's would read the
        # model as a new declaration, of a resource with no fields of its own.
        pass

    def __new__(cls: type[_M], *args: Any, **values: Any) -> _M:
        if cls.resource is None:
            raise TypeError(f'{cls.__name__} is not a model of any resource; declare one '
                            f'with class Stock(RemoteModel, contract=Inventory.Stock)')
        return object.__new__(cls)

    def __init__(self, *args: Any, **values: Any) -> None:
        """A new record, not yet in the service, with the given field values.

        Fields not given hold their contract default, the value the service
        starts them at, or ``None``. ``save()`` creates it.
        """
        if args:
            raise TypeError(f'{type(self).__name__} takes its fields by name')
        resource = type(self).resource
        names = [spec.name for spec in resource.fields]
        unknown = sorted(set(values) - set(names))
        if unknown:
            raise TypeError(f"{type(self).__name__} has no field {', '.join(unknown)}; "
                            f"its fields are {', '.join(names)}")
        for spec in resource.fields:
            setattr(self, spec.name,
                    values[spec.name] if spec.name in values else _starting_value(spec))
        self._remember(saved=False, given=values)

    @classmethod
    def _loaded(cls: type[_M], **values: Any) -> _M:
        """A record as the service answered it: every field, already in its type."""
        record = cls.__new__(cls)
        for spec in cls.resource.fields:
            setattr(record, spec.name, values.get(spec.name))
        record._remember(saved=True)
        return record

    def _remember(self, saved: bool, given: Iterable[str] = ()) -> None:
        """Take the values held now as what the service has (``saved``) or not."""
        self._remote_saved = saved
        # Given to a record built in code: sent on create even when equal to
        # the starting value, since the caller said it.
        self._remote_given = frozenset(given)
        self._remote_read = {name: _apart(value) for name, value in self._held().items()}

    def _held(self) -> dict[str, Any]:
        """The values as they are kept. For the model's own use: getting an
        attribute is how the caller's code reads one, and a deprecated field
        notes it (:mod:`remote_framework.usage`)."""
        own = self.__dict__
        return {spec.name: own[spec.name] if spec.name in own else getattr(self, spec.name)
                for spec in type(self).resource.fields}

    # --- what a record is ---------------------------------------------------

    @property
    def pk(self) -> Any:
        """The value of the contract's key."""
        return getattr(self, type(self).resource.pk.name)

    def as_dict(self) -> dict[str, Any]:
        """The record's values, by field name."""
        return {spec.name: getattr(self, spec.name) for spec in type(self).resource.fields}

    @property
    def changed_fields(self) -> tuple[str, ...]:
        """The fields ``save()`` would send, in the contract's order.

        Those changed since the record was read or last saved -- compared by
        value, so a list changed in place counts -- and, on a record built in
        code, those it was given.
        """
        read = self._remote_read
        return tuple(name for name, value in self._held().items()
                     if name in self._remote_given or value != read[name])

    def __eq__(self, other: object) -> bool:
        # By resource and values, whichever class holds them: a record from
        # client() equals one of the declaration built in a test with the same
        # values. Python asks the subclass first, so this runs on either side.
        theirs: ResourceSpec | None
        if isinstance(other, RemoteModel):
            theirs = type(other).resource
        elif isinstance(other, Resource):
            theirs = type(other).__dict__.get('__remote_contract__')
        else:
            return NotImplemented
        if theirs != type(self).resource:
            return False
        return (other._held() if isinstance(other, RemoteModel)
                else other.as_dict()) == self._held()

    __hash__ = None  # type: ignore[assignment]  # mutable, like a model instance

    def __repr__(self) -> str:
        # The key only: a record can hold anything, and reprs end up in logs.
        return f'<{type(self).__name__} {type(self).resource.pk.name}={self.pk!r}>'

    def __copy__(self: _M) -> _M:
        twin = object.__new__(type(self))
        twin.__dict__.update(self.__dict__)
        return twin

    def __deepcopy__(self: _M, memo: dict[int, Any]) -> _M:
        twin = object.__new__(type(self))
        memo[id(self)] = twin
        twin.__dict__.update(copy.deepcopy(self.__dict__, memo))
        return twin

    def __reduce__(self) -> str | tuple[Any, ...]:
        # A model client() builds lives only in that client, so it cannot be
        # found by name when unpickled; a record of it crosses a queue (Celery
        # pickles) as a record of the declaration, as it once did.
        cls = type(self)
        if cls in _DECLARED:
            return object.__reduce__(self)
        declaration = next((base for base in cls.__mro__
                            if '__remote_contract__' in base.__dict__), None)
        if declaration is None:
            raise TypeError(f'a {cls.__name__} record of a contract read from OpenAPI has no '
                            f'class to be unpickled as; send record.as_dict()')
        return (_record_of, (declaration, self._held()))

    # --- writing ------------------------------------------------------------

    def _condition(self, if_unchanged: bool | Iterable[str]) -> dict[str, Any] | None:
        """The values read of the fields a save is conditioned on."""
        if if_unchanged is False:
            return None
        if not self._remote_saved:
            raise ValueError(f'save(if_unchanged=...) is for a record read from the service, '
                             f'and this {type(self).__name__} is new')
        if isinstance(if_unchanged, str):
            if_unchanged = (if_unchanged,)
        from .binding.rest import comparable
        resource = type(self).resource
        names = ([spec.name for spec in resource.fields
                  if not spec.pk and not comparable(resource, [spec.name])]
                 if if_unchanged is True else list(if_unchanged))
        return {name: self._remote_read.get(name) for name in names}

    def save(self, idempotency_key: str | None = None,
             if_unchanged: bool | Iterable[str] = False) -> None:
        """Send the record to the service: created if new, else its changes, as a PATCH.

        Only :attr:`changed_fields` travel, so a field another caller changed
        meanwhile is not overwritten with what this record read; nothing
        changed, no request. The record then holds what the service answered.
        ``idempotency_key`` makes a create safe to send again; a
        PATCH of the same values leaves the same record, so needs none.

        ``if_unchanged=True`` saves only if no field of the record has changed
        in the service since it was read, and names of fields, only if those
        have not: otherwise nothing is written and it is a
        :class:`~remote_framework.exceptions.RemoteConflict`. ``refresh()``
        the record and decide again.
        """
        client = self._client()
        condition = self._condition(if_unchanged)
        if self._remote_saved:
            changes = self._to_send()
            if not changes:
                return
            record = client.update(self._key('save'), if_unchanged=condition, **changes)
        else:
            record = client.create(idempotency_key=idempotency_key, **self._to_send())
        self._adopt(record)

    async def asave(self, idempotency_key: str | None = None,
                    if_unchanged: bool | Iterable[str] = False) -> None:
        """:meth:`save`, awaited."""
        client = self._client()
        condition = self._condition(if_unchanged)
        if self._remote_saved:
            changes = self._to_send()
            if not changes:
                return
            record = await client.aupdate(self._key('save'), if_unchanged=condition,
                                          **changes)
        else:
            record = await client.acreate(idempotency_key=idempotency_key, **self._to_send())
        self._adopt(record)

    def delete(self) -> None:
        """Delete the record in the service. It stays here, as a new record."""
        # The key first: a record without one fails here, configured or not.
        key = self._key('delete')
        self._client().delete(key)
        self._forget()

    async def adelete(self) -> None:
        key = self._key('delete')
        await self._client().adelete(key)
        self._forget()

    def refresh(self) -> None:
        """Read the record again from the service, dropping any unsaved change."""
        key = self._key('refresh')
        self._adopt(self._client()._again(key))

    async def arefresh(self) -> None:
        key = self._key('refresh')
        self._adopt(await self._client()._aagain(key))

    def _act(self, name: str, params: Mapping[str, Any], idempotency_key: str | None) -> Any:
        spec, key = self._ready_to(name), self._key(name)
        return self._acted(spec, self._client().act(
            name, key, idempotency_key=idempotency_key, **params))

    async def _aact(self, name: str, params: Mapping[str, Any],
                    idempotency_key: str | None) -> Any:
        spec, key = self._ready_to(name), self._key(name)
        return self._acted(spec, await self._client().aact(
            name, key, idempotency_key=idempotency_key, **params))

    def _ready_to(self, name: str) -> ActionSpec:
        spec = type(self).resource.action(name)
        changed = self.changed_fields
        if spec.returns == 'record' and changed:
            # The answer is the record as the service holds it after the
            # action, and adopting it would drop the change without a word.
            raise ValueError(
                f"{type(self).__name__}.{name}() answers the record as the service holds "
                f"it, which would replace the unsaved change to {', '.join(changed)}: "
                f"save() first, or refresh() to drop the change")
        return spec

    def _acted(self, spec: ActionSpec, answer: Any) -> Any:
        if spec.returns != 'record' or answer is None:
            return answer
        self._adopt(answer)
        return self

    def _client(self) -> ResourceClient:
        return type(self).objects._resource_client()

    def _key(self, operation: str) -> Any:
        pk = self.pk
        if pk is None:
            raise ValueError(f"{type(self).__name__}.{operation}() needs the record's key, "
                             f"and this one has none yet: save() it first")
        return pk

    def _to_send(self) -> dict[str, Any]:
        """The changed fields and their values, or the refusal of a read-only one."""
        resource = type(self).resource
        changed = self.changed_fields
        frozen = [name for name in changed if resource.field(name).read_only]
        if frozen:
            # The service ignores a read-only field in a write; sending the
            # rest would report success for a change that never happened.
            raise RemoteValidationError(
                f"{resource.name}: not sent, {', '.join(frozen)} "
                f"{'is' if len(frozen) == 1 else 'are'} set by the service and a write "
                f"cannot change {'it' if len(frozen) == 1 else 'them'}. Undo the "
                f"assignment, or refresh() to read the service's value",
                response_data={name: ['read-only'] for name in frozen})
        held = self._held()
        return {name: held[name] for name in changed}

    def _adopt(self, record: Any) -> None:
        resource = type(self).resource
        held = record._held() if isinstance(record, RemoteModel) else {
            spec.name: getattr(record, spec.name) for spec in resource.fields}
        forget(self, resource, [name for name, value in held.items()
                                if value != self._remote_read[name]])
        for name, value in held.items():
            setattr(self, name, value)
        self._remember(saved=True)

    def _forget(self) -> None:
        resource = type(self).resource
        if resource.pk.read_only:
            # The service gave the key, and a create would give another.
            setattr(self, resource.pk.name, None)
        self._remember(saved=False,
                       given=[spec.name for spec in resource.fields if not spec.read_only])


def _record_of(declaration: Callable[..., Any], values: Mapping[str, Any]) -> Any:
    return declaration(**values)


def bound_model(service: Any, resource: ResourceSpec, declaration: type | None,
                backend: Any) -> RemoteModelMeta | None:
    """The model ``client()`` answers records of, bound to ``backend``; ``None``
    when a name of the resource collides with one of the model's, which leaves
    that client's records plain, as they once were."""
    if _name_problems(resource):
        return None
    contract = declaration.__dict__.get('__remote_service__') if declaration else None
    return RemoteModelMeta(resource.name, (RemoteModel,), {
        '__module__': __name__, '__qualname__': resource.name,
        '__doc__': f'A record of {resource.name}, read through the generated client.',
    }, _binding=(contract or service, resource, declaration, backend))


__all__ = ['MODEL_NAMES', 'RecordManager', 'RemoteModel', 'declared_models']
