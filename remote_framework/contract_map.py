"""A page with every service: what it offers and who may call it.

Each contract already says it for its own service. ``remote contract map`` puts
them together, which is what answers the questions no single one does: what
``orders`` may call, who is touched by a change in ``catalog``, where the
customer's email is, which events ``orders`` sends.

Markdown, with the diagram as Mermaid, because that is the page a repository
already shows: GitHub and GitLab draw it, its diff can be reviewed next to the
contract that changed it, and ``--check`` fails in CI when somebody forgot it. The
same contracts give the same text, byte for byte.

It says who **may** call, which is what a contract states. Who does call is in the
traces; who still calls something deprecated, in ``remote contract usage``; who reads an
event, in the queue.
"""

from __future__ import annotations

import importlib
import pkgutil
import re
from collections.abc import Iterable, Iterator
from types import ModuleType
from typing import TYPE_CHECKING

from .contract import ServiceSpec

if TYPE_CHECKING:
    from .contract import FieldSpec, MessageSpec, ResourceSpec

ANYONE = 'any caller the service admits'


def contracts_in(module: ModuleType) -> list[ServiceSpec]:
    """The services declared in ``module`` or imported there; for a package, those
    of all its modules, which are imported to find out."""
    modules = [module]
    if hasattr(module, '__path__'):
        modules += [importlib.import_module(found.name) for found
                    in pkgutil.walk_packages(module.__path__, f'{module.__name__}.')]
    found = []
    for each in modules:
        for value in vars(each).values():
            spec = vars(value).get('__remote_contract__') if isinstance(value, type) else None
            if isinstance(spec, ServiceSpec):
                found.append(spec)
    return found


def service_map(services: Iterable[ServiceSpec], command: str = 'remote contract map') -> str:
    """The page, as Markdown. ``LookupError`` when two different contracts are the
    same version of the same service: a map with both would be of no system."""
    known: dict[tuple[str, str], ServiceSpec] = {}
    for spec in services:
        if known.setdefault((spec.name, spec.version), spec) != spec:
            raise LookupError(f'{spec.name} {spec.version} is declared twice, and not alike. '
                              f'Name the targets of one system')
    found = [known[key] for key in sorted(known, key=lambda key: (key[0], _version(key[1])))]
    return '\n'.join([
        '# Services', '',
        f'<!-- Written by `{command}`. Change the contracts, not this page. -->', '',
        *_diagram(found), '',
        '## Who may call whom', '',
        *_callers(found), '',
        *(line for spec in found for line in _service(spec))]).rstrip('\n') + '\n'


def _version(version: str) -> tuple[tuple[int, str], ...]:
    # v10 after v9.
    return tuple((int(digits or 0), text) for text, digits in
                 re.findall(r'(\D*)(\d*)', version) if text or digits)


def _operations(resource: ResourceSpec) -> Iterator[tuple[str, frozenset[str] | None]]:
    for operation in resource.operations:
        yield operation, resource.callers_for(operation)
    for action in resource.actions:
        yield f'{action.name}()', resource.callers_for(action)


def _may_call(spec: ServiceSpec) -> dict[str | None, dict[str, list[str]]]:
    """Caller, or ``None`` for anyone -> resource -> its operations."""
    found: dict[str | None, dict[str, list[str]]] = {}
    for resource in spec.resources:
        for operation, callers in _operations(resource):
            for caller in [None] if callers is None else sorted(callers):
                found.setdefault(caller, {}).setdefault(resource.name, []).append(operation)
    return found


# --- what is drawn ---


