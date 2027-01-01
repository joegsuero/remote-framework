"""What changed between two versions of a contract, and what it breaks.

A contract is only worth versioning if a breaking change cannot slip into the
same version unnoticed. This module compares two contracts --
typically the ``openapi.json`` committed last time against the declaration as
it stands -- and sorts every difference into breaking or compatible, from the
side that cannot be redeployed at will: a client built against the old
contract, talking to a server that now serves the new one.

- Removing anything a client can use breaks it: a resource, an operation, a
  field, a lookup, a search, an ordering. So does changing a type, letting a
  field become null, or identifying records by another field.
- Tightening what a write accepts -- a shorter ``max_length``, a field that no
  longer takes null, a tighter bound, a longer ``min_length``, a new pattern
, a higher ``min_items`` or a lower ``max_items`` --
  breaks only a field a client writes. So does
  changing what a write means: a field a create now requires, a
  writable field turned read-only, a default removed or changed.
- Moving an action between the record and the collection breaks every
  client: it is called at another path.
- A business error an operation may answer with is read, never written: a
  new one is compatible, since a client that does not know it still gets an
  error with its status. Changing its code or status, or the values it
  carries, breaks the client that catches it.
- Adding anything, or loosening it, is compatible.
- An event is read by consumers nobody asks, and both ways at once: one with the old
  contract reads what is sent from now on, and one with the new contract reads what was
  written before and still waits in an outbox or a queue. So adding a field breaks it too,
  unless the field has a default or can be null, which is how one without it is read. A
  limit or a choice is no promise to a consumer, and changing it breaks none.
- A Message is compared field by field wherever it is used, with the same
  rules, under ``Order.lines.quantity``; renaming it is compatible, since
  neither JSON nor protobuf carries the name.

Within one version a breaking change fails; that is what ``remote contract
diff`` exits 1 for in CI. Across a new major version the same changes are
expected, and are reported without failing -- with one exception: removing a
field that was never deprecated fails even then. Deprecating it first
is what tells the clients of the old version to stop using it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from .contract import _type_name, default_event_type

if TYPE_CHECKING:
    from .contract import (
        ActionSpec,
        ErrorSpec,
        EventSpec,
        FieldSpec,
        MessageSpec,
        ResourceSpec,
        ServiceSpec,
    )

    #: One side of a bound: ``(value, exclusive)``, or ``None`` when it is open.
    _Bounded = tuple[Any, bool]
    _Side = _Bounded | None

BREAKING = 'breaking'
COMPATIBLE = 'compatible'

_WRITES = ('create', 'update')

_NEVER_DEPRECATED = ('. It was never deprecated: deprecate it first, in a version its consumers '
                     'run, and remove it in a later one')


@dataclass(frozen=True)
class Change:
    """One difference: whether it breaks clients, where, and what it does."""

    kind: str
    where: str
    what: str
    #: What a new version does not announce, and so fails whatever the version: a removal
    #: with no deprecation before it, and an event that changes under the type it had.
    unannounced: bool = False

    @property
    def breaking(self) -> bool:
        return self.kind == BREAKING


@dataclass(frozen=True)
class Diff:
    """Every difference between two versions of one service."""

    old: ServiceSpec
    new: ServiceSpec
    changes: tuple[Change, ...]

    @property
    def breaking(self) -> tuple[Change, ...]:
        return tuple(change for change in self.changes if change.breaking)

    @property
    def compatible(self) -> tuple[Change, ...]:
        return tuple(change for change in self.changes if not change.breaking)

    @property
    def new_version(self) -> bool:
        return self.new.version != self.old.version

    @property
    def fails(self) -> bool:
        """A breaking change the version does not announce, or a removal
        nothing announced."""
        if any(change.unannounced for change in self.changes):
            return True
        return bool(self.breaking) and not self.new_version

    def as_dict(self) -> dict[str, Any]:
        return {
            'service': self.new.name,
            'old_version': self.old.version,
            'new_version': self.new.version,
            'fails': self.fails,
            'changes': [{'kind': c.kind, 'where': c.where, 'what': c.what}
                        for c in self.changes],
        }


def diff(old: ServiceSpec, new: ServiceSpec) -> Diff:
    """Compare two versions of a contract, both ``ServiceSpec``.

    Raises ``ValueError`` when they cannot be compared at all: two different
    services, or a new side older than the old one.
    """
    if old.name != new.name:
        raise ValueError(
            f"{old.name!r} and {new.name!r} are different services; a diff "
            f"compares two versions of the same one")
    if _major(new.version) < _major(old.version):
        raise ValueError(
            f"the new side is {new.version} and the old one {old.version}: "
            f"the arguments are the wrong way round, old first")

    changes: list[Change] = []
    old_resources = {r.name: r for r in old.resources}
    new_resources = {r.name: r for r in new.resources}
    for name, before in old_resources.items():
        after = new_resources.get(name)
        if after is None:
            changes.append(Change(
                BREAKING, name,
                'was removed: a client that reads or writes it finds nothing '
                'there'))
        else:
            changes += _resource_changes(before, after)
    changes += [Change(COMPATIBLE, name, 'was added')
                for name in new_resources if name not in old_resources]
    changes += _event_changes(old, new)
    if new.deprecated and not old.deprecated:
        changes.append(Change(COMPATIBLE, f'{new.name} {new.version}',
                              f'is deprecated now: {new.deprecated}'))
    return Diff(old=old, new=new, changes=tuple(changes))


def _event_changes(old: ServiceSpec, new: ServiceSpec) -> list[Change]:
    changes: list[Change] = []
    new_events = {event.name: event for event in new.events}
    for before in old.events:
        after = new_events.get(before.name)
        if after is None:
            changes.append(Change(
                BREAKING, before.name,
                'was removed: a consumer waits for it and it never comes'
                + _NEVER_DEPRECATED * (not before.deprecated),
                unannounced=before.deprecated is None))
            continue
        # Of another version, each with the type its own gives it: nobody is sent both.
        apart = old.version != new.version and _own_type(old, before) and _own_type(new, after)
        if before.type != after.type and not apart:
            changes.append(Change(
                BREAKING, after.name,
                f'has the type {after.type} instead of {before.type}: a consumer that looks '
                f'for the old one never finds it'))
        if after.deprecated and not before.deprecated:
            changes.append(Change(COMPATIBLE, after.name,
                                  f'is deprecated now: {after.deprecated}'))
        elif before.deprecated and not after.deprecated:
            changes.append(Change(COMPATIBLE, after.name, 'is no longer deprecated'))
        inside = _read_changes(after.name, before.fields, after.fields)
        if old.version != new.version and before.type == after.type:
            inside = [Change(BREAKING, change.where,
                             f'{change.what}. Its type is still {after.type}, so the consumers '
                             f'of {old.version} are sent it: give it another',
                             unannounced=True) if change.breaking else change
                      for change in inside]
        changes += inside
    known = {event.name for event in old.events}
    return changes + [Change(COMPATIBLE, event.name, 'was added')
                      for event in new.events if event.name not in known]


def _own_type(service: ServiceSpec, event: EventSpec) -> bool:
    return event.type == default_event_type(service.name, service.version, event.name)


def _read_changes(where: str, old: Iterable[FieldSpec],
                  new: Iterable[FieldSpec]) -> list[Change]:
    """The fields of an event, or of a message it holds: read by both contracts."""
    changes: list[Change] = []
    new_fields = {field.name: field for field in new}
    old_fields = {field.name: field for field in old}
    for name, before in old_fields.items():
        inner = f'{where}.{name}'
        after = new_fields.get(name)
        if after is None:
            changes.append(Change(
                BREAKING, inner,
                'was removed: a consumer that reads it finds it missing'
                + _NEVER_DEPRECATED * (not before.deprecated),
                unannounced=before.deprecated is None))
            continue
        changes += _read_field_changes(inner, before, after)
    for name, added in new_fields.items():
        if name in old_fields:
            continue
        changes.append(
            Change(COMPATIBLE, f'{where}.{name}', 'was added')
            if added.has_default or added.nullable else
            Change(BREAKING, f'{where}.{name}',
                   'was added with no default: one written before, which still waits in an '
                   'outbox or a queue, is refused by a consumer with the new contract. Give '
                   'it a default, or let it be null'))
    return changes


def _read_field_changes(where: str, old: FieldSpec, new: FieldSpec) -> list[Change]:
    if not _same_type(old, new) or old.many != new.many:
        before, after = (f"{'a list of ' * field.many}{_type_name(field.type)}"
                         for field in (old, new))
        return [Change(BREAKING, where,
                       f'changed from {before} to {after}: a consumer still reads {before}, '
                       f'and one with the new contract is refused what was written before')]
    changes: list[Change] = []
    if new.nullable and not old.nullable:
        changes.append(Change(BREAKING, where,
                              'can now be null: a consumer that counts on a value breaks on '
                              'the first null'))
    elif old.nullable and not new.nullable:
        changes.append(Change(BREAKING, where,
                              'can no longer be null: one written before with a null, which '
                              'still waits in an outbox or a queue, is refused by a consumer '
                              'with the new contract'))
    elif old.has_default and not new.has_default and not new.nullable:
        changes.append(Change(BREAKING, where,
                              'has no default now: one written before the field existed is '
                              'refused by a consumer with the new contract'))
    if new.has_default and old.default != new.default:
        changes.append(Change(COMPATIBLE, where,
                              f'is read as {new.default!r} now when an event does not say it'))
    if old.ref != new.ref:
        changes.append(Change(BREAKING, where,
                              f'refers to {new.ref} instead of {old.ref}: the key a consumer '
                              f'reads names another kind of record')
                       if old.ref is not None and new.ref is not None else
                       Change(COMPATIBLE, where,
                              f'is declared a reference to {new.ref}' if new.ref is not None else
                              f'is no longer declared a reference to {old.ref}'))
    if new.deprecated and not old.deprecated:
        changes.append(Change(COMPATIBLE, where, f'is deprecated now: {new.deprecated}'))
    elif old.deprecated and not new.deprecated:
        changes.append(Change(COMPATIBLE, where, 'is no longer deprecated'))
    if old.choices != new.choices:
        changes.append(Change(
            COMPATIBLE, where,
            f"is one of {', '.join(map(str, new.choices))} now: a consumer may read a value it "
            f"does not know" if new.choices else 'is no longer limited to a list of values'))
    # A tighter limit refuses nobody: no consumer writes it.
    changes += _length_changes(where, old.max_length, new.max_length, False)
    changes += _constraint_changes(where, old, new, False)
    changes += _count_changes(where, old, new, False)
    if old.message is not None and new.message is not None:
        if old.message.name != new.message.name:
            changes.append(Change(COMPATIBLE, where,
                                  f'holds {new.message.name} instead of {old.message.name}, '
                                  f'with the same rules for every field below'))
        changes += _read_changes(where, old.message.fields, new.message.fields)
    return changes


def _major(version: str) -> int:
    return int(version[1:])


def _resource_changes(old: ResourceSpec, new: ResourceSpec) -> list[Change]:
    name = new.name
    changes: list[Change] = []
    changes += [Change(BREAKING, name,
                       f'no longer allows {op}: a client that calls it is '
                       f'refused')
                for op in old.operations if op not in new.operations]
    changes += [Change(COMPATIBLE, name, f'now allows {op}')
                for op in new.operations if op not in old.operations]

    if old.pk.name != new.pk.name:
        changes.append(Change(
            BREAKING, name,
            f'is identified by {new.pk.name} instead of {old.pk.name}: the URL '
            f'of every record changes'))

    if old.path != new.path:
        changes.append(Change(
            BREAKING, name,
            f'is served at {new.path}/ instead of {old.path}/: a client that asks for '
            f'the old URL gets a 404'))

    changes += _batch_changes(name, old, new)
    if old.cache != new.cache:
        changes.append(Change(COMPATIBLE, name, (
            'is asked on every read now' if new.cache is None else
            f'may be up to {new.cache} s old when a client reads it now')))
    changes += _page_changes(name, old, new)
    changes += _action_changes(name, old, new)
    for op in new.operations:
        if op in old.operations:
            changes += _caller_changes(f'{name} {op}', old.callers_for(op),
                                       new.callers_for(op))
            changes += _error_changes(f'{name} {op}', old.errors_for(op), new.errors_for(op))

    writable = any(op in new.operations for op in _WRITES)
    creates = 'create' in new.operations
    old_fields = {f.name: f for f in old.fields}
    new_fields = {f.name: f for f in new.fields}
    for field_name, before in old_fields.items():
        where = f'{name}.{field_name}'
        after = new_fields.get(field_name)
        if after is None:
            changes.append(Change(
                BREAKING, where,
                'was removed: a client that reads it finds it missing, and '
                'one that filters, searches or orders by it is refused'
                + ('' if before.deprecated else
                   '. It was never deprecated: deprecate it first, in a version '
                   'its clients run, and remove it in a later one'),
                unannounced=before.deprecated is None))
        else:
            changes += _field_changes(where, before, after, writable)
            changes += _write_changes(where, before, after, writable, creates)
            changes += _write_only_changes(where, before, after)
    for field_name, added in new_fields.items():
        if field_name in old_fields:
            continue
        changes.append(
            Change(BREAKING, f'{name}.{field_name}',
                   'was added as required on create: a client that does not '
                   'send it is refused')
            if creates and added.required else
            Change(COMPATIBLE, f'{name}.{field_name}', 'was added'))
    return changes


def _write_only_changes(where: str, old: FieldSpec, new: FieldSpec) -> list[Change]:
    """Whether an answer still carries the field."""
    if new.write_only and not old.write_only:
        return [Change(BREAKING, where,
                       'is write-only now: a client that reads it finds it missing '
                       'from every answer')]
    if old.write_only and not new.write_only:
        return [Change(COMPATIBLE, where, 'is in every answer now')]
    return []


def _same_type(old: FieldSpec, new: FieldSpec) -> bool:
    if old.message is not None and new.message is not None:
        return True       # compared field by field, below
    return old.type is new.type


def _field_changes(where: str, old: FieldSpec, new: FieldSpec, writable: bool) -> list[Change]:
    if not _same_type(old, new):
        # Lookups and lengths are then compared across types, which says
        # nothing a reader can use: the type change is the news.
        before, after = _type_name(old.type), _type_name(new.type)
        return [Change(BREAKING, where,
                       f'changed from {before} to {after}: a client still '
                       f'reads and sends {before}')]

    if old.many != new.many:
        return [Change(BREAKING, where,
                       'is a list now: a client still reads and sends one value'
                       if new.many else
                       'is one value now: a client still reads and sends a list')]

    changes = _choice_changes(where, old, new)
    if new.deprecated and not old.deprecated:
        changes.append(Change(COMPATIBLE, where, f'is deprecated now: {new.deprecated}'))
    elif old.deprecated and not new.deprecated:
        changes.append(Change(COMPATIBLE, where, 'is no longer deprecated'))
    if old.ref != new.ref:
        if old.ref is not None and new.ref is not None:
            changes.append(Change(
                BREAKING, where,
                f'refers to {new.ref} instead of {old.ref}: the key a client '
                f'holds now names another kind of record'))
        elif new.ref is not None:
            changes.append(Change(COMPATIBLE, where, f'is declared a reference to {new.ref}'))
        else:
            changes.append(Change(COMPATIBLE, where,
                                  f'is no longer declared a reference to {old.ref}'))
    if new.nullable and not old.nullable:
        changes.append(Change(
            BREAKING, where,
            'can now be null: a client that counts on a value breaks on the '
            'first null'))
    elif old.nullable and not new.nullable:
        changes.append(
            Change(BREAKING, where,
                   'can no longer be null: a client that writes null to it is '
                   'refused')
            if writable else
            Change(COMPATIBLE, where, 'is never null now'))

    changes += [Change(BREAKING, where,
                       f'can no longer be filtered with {lookup}: a client '
                       f'that filters that way is refused')
                for lookup in old.lookups if lookup not in new.lookups]
    changes += [Change(COMPATIBLE, where, f'can now be filtered with {lookup}')
                for lookup in new.lookups if lookup not in old.lookups]

    if old.searchable and not new.searchable:
        changes.append(Change(
            BREAKING, where,
            'is no longer searched: a search stops finding records by it'))
    elif new.searchable and not old.searchable:
        changes.append(Change(COMPATIBLE, where, 'is searched now'))

    if old.orderable and not new.orderable:
        changes.append(Change(
            BREAKING, where,
            'can no longer be ordered by: a client that orders by it is '
            'refused'))
    elif new.orderable and not old.orderable:
        changes.append(Change(COMPATIBLE, where, 'can be ordered by now'))

    # What no client writes cannot refuse a client for being tighter.
    written = writable and not new.read_only
    if old.message is not None and new.message is not None:
        changes += _message_changes(where, old.message, new.message, written)
    changes += _length_changes(where, old.max_length, new.max_length, written)
    changes += _constraint_changes(where, old, new, written)
    changes += _count_changes(where, old, new, written)
    if old.initial != new.initial:
        # No client writes it, so nothing a client sends is refused; a reader
        # sees new records start elsewhere, which the report says.
        changes.append(Change(COMPATIBLE, where,
                              'has another initial value' if new.has_initial and old.has_initial
                              else 'has an initial value now' if new.has_initial
                              else 'no longer has an initial value'))
    return changes


def _message_changes(where: str, old: MessageSpec, new: MessageSpec,
                     written: bool) -> list[Change]:
    """A message's fields, compared as a resource's are, under ``where``.

    ``written``: whether a client sends this message, so that what tightens a
    write breaks it. A field added to it breaks a writer only if it is
    required; removing one breaks a reader, and has to be deprecated first.
    """
    changes: list[Change] = []
    if old.name != new.name:
        changes.append(Change(COMPATIBLE, where,
                              f'holds {new.name} instead of {old.name}, with the same rules '
                              f'for every field below'))
    return changes + _structure_changes(where, old.fields, new.fields, written)


def _structure_changes(where: str, old: Iterable[FieldSpec], new: Iterable[FieldSpec],
                       written: bool) -> list[Change]:
    """The fields of a message, or the values of an error, one by one."""
    changes: list[Change] = []
    old_fields = {f.name: f for f in old}
    new_fields = {f.name: f for f in new}
    for name, before in old_fields.items():
        after = new_fields.get(name)
        inner = f'{where}.{name}'
        if after is None:
            changes.append(Change(
                BREAKING, inner,
                'was removed: a client that reads it finds it missing'
                + ('' if before.deprecated else
                   '. It was never deprecated: deprecate it first, in a version '
                   'its clients run, and remove it in a later one'),
                unannounced=before.deprecated is None))
            continue
        changes += _field_changes(inner, before, after, written)
        changes += _write_changes(inner, before, after, written, creates=written)
    for name, added in new_fields.items():
        if name not in old_fields:
            changes.append(
                Change(BREAKING, f'{where}.{name}',
                       'was added as required: a client that does not send it is refused')
                if written and added.required else
                Change(COMPATIBLE, f'{where}.{name}', 'was added'))
    return changes


def _constraint_changes(where: str, old: FieldSpec, new: FieldSpec,
                        writable: bool) -> list[Change]:
    """Bounds, a minimum length and a pattern: tightened on a write, a break.

    As with ``max_length``, only the writing side is protected: a reader
    that counted on a bound the service loosened is not.
    """
    changes: list[Change] = []
    for side in ('lower', 'upper'):
        before, after = _bound(old, side), _bound(new, side)
        if before == after:
            continue
        word = 'minimum' if side == 'lower' else 'maximum'
        # When `after` is open, `before` is not: equal sides were skipped above.
        said = (f'no longer has a {word} (was {_said(cast("_Bounded", before), side)})'
                if after is None
                else f'must be {_said(after, side)} now (was '
                     f'{_said(before, side) if before else f"no {word}"})')
        if writable and _tighter(before, after, side):
            changes.append(Change(BREAKING, where,
                                  f'{said}: a value that was valid is refused'))
        else:
            changes.append(Change(COMPATIBLE, where, said))
    if old.min_length != new.min_length:
        said = (f'accepts at least {new.min_length or 1} characters instead of '
                f'{old.min_length or 1}')
        if writable and (new.min_length or 0) > (old.min_length or 0):
            changes.append(Change(BREAKING, where, f'{said}: a shorter value that was '
                                                   f'valid is refused'))
        else:
            changes.append(Change(COMPATIBLE, where, said))
    if old.pattern != new.pattern:
        if new.pattern is None:
            changes.append(Change(COMPATIBLE, where, 'no longer has a pattern'))
        else:
            # Whether one regular expression accepts less than another is not
            # something to decide here: any new or changed one may refuse
            # what used to be valid.
            changes.append(Change(
                BREAKING if writable else COMPATIBLE, where,
                f'has the pattern {new.pattern} now'
                + ('' if old.pattern is None else f' instead of {old.pattern}')
                + (': a value that was valid may be refused' if writable else '')))
    return changes


def _bound(field: FieldSpec, side: str) -> _Side:
    """``(value, exclusive)`` of one side, or ``None`` when it is open."""
    inclusive, exclusive = ('ge', 'gt') if side == 'lower' else ('le', 'lt')
    if getattr(field, exclusive) is not None:
        value = getattr(field, exclusive)
        if field.type is int:
            # gt=0 and ge=1 admit the same integers: not a change to report.
            return (value + 1 if side == 'lower' else value - 1), False
        return value, True
    if getattr(field, inclusive) is not None:
        return getattr(field, inclusive), False
    return None


def _tighter(before: _Side, after: _Side, side: str) -> bool:
    if after is None:
        return False
    if before is None:
        return True
    (old, old_open), (new, new_open) = before, after
    if old == new:
        return new_open and not old_open
    return new > old if side == 'lower' else new < old


def _said(bound: _Bounded, side: str) -> str:
    value, exclusive = bound
    if side == 'lower':
        return f'more than {value}' if exclusive else f'at least {value}'
    return f'less than {value}' if exclusive else f'at most {value}'


def _caller_changes(where: str, before: frozenset[str] | None,
                    after: frozenset[str] | None) -> list[Change]:
    """Who may call it: narrowing refuses a caller that worked; widening is not."""
    if before == after:
        return []
    if after is None:
        return [Change(COMPATIBLE, where, 'is open to any caller the door admits now')]
    if before is None:
        return [Change(BREAKING, where,
                       f"is only for {', '.join(sorted(after))} now: any other caller "
                       f"that called it is refused")]
    removed, added = sorted(before - after), sorted(after - before)
    changes: list[Change] = []
    if removed:
        changes.append(Change(BREAKING, where,
                              f"no longer allows {', '.join(removed)}: "
                              f"{'that caller is' if len(removed) == 1 else 'they are'} "
                              f"refused"))
    if added:
        changes.append(Change(COMPATIBLE, where, f"now allows {', '.join(added)}"))
    return changes


def _error_changes(where: str, before: Iterable[ErrorSpec],
                   after: Iterable[ErrorSpec]) -> list[Change]:
    """The business errors it may answer with, told apart by code as a client does."""
    old_errors = {error.code: error for error in before}
    new_errors = {error.code: error for error in after}
    changes = [Change(COMPATIBLE, where, f'can answer {code} now ({error.status})')
               for code, error in new_errors.items() if code not in old_errors]
    for code, old in old_errors.items():
        new = new_errors.get(code)
        if new is None:
            changes.append(Change(COMPATIBLE, where, f'no longer answers {code}'))
            continue
        if old.status != new.status:
            changes.append(Change(BREAKING, where,
                                  f'answers {code} with {new.status} instead of {old.status}: '
                                  f'a client that acts on the status takes it for something '
                                  f'else'))
        changes += _structure_changes(f'{where} {code}', old.fields, new.fields, False)
    return changes


def _action_changes(name: str, old: ResourceSpec, new: ResourceSpec) -> list[Change]:
    old_actions = {a.name: a for a in old.actions}
    new_actions = {a.name: a for a in new.actions}
    changes = [Change(BREAKING, f'{name}.{n}()',
                      'was removed: a client that calls it is refused')
               for n in old_actions if n not in new_actions]
    changes += [Change(COMPATIBLE, f'{name}.{n}()', 'was added')
                for n in new_actions if n not in old_actions]
    for action_name, before in old_actions.items():
        after = new_actions.get(action_name)
        if after is None:
            continue
        where = f'{name}.{action_name}()'
        if before.on != after.on:
            # Another path, and a key in it or none: every client calls the
            # old one.
            changes.append(Change(BREAKING, where,
                                  f'runs on the {after.on} now, not on the {before.on}: '
                                  f'a client still calls it where it was'))
            continue
        if before.message is not None and after.message is not None:
            # Read, never written: only removing or changing a field breaks.
            changes += _message_changes(f'{where} answer', before.message, after.message,
                                        written=False)
        elif before.returns != after.returns:
            said = (after.message.name if after.message is not None
                    else 'the record' if after.returns == 'record' else 'nothing')
            changes.append(Change(BREAKING, where,
                                  f'returns {said} now: a client still reads what it '
                                  f'returned before'))
        changes += _caller_changes(where, old.callers_for(before), new.callers_for(after))
        changes += _error_changes(where, before.errors, after.errors)
        if before.idempotent and not after.idempotent:
            changes.append(Change(BREAKING, where,
                                  'is no longer idempotent: a client retries it after a '
                                  'network failure, and may now act twice'))
        elif after.idempotent and not before.idempotent:
            changes.append(Change(COMPATIBLE, where, 'is idempotent now'))
        changes += _batch_changes(where, before, after)
        old_params = {p.name: p for p in before.params}
        new_params = {p.name: p for p in after.params}
        for param_name, param in old_params.items():
            if param_name not in new_params:
                changes.append(Change(BREAKING, f'{where} {param_name}',
                                      'was removed: what a client sends in it is ignored'))
            elif not _same_type(param, new_params[param_name]) or \
                    new_params[param_name].many != param.many:
                changes.append(Change(BREAKING, f'{where} {param_name}',
                                      'changed type: a client still sends the old one'))
            elif param.message is not None:
                changes += _field_changes(f'{where} {param_name}', param,
                                          new_params[param_name], True)
                if new_params[param_name].required and not param.required:
                    changes.append(Change(BREAKING, f'{where} {param_name}',
                                          'is required now: a client that omits it is '
                                          'refused'))
            else:
                if new_params[param_name].required and not param.required:
                    changes.append(Change(BREAKING, f'{where} {param_name}',
                                          'is required now: a client that omits it is '
                                          'refused'))
                # A parameter is always written.
                changes += _length_changes(f'{where} {param_name}', param.max_length,
                                           new_params[param_name].max_length, True)
                changes += _constraint_changes(f'{where} {param_name}', param,
                                               new_params[param_name], True)
        for param_name, param in new_params.items():
            if param_name in old_params:
                continue
            changes.append(
                Change(BREAKING, f'{where} {param_name}',
                       'was added as required: a client that does not send it is refused')
                if param.required else
                Change(COMPATIBLE, f'{where} {param_name}', 'was added'))
    return changes


def _choice_changes(where: str, old: FieldSpec, new: FieldSpec) -> list[Change]:
    """An enumeration that loses a value breaks; one that gains a value does not.

    Losing one refuses a client that writes it or filters by it. Gaining one
    means a reader may meet a value it does not know: compatible here, because
    the generated client returns enumerations as their plain values and never
    fails on an unknown one -- a client generated from the document into a
    strict enum type in another language should be told to tolerate them.
    """
    if old.choices == new.choices:
        return []
    if not new.choices:
        return [Change(COMPATIBLE, where, 'is no longer limited to a list of values')]
    if not old.choices:
        return [Change(BREAKING, where,
                       f"takes only {', '.join(map(str, new.choices))} now: any "
                       f"other value a client writes or filters by is refused")]
    removed = [value for value in old.choices if value not in new.choices]
    added = [value for value in new.choices if value not in old.choices]
    changes = [Change(BREAKING, where,
                      f'can no longer be {value!r}: a client that writes it or '
                      f'filters by it is refused')
               for value in removed]
    changes += [Change(COMPATIBLE, where, f'can also be {value!r} now')
                for value in added]
    return changes


def _batch_changes(name: str, old: ResourceSpec | ActionSpec,
                   new: ResourceSpec | ActionSpec) -> list[Change]:
    if old.batch == new.batch:
        return []
    if new.batch is None:
        return [Change(BREAKING, name, 'takes no batch now: a client that sends its records '
                                       'together gets a 405')]
    if old.batch is None:
        return [Change(COMPATIBLE, name, f'takes up to {new.batch} records in one write now')]
    if new.batch < old.batch:
        return [Change(BREAKING, name,
                       f'takes at most {new.batch} records in one write instead of '
                       f'{old.batch}: a client that sends more is refused')]
    return [Change(COMPATIBLE, name, f'takes up to {new.batch} records in one write now')]


def _page_changes(name: str, old: ResourceSpec, new: ResourceSpec) -> list[Change]:
    """A lower ceiling breaks; the default page size is the server's to move.

    The binding tells every client to follow ``next``, so a smaller default
    page is not a smaller answer. A lower ``max_page_size`` is different: it is
    a documented promise ("up to 1000 in one call"), and a client that relied
    on it -- one written against the document, not this library -- gets a
    truncated answer if it does not page.
    """
    if 'list' not in new.operations or 'list' not in old.operations:
        return []
    changes: list[Change] = []
    if new.max_page_size < old.max_page_size:
        changes.append(Change(
            BREAKING, name,
            f'pages hold at most {new.max_page_size} records instead of '
            f'{old.max_page_size}: a client that asks for more in one call and '
            f'does not follow next gets fewer'))
    elif new.max_page_size > old.max_page_size:
        changes.append(Change(
            COMPATIBLE, name,
            f'pages hold up to {new.max_page_size} records now'))
    if new.page_size != old.page_size:
        changes.append(Change(
            COMPATIBLE, name,
            f'a page holds {new.page_size} records by default instead of '
            f'{old.page_size}'))
    return changes


def _write_changes(where: str, old: FieldSpec, new: FieldSpec, writable: bool,
                   creates: bool) -> list[Change]:
    """What a write means for one field: required, read-only, default."""
    if not writable:
        return []
    changes: list[Change] = []
    if creates and new.required and not old.required:
        changes.append(Change(
            BREAKING, where,
            'is required on create now: a client that does not send it is '
            'refused'))
    elif creates and old.required and not new.required:
        changes.append(Change(COMPATIBLE, where, 'is no longer required on create'))

    if new.read_only and not old.read_only:
        changes.append(Change(
            BREAKING, where,
            'is read-only now: a value a client writes to it is ignored'))
    elif old.read_only and not new.read_only:
        changes.append(Change(COMPATIBLE, where, 'can be written now'))

    if old.has_default and not new.has_default and not new.read_only:
        changes.append(Change(
            BREAKING, where,
            f'has no default now: a create that omits it used to store '
            f'{old.default!r}'))
    elif old.has_default and new.has_default and old.default != new.default:
        changes.append(Change(
            BREAKING, where,
            f'defaults to {new.default!r} instead of {old.default!r}: a create '
            f'that omits it stores another value'))
    elif new.has_default and not old.has_default:
        changes.append(Change(COMPATIBLE, where, f'defaults to {new.default!r} now'))
    return changes


def _count_changes(where: str, old: FieldSpec, new: FieldSpec,
                   written: bool) -> list[Change]:
    """How many items a list holds: fewer allowed on a write, a break.

    A higher ``min_items`` or a lower ``max_items`` refuses a list that was
    valid. A reader is not protected, as with lengths: an answer that now
    holds more items than it used to is the service's to send.
    """
    changes: list[Change] = []
    for option, tightens in (
            ('min_items', lambda b, a: (a or 0) > (b or 0)),
            ('max_items', lambda b, a: a is not None and (b is None or a < b))):
        before, after = getattr(old, option), getattr(new, option)
        if before == after:
            continue
        said = (f'no longer has a {option} (was {before})' if after is None
                else f'has a {option} of {after} now (was '
                     + (f'{before})' if before is not None else 'none)'))
        if written and tightens(before, after):
            changes.append(Change(BREAKING, where,
                                  f'{said}: a list that was valid is refused'))
        else:
            changes.append(Change(COMPATIBLE, where, said))
    return changes


def _length_changes(where: str, old: int | None, new: int | None,
                    writable: bool) -> list[Change]:
    if old == new:
        return []
    limit: dict[int | None, str] = {None: 'any length'}
    before = limit.get(old, f'at most {old} characters')
    after = limit.get(new, f'at most {new} characters')
    tighter = new is not None and (old is None or new < old)
    if tighter and writable:
        return [Change(BREAKING, where,
                       f'accepts {after} instead of {before}: a longer value '
                       f'that was valid is refused')]
    return [Change(COMPATIBLE, where, f'accepts {after} instead of {before}')]
