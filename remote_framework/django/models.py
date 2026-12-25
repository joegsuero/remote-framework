"""The Django ``RemoteModel``: a remote resource as a Django model.

A model of a contract's resource for the places Django wants a model: forms,
the admin, querysets. Declared with ``contract=``, the contract decides its
fields, key and endpoint; written by hand, ``remote_service`` and
``remote_endpoint`` name them. Every database operation becomes an HTTP call through
:class:`~remote_framework.manager.RemoteManager`.

Its address was once ``remote_framework.models``; that alias was
removed before 0.5.0, the first published version. ``remote_framework.RemoteModel``
is the model that needs no framework (:mod:`remote_framework.remote_model`).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from typing import TYPE_CHECKING, Any, cast

try:
    from django.core import checks
    from django.core.exceptions import ValidationError
    from django.db import models
    from django.db.models.base import ModelBase
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.django is the Django adapter, and Django is not "
        "installed. Install the django extra: "
        "pip install 'remote-framework[django]'. The HTTP client, the "
        "contract and the CLI work without it.") from error

from ..deadlines import DeadlineExceeded
from ..exceptions import (
    ConfigurationError,
    InvalidFilter,
    RemoteAPIError,
    RemoteConnectionError,
)
from ..manager import RemoteManager
from ..resilience import CircuitOpen
from ..usage import watched_fields

if TYPE_CHECKING:
    from ..contract import ResourceSpec

#: Values Django uses for an unset field that must be read as "no primary key".
_EMPTY_PK_VALUES = (None, '')

#: What the contract decides for a RemoteModel(contract=...); set in the body
#: of the class it could only contradict the contract.
_DERIVED = {
    'pk_field': 'the contract\'s key',
    'remote_endpoint': 'the service\'s version and the resource\'s name',
    'remote_service': 'the service\'s name, which picks its REMOTE_SERVICES section',
}


class RemoteModelBase(ModelBase):
    """The metaclass of :class:`RemoteModel`: ``contract=`` becomes fields.

    ``class Stock(RemoteModel, contract=Inventory.Stock)`` adds a
    Django field per field of the contract, and the key, the endpoint, the
    service and a method per action, before ``ModelBase`` reads the class:
    Django collects fields while it builds the class, so adding them after,
    in ``__init_subclass__``, would leave them out of ``_meta``.
    Without ``contract=`` it is ``ModelBase``.
    """

    def __new__(mcs, name: str, bases: tuple[type, ...], attrs: dict[str, Any],
                contract: object = None, **kwargs: Any) -> RemoteModelBase:
        if contract is not None:
            attrs = _from_contract(name, attrs, contract)
        cls = super().__new__(mcs, name, bases, attrs, **kwargs)
        if contract is not None:
            from ..contract import contract_of
            # In place of what Django put for each field, once it has: it keeps
            # the value where Django does, and notes that the code read it.
            for field, watched in watched_fields(contract_of(attrs['remote_contract']),
                                                 attrs['resource']).items():
                setattr(cls, field, watched)
        return cls


def _from_contract(name: str, attrs: dict[str, Any], contract: object) -> dict[str, Any]:
    """``attrs`` with what the contract declares, or ConfigurationError naming
    every problem at once."""
    from ..contract import Resource, contract_of
    from ..model_fields import django_field
    from ..openapi import collection_path

    if not (isinstance(contract, type) and issubclass(contract, Resource)
            and contract is not Resource):
        raise TypeError(
            f'{name}: contract= takes a Resource of a service, such as '
            f'Inventory.Stock, not {contract!r}')
    service_class = contract.__dict__.get('__remote_service__')
    if service_class is None:
        raise TypeError(
            f'{name}: {contract.__name__} is not declared inside a @service class. A '
            f'remote model needs its service: the name picks the REMOTE_SERVICES '
            f'section and the version is part of the URL')
    service, resource = contract_of(service_class), contract_of(contract)

    problems: list[str] = []
    for attr, value in attrs.items():
        if isinstance(value, models.Field):
            problems.append(
                f'{attr}: a field declared in the class. The contract declares the '
                f'fields of {resource.name}: change it there, or write the model by hand')
        elif attr in _DERIVED:
            problems.append(f'{attr}: comes from the contract ({_DERIVED[attr]}); '
                            f'set here it could only contradict it')
    meta = attrs.get('Meta')
    if meta is not None and getattr(meta, 'managed', False):
        problems.append('Meta.managed = True: a remote model has no table here, and '
                        'Django would create one and migrate it')
    taken = _reserved_names()
    for spec in resource.fields:
        if spec.name in taken:
            problems.append(f'{resource.name}.{spec.name}: a RemoteModel already has '
                            f'{spec.name!r}, and the field would hide it')
    for action in resource.actions:
        if action.name in taken or action.name in attrs:
            problems.append(f'{resource.name}.{action.name}(): the action would hide '
                            f'{action.name!r} of the model')
    if problems:
        raise ConfigurationError(
            f'{name} cannot be the remote model of {service.name}.{resource.name}:\n'
            + '\n'.join(f'  - {problem}' for problem in problems))

    attrs = dict(attrs)
    names = {spec.name for spec in resource.fields}
    if 'id' not in names:
        attrs['id'] = None          # RemoteModel's default key field: not this one's
    # The mirror of the key, out of forms: the contract's key is the one shown.
    attrs['remote_id'] = models.CharField(primary_key=True, max_length=255, blank=True,
                                          default='', editable=False)
    for spec in resource.fields:
        attrs[spec.name] = django_field(spec)
    for action in resource.actions:
        attrs[action.name] = (_collection_action_method(action.name) if action.on_collection
                              else _action_method(action.name))
    if meta is None:
        meta = type('Meta', (), {})
    if not hasattr(meta, 'managed'):
        meta = type('Meta', (meta,), {'managed': False})
    attrs['Meta'] = meta
    # The @service class, not its spec: the protobuf lock is found next to the
    # module that declares it, which a spec does not know.
    attrs.update(resource=resource, remote_contract=service_class, pk_field=resource.pk.name,
                 remote_service=service.name,
                 remote_endpoint=collection_path(service, resource).lstrip('/'))
    return attrs


def _reserved_names() -> set[str]:
    # Every attribute a model has, from Django and from RemoteModel, but the
    # default key field, which a contract's own `id` replaces.
    return (set(dir(RemoteModel)) | {'resource', 'remote_contract', 'DoesNotExist',
                                     'MultipleObjectsReturned'}) - {'id'}


def _action_method(name: str) -> Callable[..., Any]:
    def act(self: RemoteModel, idempotency_key: str | None = None, **params: Any) -> Any:
        return self._act(name, params, idempotency_key)
    act.__name__ = name
    act.__doc__ = (f'Run the contract\'s action {name!r} on this record; the '
                   f'record after it (this instance, updated), its answer, or None.')
    return act


def _collection_action_method(name: str) -> classmethod[Any, Any, Any]:
    def act(cls: type[RemoteModel], /, idempotency_key: str | None = None, **params: Any) -> Any:
        from ..client import _keyed, acted, checked_action
        spec = checked_action(cast('ResourceSpec', cls.resource), name, params)
        return acted(cls, spec, cls._get_backend().act(
            cls, None, spec, params, **_keyed(idempotency_key)))
    act.__name__ = name
    act.__doc__ = (f"Run the contract's action {name!r} on the collection, with no "
                   f"record: the message it answers, or None.")
    return classmethod(act)


def _contract_values(resource: ResourceSpec, values: Mapping[str, Any]) -> dict[str, Any]:
    """``values`` as the model holds them: a scalar as its contract type, a
    list or a message in its wire form (what a ``JSONField`` holds).

    They come from a backend in their wire form, or from code and forms as
    Python values; both end the same. A value that cannot be read is left as
    it is, for ``full_clean()`` or the service to name.
    """
    from ..handler import from_json, to_wire
    out = dict(values)
    for spec in resource.fields:
        if out.get(spec.name) is None:
            continue
        try:
            value = from_json(spec, out[spec.name])
            out[spec.name] = to_wire(spec, value) if spec.stored_as_json else value
        except (TypeError, ValueError, AttributeError):
            pass
    return out


def _sent(resource: ResourceSpec, values: Mapping[str, Any]) -> dict[str, Any]:
    """Field values as a backend sends them: Python values, a message as a dict."""
    from ..handler import from_json
    out: dict[str, Any] = {}
    for name, value in values.items():
        spec = resource.field(name)
        try:
            out[name] = from_json(spec, value) if spec.stored_as_json else value
        except (TypeError, ValueError, AttributeError):
            out[name] = value
    return out



def _held(instance: Any, name: str) -> Any:
    """A value as the instance keeps it: the library's own reading, which is not
    the caller's code using a deprecated field."""
    own = getattr(instance, '__dict__', {})
    return own[name] if name in own else getattr(instance, name)