def _diagram(services: list[ServiceSpec]) -> list[str]:
    """One box for each service, whatever its versions, and one arrow from each
    caller. A caller called like one of the services is that service."""
    versions: dict[str, list[str]] = {}
    calls: set[tuple[str | None, str]] = set()
    for spec in services:
        versions.setdefault(spec.name, []).append(spec.version)
        calls |= {(caller, spec.name) for caller in _may_call(spec)}
    others = sorted({caller for caller, _ in calls if caller is not None} - versions.keys())
    ids = {name: f'n{number}' for number, name in enumerate([*versions, *others])}
    lines = ['```mermaid', 'flowchart LR']
    lines += [f'    {ids[name]}["{_label(name)} {", ".join(versions[name])}"]'
              for name in versions]
    lines += [f'    {ids[name]}(["{_label(name)}"])' for name in others]
    if any(caller is None for caller, _ in calls):
        lines.append(f'    anyone(["{ANYONE}"])')
    lines += [f'    {ids[caller]} --> {ids[name]}' if caller is not None
              else f'    anyone -.-> {ids[name]}'
              for caller, name in sorted(calls, key=lambda call: (call[0] is None, call[0] or '',
                                                                  call[1]))]
    return [*lines, '```']


def _label(text: str) -> str:
    return text.replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')


# --- what is read ---


def _callers(services: list[ServiceSpec]) -> list[str]:
    rows = sorted(((caller, spec, resources) for spec in services
                   for caller, resources in _may_call(spec).items()),
                  key=lambda row: (row[0] is None, row[0] or ''))
    return ['| Caller | Service | May call |', '|:--|:--|:--|',
            *(f'| {_who(caller)} | {_link(spec)} | {_offered(resources)} |'
              for caller, spec, resources in rows)]


def _service(spec: ServiceSpec) -> list[str]:
    lines = [f'## {spec.name} {spec.version}', '']
    if spec.deprecated is not None:
        until = f', until {spec.sunset}' if spec.sunset else ''
        lines += [f'**Deprecated**{until}: {_text(spec.deprecated)}', '']
    lines += ['| Resource | Operations | Who may call them |', '|:--|:--|:--|']
    for resource in spec.resources:
        together: dict[frozenset[str] | None, list[str]] = {}
        for operation, callers in _operations(resource):
            together.setdefault(callers, []).append(operation)
        lines += [f'| {_code(resource.name)} | {", ".join(map(_code, operations))} | '
                  + (ANYONE if callers is None else
                     ", ".join(map(_who, sorted(callers))) or 'nobody') + ' |'
                  for callers, operations in together.items()]
    lines.append('')
    lines += [f'- {_code(resource.name)}: {", ".join(map(_field, resource.fields))}'
              for resource in spec.resources]
    if spec.events:
        lines += ['', '| Event | Type | What it says |', '|:--|:--|:--|']
        lines += [f'| {_code(event.name)}'
                  + (f' (deprecated: {_text(event.deprecated)})' if event.deprecated else '')
                  + f' | {_code(event.type)} | {", ".join(map(_field, event.fields))} |'
                  for event in spec.events]
    return [*lines, '']


def _field(spec: FieldSpec) -> str:
    said = [f'refers to {_code(spec.ref)}'] if spec.ref else []
    if spec.message is not None:
        said += [f'{_code(name)} refers to {_code(ref)}' for name, ref in _inside(spec.message)]
    if spec.deprecated is not None:
        said.append(f'deprecated: {_text(spec.deprecated)}')
    return _code(spec.name) + (f' ({"; ".join(said)})' if said else '')


def _inside(message: MessageSpec) -> Iterator[tuple[str, str]]:
    for field in message.fields:
        if field.ref is not None:
            yield field.name, field.ref
        if field.message is not None:
            yield from _inside(field.message)


def _offered(resources: dict[str, list[str]]) -> str:
    return '<br>'.join(f'{_code(name)}: {", ".join(map(_code, operations))}'
                       for name, operations in resources.items())


def _who(caller: str | None) -> str:
    return ANYONE if caller is None else _code(caller)


def _link(spec: ServiceSpec) -> str:
    title = f'{spec.name} {spec.version}'
    # As GitHub and GitLab name a heading.
    anchor = re.sub(r'[^\w\- ]', '', title.lower()).replace(' ', '-')
    return f'[{title}](#{anchor})'


def _code(text: str) -> str:
    # A caller is whatever the key it signs with is called.
    return '`' + text.replace('`', "'").replace('|', r'\|') + '`'


def _text(text: str) -> str:
    return re.sub(r'([\\`*_\[\]|])', r'\\\1', ' '.join(text.split())).replace('<', '&lt;')


__all__ = ['contracts_in', 'service_map']
