"""Pydantic models generated from a contract: an output of it, as OpenAPI is.

::

    from remote_framework.pydantic import model_of

    ProductoOut = model_of(Catalogo.Producto)                     # a record, whole
    ProductoIn = model_of(Catalogo.Producto, purpose='create')    # what a create carries
    ProductoCambio = model_of(Catalogo.Producto, purpose='update')   # a PATCH

    @app.get('/escaparate/{pk}', response_model=ProductoOut)
    def escaparate(pk: int, catalogo=Depends(remote_client(Catalogo))):
        return catalogo.Producto.get(pk)          # a record validates as it is

The contract stays the source (ADR-004 §1): a model is generated from it and
never the other way round, so that a fake, a Django server and a FastAPI one
cannot disagree about what they accept. The models carry what the contract
says of each field -- its type, whether it may be null, its choices, bounds,
lengths and pattern, its default -- and nothing it does not.

``purpose`` picks which of a resource's three shapes:

- ``'read'``: every field, each one required, as every answer of the binding
  carries them all. ``from_attributes`` is on, so a record, a
  :class:`~remote_framework.remote_model.RemoteModel` or a message validates
  as it is.
- ``'create'``: the writable fields; those the contract requires are
  required, the rest take their default.
- ``'update'``: the writable fields, every one optional. Send
  ``model_dump(exclude_unset=True)``: what was not given is not sent.

A model whose input carries a field the contract does not know is refused, as
the client refuses it, rather than dropped without a word.
"""

from __future__ import annotations

import typing
from collections.abc import Sequence
from typing import Any

try:
    import pydantic
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.pydantic needs Pydantic 2, which is not installed. Install the "
        "pydantic extra: pip install 'remote-framework[pydantic]'") from error

from .contract import FieldSpec, MessageSpec, ResourceSpec, contract_of

PURPOSES = ('read', 'create', 'update')

_MODELS: dict[tuple[ResourceSpec | MessageSpec, str], type[pydantic.BaseModel]] = {}


def model_of(declaration: Any, purpose: str = 'read') -> type[pydantic.BaseModel]:
    """The Pydantic model of a resource or a message, for ``purpose``.

    ``declaration`` is a ``Resource`` or a ``Message`` of a contract, a
    :class:`~remote_framework.remote_model.RemoteModel`, or their spec. The
    same arguments answer the same class, so a FastAPI app that asks twice
    documents one schema, not two with the same name.
    """
    if purpose not in PURPOSES:
        raise ValueError(f"purpose {purpose!r}: it is one of {', '.join(PURPOSES)}")
    spec = _spec_of(declaration)
    if isinstance(spec, MessageSpec):
        # A message has no key and nothing read-only: one shape serves all.
        return _message_model(spec)
    key = (spec, purpose)
    if key not in _MODELS:
        # An answer has every field but a write-only one; a write, every
        # field but a read-only one (ADR-011, ADR-039).
        fields = [f for f in spec.fields
                  if not (f.write_only if purpose == 'read' else f.read_only)]
        name = spec.name if purpose == 'read' else f'{spec.name}{purpose.capitalize()}'
        _MODELS[key] = _build(name, fields, purpose)
    return _MODELS[key]


def _spec_of(declaration: Any) -> ResourceSpec | MessageSpec:
    if isinstance(declaration, (ResourceSpec, MessageSpec)):
        return declaration
    resource = getattr(declaration, 'resource', None)
    if isinstance(resource, ResourceSpec):
        return resource            # a RemoteModel, framework-free or Django
    try:
        return contract_of(declaration)
    except TypeError:
        spec = (declaration.__dict__.get('__remote_contract__')
                if isinstance(declaration, type) else None)
        if isinstance(spec, MessageSpec):
            return spec
        raise TypeError(f'{declaration!r} is not a Resource, a Message or a RemoteModel '
                        f'of a contract') from None


def _message_model(spec: MessageSpec) -> type[pydantic.BaseModel]:
    key = (spec, 'message')
    if key not in _MODELS:
        _MODELS[key] = _build(spec.name, spec.fields, 'create')
    return _MODELS[key]


def _build(name: str, fields: Sequence[FieldSpec], purpose: str) -> type[pydantic.BaseModel]:
    definitions: dict[str, Any] = {spec.name: _definition(spec, purpose) for spec in fields}
    config = pydantic.ConfigDict(
        from_attributes=True,
        # An answer is read, not judged: a field added by a newer service is
        # the contract diff's business. An input with an unknown name is a bug.
        extra='ignore' if purpose == 'read' else 'forbid')
    return pydantic.create_model(name, __config__=config, **definitions)


def _definition(spec: FieldSpec, purpose: str) -> tuple[Any, Any]:
    """``(annotation, FieldInfo)`` for one field of the contract."""
    annotation = _one(spec)
    if spec.many:
        annotation = list[annotation]  # type: ignore[valid-type]  # built for pydantic at runtime
    if spec.nullable:
        annotation = typing.Optional[annotation]
    options: dict[str, Any] = {}
    if spec.many:
        # On a list Pydantic's min_length/max_length count the items, which
        # is what min_items/max_items say (P-22).
        if spec.min_items is not None:
            options['min_length'] = spec.min_items
        if spec.max_items is not None:
            options['max_length'] = spec.max_items
    if spec.deprecated:
        options['deprecated'] = spec.deprecated
    if purpose == 'read':
        return annotation, pydantic.Field(**options)
    if purpose == 'update':
        # Not given is not sent; given as null is refused unless nullable,
        # which the annotation decides. A default is not validated.
        return annotation, pydantic.Field(default=None, **options)
    if spec.has_default:
        default = spec.default
        if spec.many and isinstance(default, tuple):
            return annotation, pydantic.Field(default_factory=lambda d=default: list(d),
                                              **options)
        return annotation, pydantic.Field(default=default, **options)
    if spec.nullable:
        return annotation, pydantic.Field(default=None, **options)
    return annotation, pydantic.Field(**options)


def _one(spec: FieldSpec) -> Any:
    """The annotation of one value of the field, constraints included."""
    if spec.message is not None:
        return _message_model(spec.message)
    if spec.choices:
        return typing.Literal[spec.choices]
    constraints: dict[str, Any] = {}
    for option in ('ge', 'gt', 'le', 'lt', 'min_length', 'max_length'):
        if getattr(spec, option) is not None:
            constraints[option] = getattr(spec, option)
    if spec.pattern is not None:
        # Searched, as the contract and JSON Schema read a pattern; so does
        # Pydantic's, which is why the contract's goes over unchanged.
        constraints['pattern'] = spec.pattern
    if not constraints:
        return spec.type
    return typing.Annotated[spec.type, pydantic.Field(**constraints)]


__all__ = ['PURPOSES', 'model_of']
