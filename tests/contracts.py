"""Contracts drawn at random, for properties that must hold for all of them.

A property checked on three contracts somebody wrote down holds for those
three. These cover every type, nullability, lookup, capability and subset of
operations the contract admits, in combinations nobody would think to write,
which is where the export once lost the primary key of a resource with no
item path.

Always seeded: a failure names a seed that replays it.
"""

import dataclasses
import datetime
import decimal
import uuid

from remote_framework.contract import (
    LOOKUPS_BY_TYPE,
    MAX_BATCH,
    MAX_CACHE,
    OPERATIONS,
    PK_TYPES,
    SCALAR_TYPES,
    ActionSpec,
    FieldSpec,
    MessageSpec,
    ResourceSpec,
    ServiceSpec,
)

#: One default of each type, for fields that draw one.
DEFAULTS = {
    bool: True, int: 7, float: 2.5, decimal.Decimal: decimal.Decimal('19.99'),
    str: 'x', datetime.date: datetime.date(2024, 2, 29),
    datetime.datetime: datetime.datetime(2024, 1, 1, 9, 30,
                                         tzinfo=datetime.timezone.utc),
    uuid.UUID: uuid.UUID(int=42),
}


#: Choices for the enumerations drawn, by type.
CHOICES = {str: ('abierto', 'cerrado', 'anulado'), int: (1, 2, 3, 5)}


def draw_constraints(rng, field_type, choices):
    """Bounds, a minimum length or a pattern that the field's
    default and every one of its choices satisfy, as the contract requires."""
    values = choices or (DEFAULTS[field_type],)
    constraints = {}
    if field_type in (int, float, decimal.Decimal):
        exact = decimal.Decimal if field_type is decimal.Decimal else int
        if rng.random() < 0.7:
            option = rng.choice(['ge', 'gt'])
            constraints[option] = exact(int(min(values)) - rng.randint(option == 'gt', 5))
        if rng.random() < 0.7:
            option = rng.choice(['le', 'lt'])
            constraints[option] = exact(int(max(values)) + 1 + rng.randint(0, 5))
    elif field_type is str:
        if rng.random() < 0.5:
            constraints['min_length'] = 1
        if rng.random() < 0.5:
            constraints['pattern'] = rng.choice(['.', '^[a-z]+$'])
    return constraints


def draw_field(rng, name, field_type, listable, pk=False, writable=True):
    nullable = not pk and rng.random() < 0.3
    # Enumerations and lists, now and then.
    choices = (CHOICES[field_type][:rng.randint(1, len(CHOICES[field_type]))]
               if not pk and field_type in CHOICES and rng.random() < 0.3 else ())
    many = not pk and rng.random() < 0.15
    allowed = ((('exact', 'in') if choices else LOOKUPS_BY_TYPE[field_type])
               + (('isnull',) if nullable else ()))
    if many:
        listable = False     # a list is neither filtered, searched nor ordered
    # Write semantics: a client-assigned key now and then, read-only
    # fields, and defaults -- None among them for a nullable field.
    # The key is the server's to assign in most contracts, and the client's
    # in some; other fields are writable in most.
    read_only = rng.random() < 0.7 if pk else rng.random() < 0.2
    extra = {}
    if writable and not read_only and not pk and rng.random() < 0.3:
        value = choices[0] if choices else DEFAULTS[field_type]
        extra['default'] = (None if nullable and rng.random() < 0.3
                            else (value, value) if many else value)
    if not pk and rng.random() < 0.1:
        extra['deprecated'] = 'use otro campo'
    if not pk and rng.random() < 0.3:
        extra.update(draw_constraints(rng, field_type, choices))
    return FieldSpec(
        read_only=read_only, choices=choices, many=many, **extra,
        name=name, type=field_type, nullable=nullable, pk=pk,
        lookups=(rng.sample(allowed, rng.randint(0, len(allowed)))
                 if listable else ()),
        searchable=listable and field_type is str and not choices and rng.random() < 0.4,
        orderable=listable and rng.random() < 0.4,
        # Never shorter than the longest choice, which the contract refuses.
        max_length=(rng.randint(10 if choices else 1, 500)
                    if field_type is str and rng.random() < 0.5 else None))