class RemoteModel(models.Model, metaclass=RemoteModelBase):
    """Base class for remote models.

    Identity note: ``remote_id`` is Django's primary key and mirrors whatever
    field the remote service uses as its identifier. Which field that is comes
    from ``pk_field`` (``'id'`` by default). Both are nullable/blank because a
    freshly built instance has no remote identity yet -- that is precisely how
    ``save()`` tells a create from an update.
    """

    # Django's primary key. A mirror of the remote identifier, kept as text so
    # it can hold an int id, a UUID or a slug without changing the base class.
    remote_id = models.CharField(
        primary_key=True, max_length=255, blank=True, default='')
    # The remote identifier itself, under its default name. Nullable: an
    # unsaved instance genuinely has no id yet.
    id = models.BigIntegerField(null=True, blank=True, default=None)

    #: The ``REMOTE_SERVICES`` section this model's service is configured in.
    remote_service: str | None = None
    remote_base_url: str | None = None
    remote_endpoint: str | None = None
    remote_backend: str | None = None
    remote_auth_method: str | None = None
    remote_auth_config: dict[str, Any] | None = None
    remote_timeout: float | None = None
    remote_max_retries: int | None = None

    # Override in the model definition when the remote PK is another field.
    pk_field = 'id'

    #: The ``ResourceSpec`` of a model declared with ``contract=``, else None.
    resource: ResourceSpec | None = None
    #: Its ``@service`` class (``contract_of()`` gives the ``ServiceSpec``).
    remote_contract: type | None = None

    class Meta:
        abstract = True
        managed = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._raw_data = kwargs.copy()
        if self.resource is not None:
            kwargs = _contract_values(self.resource, kwargs)
        pk_value = kwargs.get(self.pk_field)
        if pk_value is not None:
            kwargs['remote_id'] = pk_value
        super().__init__(*args, **kwargs)

    def json(self) -> dict[str, Any]:
        return self._raw_data

    @classmethod
    def get_remote_base_url(cls) -> str | None:
        return cls.remote_base_url

    @classmethod
    def get_remote_endpoint(cls) -> str:
        if cls.remote_endpoint:
            return cls.remote_endpoint
        model_name = getattr(cls._meta, 'model_name', None) if hasattr(cls, '_meta') else cls.__name__.lower()
        return f"{model_name}s/"

    objects = RemoteManager()

    # --- HELPER METHODS ---

    @classmethod
    def _get_backend(cls) -> Any:
        """Gets cached backend instance from manager."""
        # Any: the model calls act(), which every backend has and BaseBackend
        # does not declare.
        return cls.objects.get_backend()

    def _get_serializable_data(self, update_fields: Collection[str] | None = None,
                               creating: bool = True) -> dict[str, Any]:
        """Prepares the data dictionary to send to the API."""
        if self.resource is not None:
            # What the contract lets a write carry: never a read-only field,
            # and the key only when it is given in the create.
            names = [spec.name for spec in self.resource.fields
                     if not spec.read_only and (creating or not spec.pk)
                     and (not update_fields or spec.name in update_fields)]
            return _sent(self.resource, {name: _held(self, name) for name in names})
        all_field_names = [
            f.name for f in self._meta.fields if not f.primary_key]

        fields_to_save = (
            [f for f in update_fields if f in all_field_names]
            if update_fields else all_field_names
        )

        # Get values using self.__dict__ for efficiency/simplicity
        return {
            field_name: getattr(self, field_name)
            for field_name in fields_to_save
            if hasattr(self, field_name)
        }

    def _update_self_from_instance(self, instance: Any) -> None:
        """Updates current instance state with data from backend."""
        if not instance:
            return

        for field in self._meta.fields:
            field_name = field.name
            if field_name in getattr(instance, '__dict__', ()) or hasattr(instance, field_name):
                setattr(self, field_name, _held(instance, field_name))

        if hasattr(instance, '_raw_data'):
            self._raw_data = instance._raw_data

        # Mirror the remote identifier into remote_id (Django's PK).
        remote_pk_value = getattr(self, self.pk_field, None)
        if (remote_pk_value not in _EMPTY_PK_VALUES
                and self.remote_id in _EMPTY_PK_VALUES):
            self.remote_id = remote_pk_value

    def _get_pk_value(self) -> Any:
        """Return the remote primary key, or ``None`` when the object is new.

        Django initialises an unset ``CharField`` primary key to ``''``, not to
        ``None``. Reading ``self.pk`` alone therefore makes every brand-new
        instance look like an existing one, and ``save()`` issues a PUT against
        a URL with no id. Both empty forms are normalised here.
        """
        for candidate in (self.pk, getattr(self, self.pk_field, None)):
            if candidate not in _EMPTY_PK_VALUES:
                return candidate
        return None

    def _remote_create(self, backend: Any) -> None:
        """Handles the CREATE operation."""
        data = self._get_serializable_data()
        self._judge('create', data)
        created_instance = backend.create(self.__class__, data=data)
        self._update_self_from_instance(created_instance)

    def _remote_update(self, backend: Any, pk_value: Any,
                       update_fields: Collection[str] | None,
                       if_unchanged: Mapping[str, Any] | None = None) -> None:
        """Handles the UPDATE operation (PATCH or PUT)."""
        if if_unchanged is not None and (self.resource is None or not update_fields):
            # A server that knows nothing of the condition would ignore it, and
            # a full update writes fields nobody decided on.
            raise ValueError('if_unchanged= goes with update_fields=, on a model declared '
                             'with contract=')
        data = self._get_serializable_data(update_fields=update_fields, creating=False)
        self._judge('update', data)

        # Use PATCH if update_fields is present and backend supports it
        if update_fields and hasattr(backend, 'patch'):
            condition = {}
            if self.resource is not None and if_unchanged is not None:
                from ..client import on_condition
                condition = on_condition(self.resource, if_unchanged)
            updated_instance = backend.patch(
                self.__class__, pk_value, data=data, **condition)
        else:
            # For PUT/full update, ensure all fields are sent if update_fields was passed
            if update_fields:
                data = self._get_serializable_data(creating=False)  # Full data

            updated_instance = backend.update(
                self.__class__, pk_value, data=data)

        self._update_self_from_instance(updated_instance)

    def save(self, force_insert: bool = False, force_update: bool = False,
             update_fields: Collection[str] | None = None,
             if_unchanged: Mapping[str, Any] | None = None) -> None:
        """Saves instance to the remote service (CREATE or UPDATE).

        With ``update_fields``, ``if_unchanged`` maps fields to the values they
        were read with: if the service holds others by now, nothing is written
        and it is a ``RemoteConflict``.
        """
        if force_insert and force_update:
            raise ValueError("Cannot force both insert and update")

        backend = self._get_backend()
        pk_value = self._get_pk_value()

        # Determine if it's a create operation
        is_create = force_insert or (pk_value is None and not force_update)

        try:
            if is_create and if_unchanged is not None:
                raise ValueError('if_unchanged= is for a record the service already has')
            if is_create:
                self._remote_create(backend)
            elif pk_value is not None:
                self._remote_update(backend, pk_value, update_fields, if_unchanged)
            else:
                # Should not happen if logic is correct, but handles a safe fallback
                raise ValueError(
                    "Cannot update an object without a primary key.")

        except (RemoteAPIError, RemoteConnectionError, CircuitOpen,
                DeadlineExceeded, InvalidFilter):
            # Already carries status_code and body; flattening it here would
            # report a 400 validation error as a connection failure.
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to save object: {e}") from e

    def delete(self, get_instance: bool = False, **kwargs: Any) -> Any:
        """Deletes instance from the remote service."""
        pk_value = self._get_pk_value()
        if pk_value is None:
            raise ValueError(
                f"{self._meta.object_name} object can't be deleted because "
                f"its primary key attribute is set to None."
            )

        if self.resource is not None:
            from ..client import require
            require(self.resource, 'delete')
        backend = self._get_backend()

        try:
            # get_instance= only when asked for: a backend written against
            # BaseBackend before it declared the argument still deletes.
            if get_instance:
                deleted_data = backend.delete(self.__class__, pk_value, get_instance=True)
            else:
                deleted_data = backend.delete(self.__class__, pk_value)

            if deleted_data:
                self._update_self_from_instance(deleted_data)

            # Clear the primary key fields after a successful delete
            # Django's own delete() sets pk to None; _get_pk_value() reads
            # both None and '' as "no identity".
            setattr(self, self.pk_field, None)
            self.remote_id = None

            return deleted_data

        except (RemoteAPIError, RemoteConnectionError, CircuitOpen,
                DeadlineExceeded):
            raise
        except Exception as e:
            raise RemoteConnectionError(f"Failed to delete object: {e}") from e

    # --- the contract ------------------------------------------------------

    def _judge(self, operation: str, data: Mapping[str, Any]) -> None:
        """Refuse, before the request, a write the contract does not allow."""
        if self.resource is None:
            return
        from ..client import refuse_unwritable, require
        require(self.resource, operation)
        refuse_unwritable(self.resource, data)

    def clean(self) -> None:
        """The contract's judgement of every writable field, as a form shows it."""
        super().clean()
        if self.resource is None:
            return
        from ..client import _out_of_bounds
        values = _sent(self.resource, {spec.name: getattr(self, spec.name)
                                       for spec in self.resource.fields})
        errors: dict[str, list[str]] = {}
        for spec in self.resource.fields:
            problem = None if spec.read_only else _out_of_bounds(spec, values[spec.name])
            if problem:
                errors[spec.name] = [problem]
        if errors:
            raise ValidationError(errors)

    def validate_unique(self, exclude: Collection[str] | None = None) -> None:
        # Uniqueness is the service's to judge, on its own data: Django's check
        # would ask the service for remote_id, a filter no contract declares.
        if self.resource is None:
            super().validate_unique(exclude=exclude)

    def _act(self, name: str, params: Mapping[str, Any], idempotency_key: str | None) -> Any:
        from ..client import _keyed, acted, checked_action
        pk = self._get_pk_value()
        if pk is None:
            raise ValueError(f'{self._meta.object_name}.{name}() runs on a saved record, '
                             f'and this one has no key yet: save() it first')
        # Action methods exist only on a model declared with contract=.
        spec = checked_action(cast('ResourceSpec', self.resource), name, params)
        answer = acted(type(self), spec, self._get_backend().act(
            type(self), pk, spec, params, **_keyed(idempotency_key)))
        if spec.returns != 'record' or answer is None:
            return answer
        self._update_self_from_instance(answer)
        return self

    @classmethod
    def check(cls, **kwargs: Any) -> list[Any]:
        errors = super().check(**kwargs)
        declared = [field.name for field in cls._meta.local_fields
                    if field.primary_key and field.name != 'remote_id']
        if not declared:
            return errors
        # Django's E026 says there are two keys; the reason, and the fix, are
        # that a RemoteModel's Django key is remote_id.
        return [error for error in errors if error.id != 'models.E026'] + [checks.Error(
            f"{declared[0]} is declared with primary_key=True, and a RemoteModel's "
            f"Django key is remote_id, which mirrors the remote one",
            hint=f"Drop primary_key=True and set pk_field = {declared[0]!r}; or "
                 f"declare the model with contract=, which takes the key from the "
                 f"contract.",
            obj=cls, id='remote_framework.E001')]

