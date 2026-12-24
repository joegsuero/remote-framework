"""Records of another resource, read together with the ones that refer to them.

An order holds the key of its product, which another service has. Reading each
one as the loop reaches it is a request per order. ``with_related()`` collects
the keys of all of them and asks for those records at once::

    orders = shop.Order.objects.filter(customer=7).with_related(product=catalog.Product)
    for order in orders:
        order.related['product'].name

What it takes is what the contract declares: a field with ``ref=``, and the
resource that ``ref`` names. The records come through that resource's own
client, so they are what its service lets this caller see. Nothing is kept
beyond the queryset: the next one asks again, unless their contract has ``cache=``.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from .contract import FieldSpec, ServiceSpec, contract_of
from .exceptions import InvalidFilter

if TYPE_CHECKING:
    from .client import ContractQuerySet
    from .contract import ResourceSpec

#: Where the records loaded beside one are: ``order.related['product']``.
ATTRIBUTE = 'related'


@dataclasses.dataclass(frozen=True)
class Relation:
    """One path from a record to a key, and the queryset its records come from."""

    path: str
    names: tuple[str, ...]
    #: Whether a list is on the way, so one record holds several keys.
    several: bool
    target: ContractQuerySet
    #: What was passed, to ask once for two fields of the same resource.
    given: object

    def keys(self, record: Any) -> list[Any]:
        """The keys ``record`` holds at the path, without the nulls."""
        held = [record]
        for name in self.names:
            held = [item for value in held for item in _each(_get(value, name))]
        return held

    def of(self, record: Any, found: Mapping[Any, Any]) -> Any:
        """What ``record.related[path]`` is: a record or ``None``; with a list on
        the way, the records by key, without those that do not exist."""
        keys = self.keys(record)
        if self.several:
            return {key: found[key] for key in keys if key in found}
        return found.get(keys[0]) if keys else None


def _get(value: Any, name: str) -> Any:
    # A Django model holds a message as the dict that travels.
    return value.get(name) if isinstance(value, Mapping) else getattr(value, name)


def _each(value: Any) -> Iterable[Any]:
    if value is None:
        return ()
    return value if isinstance(value, (list, tuple)) else (value,)


def relations(resource: ResourceSpec, service: str, owner: object,
              given: Mapping[str, Any]) -> dict[str, Relation]:
    """The relations of a ``with_related()`` call, or the refusal of one that the
    contracts do not have, before any request."""
    if any(spec.name == ATTRIBUTE for spec in resource.fields) or hasattr(owner, ATTRIBUTE) \
            or any(act.name == ATTRIBUTE for act in resource.actions):
        raise TypeError(f'{resource.name} has a {ATTRIBUTE!r} of its own, which is where '
                        f'with_related() leaves what it loads. Read the other records with '
                        f'in_bulk()')
    return {path: _relation(resource, service, path, value) for path, value in given.items()}


def _relation(resource: ResourceSpec, service: str, path: str, given: Any) -> Relation:
    where = f'{resource.name}.with_related({path}=...)'
    field, names, several = _walk(resource, path, where)
    if field.ref is None:
        raise InvalidFilter(f"{where}: {path} holds no key of another resource. If it "
                            f"does, declare it in the contract: Field(ref='catalog.Product')")
    target = _queryset(given, where)
    other = target.model.resource
    named = f'{service_name(target.model)}.{other.name}'
    wanted = field.ref if field.ref_service else f'{service}.{field.ref}'
    if named != wanted:
        raise InvalidFilter(f'{where}: {path} refers to {wanted}, not to {named}')
    if other.pk.type is not field.type:
        raise InvalidFilter(f'{where}: {path} is {field.type.__name__} and the key of '
                            f'{named} is {other.pk.type.__name__}, so none would be found')
    if 'list' not in other.operations or 'in' not in other.pk.lookups:
        raise InvalidFilter(
            f"{where}: {named} cannot be asked for many keys at once, and one request per "
            f"record is what with_related() is there to avoid. Its contract needs 'list' in "
            f"operations and {other.pk.name}: {other.pk.type.__name__} = Field(pk=True, "
            f"filterable=['exact', 'in'])")
    if target._limit is not None or target._offset:
        raise InvalidFilter(f'{where}: a slice of {named} would leave out records that exist')
    if not target._gives_records():
        raise InvalidFilter(f'{where}: takes a queryset of records, without values(), '
                            f'values_list() or raw()')
    return Relation(path, names, several, target, given)


def _walk(resource: ResourceSpec, path: str,
          where: str) -> tuple[FieldSpec, tuple[str, ...], bool]:
    """The field at ``path``, through the messages that hold it: ``lines__product``."""
    fields: Sequence[FieldSpec] = resource.fields
    names = tuple(path.split('__'))
    walked: list[FieldSpec] = []
    for index, name in enumerate(names):
        found = next((spec for spec in fields if spec.name == name), None)
        if found is None:
            raise InvalidFilter(f'{where}: {"__".join(names[:index + 1])} is not a field of '
                                f'{resource.name}')
        walked.append(found)
        fields = found.message.fields if found.message is not None else ()
    return walked[-1], names, any(field.many for field in walked)


def references(fields: Iterable[FieldSpec], before: str = '') -> Iterator[str]:
    """The path of every reference among ``fields``, also inside their messages."""
    for field in fields:
        if field.ref is not None:
            yield before + field.name
        if field.message is not None:
            yield from references(field.message.fields, f'{before}{field.name}__')


def _queryset(given: Any, where: str) -> ContractQuerySet:
    from .client import ContractQuerySet
    found = given if isinstance(given, ContractQuerySet) else getattr(given, 'objects', given)
    if not isinstance(found, ContractQuerySet) and hasattr(found, 'get_queryset'):
        found = found.get_queryset()        # the manager of a RemoteModel
    if not isinstance(found, ContractQuerySet):
        raise TypeError(f'{where}: takes a resource of a client, such as catalog.Product, a '
                        f'RemoteModel or a queryset of either, not {given!r}')
    return found


def service_name(model: Any) -> str:
    """The service of what a queryset is over: a client's resource or a model."""
    service = model.remote_contract
    return (service if isinstance(service, ServiceSpec) else contract_of(service)).name


def wanted(related: Iterable[Relation],
           records: Sequence[Any]) -> Iterator[tuple[list[Relation], list[Any]]]:
    """``(relations, keys)`` for each resource to ask: once each, however many
    fields refer to it."""
    grouped: dict[int, list[Relation]] = {}
    for relation in related:
        grouped.setdefault(id(relation.given), []).append(relation)
    for group in grouped.values():
        keys = dict.fromkeys(key for relation in group for record in records
                             for key in relation.keys(record))
        yield group, list(keys)


def attach(records: Iterable[Any], related: Iterable[Relation],
           found: Mapping[str, Mapping[Any, Any]]) -> None:
    """Leave in each record what was found for it."""
    related = list(related)
    for record in records:
        setattr(record, ATTRIBUTE, {relation.path: relation.of(record, found[relation.path])
                                    for relation in related})


def forget(record: Any, resource: ResourceSpec, changed: Iterable[str]) -> None:
    """Drop from ``record`` what was loaded for fields that hold something else now:
    a ``KeyError`` is better than the product the order no longer has."""
    loaded = vars(record).get(ATTRIBUTE)
    if not loaded or any(spec.name == ATTRIBUTE for spec in resource.fields):
        return
    changed = set(changed)
    setattr(record, ATTRIBUTE, {path: value for path, value in loaded.items()
                                if path.split('__')[0] not in changed})