def draw_message(rng, name, depth=0):
    """A Message: fields of any type, now and then another message
    inside, never anything a message refuses (a key, read-only, a filter)."""
    fields = [dataclasses.replace(draw_field(rng, f'parte{n}', rng.choice(SCALAR_TYPES), False),
                                  read_only=False)
              for n in range(rng.randint(1, 4))]
    if depth < 1 and rng.random() < 0.4:
        fields.append(holding(rng, 'detalle', draw_message(rng, f'{name}Detalle', depth + 1)))
    return MessageSpec(name=name, fields=fields)


def holding(rng, name, message, writable=True):
    """A field holding ``message``: one, Optional, or a list, now and then
    with the one default a message field may have."""
    many = rng.random() < 0.4
    nullable = rng.random() < 0.3
    extra = {}
    if writable and rng.random() < 0.3 and (many or nullable):
        extra['default'] = () if many else None
    return FieldSpec(name=name, type=message, many=many, nullable=nullable, **extra)


#: The identities a drawn contract names in callers=: a key id, a SPIFFE ID.
IDENTITIES = ('tienda', 'backoffice', 'spiffe://acme.internal/ns/prod/sa/pedidos')


def random_service(rng):
    """A valid contract drawn at random: any type, nullability, lookup,
    capability and subset of operations the contract admits."""
    resources = []
    targets = {}
    for index in range(rng.randint(1, 3)):
        operations = rng.sample(OPERATIONS, rng.randint(1, len(OPERATIONS)))
        listable = 'list' in operations
        writable = 'create' in operations or 'update' in operations
        pk = draw_field(rng, rng.choice(['id', 'slug', 'codigo']),
                        rng.choice(PK_TYPES), listable, pk=True)
        fields = [draw_field(rng, f'campo{n}', rng.choice(SCALAR_TYPES),
                             listable, writable=writable)
                  for n in range(rng.randint(0, 6))]
        # References to resources drawn before, by a key of their type.
        fields = [dataclasses.replace(field, ref=rng.choice(targets[field.type]))
                  if field.type in targets and not field.choices
                  and rng.random() < 0.4 else field
                  for field in fields]
        fields.insert(rng.randint(0, len(fields)), pk)
        # Messages, held by a field now and then.
        messages = [draw_message(rng, f'Mensaje{index}{n}') for n in range(rng.choice([0, 1, 2]))]
        for n, message in enumerate(messages):
            if rng.random() < 0.6:
                field = holding(rng, f'estructura{n}', message, writable=writable)
                fields.append(dataclasses.replace(field, read_only=rng.random() < 0.2
                                                  and not field.has_default))
        pages = {}
        if listable and rng.random() < 0.5:
            pages['max_page_size'] = rng.randint(1, 5000)
            pages['page_size'] = rng.randint(1, pages['max_page_size'])
        if (writable or 'delete' in operations) and rng.random() < 0.3:
            pages['batch'] = rng.randint(2, MAX_BATCH)
        if listable and rng.random() < 0.3:
            pages['cache'] = rng.randint(1, MAX_CACHE)
        # Actions, now and then, with parameters of any type.
        actions = []
        for number in range(rng.choice([0, 0, 1, 2])):
            params = [dataclasses.replace(
                draw_field(rng, f'param{n}', rng.choice(SCALAR_TYPES), False),
                read_only=False) for n in range(rng.randint(0, 3))]
            if messages and rng.random() < 0.4:
                params.append(holding(rng, 'datos', rng.choice(messages)))
            returns = rng.choice(['record', 'nothing'] + messages[:1])
            callers = (rng.sample(IDENTITIES, rng.randint(1, len(IDENTITIES)))
                       if rng.random() < 0.3 else None)
            actions.append(ActionSpec(name=f'accion{number}', params=params,
                                      returns=returns, idempotent=rng.random() < 0.5,
                                      callers=callers))
        # Who may call each operation (callers=), now and then, any subset of them.
        callers = {op: rng.sample(IDENTITIES, rng.randint(1, len(IDENTITIES)))
                   for op in operations if rng.random() < 0.4} or None
        resources.append(ResourceSpec(name=f'Recurso{index}', fields=fields,
                                      operations=operations, actions=actions,
                                      callers=callers, **pages))
        targets.setdefault(pk.type, []).append(f'Recurso{index}')
    deprecation = ({'deprecated': 'use v99', 'sunset': '2030-01-31'}
                   if rng.random() < 0.2 else {})
    return ServiceSpec(name='servicio', version=f'v{rng.randint(0, 12)}',
                       resources=resources, **deprecation)
