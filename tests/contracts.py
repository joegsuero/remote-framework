"""Contracts drawn at random, for properties that must hold for all of them.

A property checked on three contracts somebody wrote down holds for those
three. These cover every type, nullability, lookup, capability and subset of
operations the contract admits, in combinations nobody would think to write,
which is where the export once lost the primary key of a resource with no
item path.

Always seeded: a failure names a seed that replays it.
"""

from remote_framework.contract import (
    LOOKUPS_BY_TYPE,
    OPERATIONS,
    PK_TYPES,
    SCALAR_TYPES,
    FieldSpec,
    ResourceSpec,
    ServiceSpec,
)


def draw_field(rng, name, field_type, listable, pk=False):
    nullable = not pk and rng.random() < 0.3
    allowed = LOOKUPS_BY_TYPE[field_type] + (('isnull',) if nullable else ())
    return FieldSpec(
        name=name, type=field_type, nullable=nullable, pk=pk,
        lookups=(rng.sample(allowed, rng.randint(0, len(allowed)))
                 if listable else ()),
        searchable=listable and field_type is str and rng.random() < 0.4,
        orderable=listable and rng.random() < 0.4,
        max_length=(rng.randint(1, 500)
                    if field_type is str and rng.random() < 0.5 else None))


def random_service(rng):
    """A valid contract drawn at random: any type, nullability, lookup,
    capability and subset of operations the contract admits."""
    resources = []
    for index in range(rng.randint(1, 3)):
        operations = rng.sample(OPERATIONS, rng.randint(1, len(OPERATIONS)))
        listable = 'list' in operations
        pk = draw_field(rng, rng.choice(['id', 'slug', 'codigo']),
                        rng.choice(PK_TYPES), listable, pk=True)
        fields = [draw_field(rng, f'campo{n}', rng.choice(SCALAR_TYPES),
                             listable) for n in range(rng.randint(0, 6))]
        fields.insert(rng.randint(0, len(fields)), pk)
        resources.append(ResourceSpec(name=f'Recurso{index}', fields=fields,
                                      operations=operations))
    return ServiceSpec(name='servicio', version=f'v{rng.randint(0, 12)}',
                       resources=resources)
