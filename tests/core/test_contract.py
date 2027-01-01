"""The contract in memory: what a declaration produces, and what it refuses.

What is derived from a contract is tested beside each derivation. This file
is about the two things this layer owns: that a declaration reads back exactly
as written, and that one which could not be served, faked or exported fails
where it is written, saying why and how to fix it. The refusals are most of the file,
because a contract that accepts something it cannot honour is a promise the
rest of the framework would have to break.
"""
import dataclasses
import datetime
import enum
import itertools
import subprocess
import sys
import textwrap
import types
import typing
import uuid
from decimal import Decimal
from typing import Optional

import pytest

from remote_framework.contract import (
    LOOKUPS,
    OPERATIONS,
    RESERVED_FIELD_NAMES,
    SCALAR_TYPES,
    Field,
    FieldSpec,
    Message,
    MessageSpec,
    Resource,
    ResourceSpec,
    ServiceSpec,
    action,
    contract_of,
    service,
)
from remote_framework.exceptions import ContractError, RemoteModelException


@pytest.fixture
def declare(monkeypatch):
    """Run source as a module of its own, the way a contracts.py is imported.

    Needed wherever annotations are strings: they are evaluated against the
    module the class was written in, so that module has to exist by name.
    """
    names = (f'contract_fixture_{n}' for n in itertools.count())

    def run(source):
        name = next(names)
        module = types.ModuleType(name)
        monkeypatch.setitem(sys.modules, name, module)
        exec(compile(textwrap.dedent(source), name, 'exec'), module.__dict__)
        return module

    return run


def only_problem(caught):
    """The single problem reported. More than one means a cascade."""
    problems = caught.value.problems
    assert len(problems) == 1, problems
    return problems[0]


def field_problems(**options):
    """Problems of a FieldSpec built from ``options`` on top of a valid one."""
    spec = {'name': 'precio', 'type': int, **options}
    with pytest.raises(ContractError) as caught:
        FieldSpec(**spec)
    return caught.value.problems


class TestADeclarationReadsBackAsWritten:
    def test_a_service_keeps_its_name_version_and_resources_in_order(self):
        @service(name='catalogo', version='v1')
        class Catalogo:
            class Producto(Resource):
                id: int = Field(pk=True)

            class Categoria(Resource):
                slug: str = Field(pk=True)

        spec = contract_of(Catalogo)

        assert (spec.name, spec.version) == ('catalogo', 'v1')
        assert [r.name for r in spec.resources] == ['Producto', 'Categoria']

    def test_the_class_is_returned_so_its_resources_stay_reachable(self):
        @service(name='catalogo', version='v1')
        class Catalogo:
            class Producto(Resource):
                id: int = Field(pk=True)

        assert isinstance(Catalogo, type)
        assert contract_of(Catalogo.Producto) is (
            contract_of(Catalogo).resource('Producto'))

    def test_a_field_carries_its_type_and_its_options(self):
        class Producto(Resource):
            id: int = Field(pk=True)
            nombre: str = Field(max_length=100, filterable=['icontains'],
                                searchable=True, orderable=True)

        nombre = contract_of(Producto).field('nombre')

        assert nombre == FieldSpec(
            name='nombre', type=str, lookups=('icontains',), searchable=True,
            orderable=True, max_length=100)

    def test_fields_keep_their_declaration_order(self):
        class Producto(Resource):
            stock: int
            id: int = Field(pk=True)
            nombre: str

        assert ([f.name for f in contract_of(Producto).fields]
                == ['stock', 'id', 'nombre'])

    def test_an_annotation_alone_is_a_field_with_no_capabilities(self):
        class Producto(Resource):
            id: int = Field(pk=True)
            stock: int

        assert contract_of(Producto).field('stock') == FieldSpec(
            name='stock', type=int)

    def test_optional_makes_a_field_nullable(self):
        class Producto(Resource):
            id: int = Field(pk=True)
            stock: int | None

        stock = contract_of(Producto).field('stock')

        assert (stock.type, stock.nullable) == (int, True)

    def test_the_pipe_form_of_optional_is_the_same_field(self, declare):
        module = declare("""
            from remote_framework.contract import Field, Resource

            class Producto(Resource):
                id: int = Field(pk=True)
                stock: int | None
        """)

        stock = contract_of(module.Producto).field('stock')

        assert (stock.type, stock.nullable) == (int, True)

    def test_string_annotations_resolve_in_the_declaring_module(self, declare):
        # `from __future__ import annotations` turns every annotation into a
        # string. `Decimal` exists only in the declaring module's namespace,
        # which is the one place it can be looked up.
        module = declare("""
            from __future__ import annotations

            from decimal import Decimal
            from typing import Optional

            from remote_framework.contract import Field, Resource

            class Producto(Resource):
                id: int = Field(pk=True)
                precio: Optional[Decimal] = Field(filterable=['lt'])
        """)

        precio = contract_of(module.Producto).field('precio')

        assert (precio.type, precio.nullable) == (Decimal, True)

    def test_methods_and_private_attributes_are_not_fields(self):
        class Producto(Resource):
            id: int = Field(pk=True)
            _cache = {}

            def etiqueta(self):
                return 'x'

            @property
            def visible(self):
                return True

        assert [f.name for f in contract_of(Producto).fields] == ['id']

    def test_the_primary_key_is_one_property_away(self):
        class Producto(Resource):
            nombre: str
            sku: str = Field(pk=True)

        assert contract_of(Producto).pk.name == 'sku'

    def test_a_missing_field_names_the_ones_that_exist(self):
        class Producto(Resource):
            id: int = Field(pk=True)
            nombre: str

        with pytest.raises(KeyError, match='id, nombre'):
            contract_of(Producto).field('coste')


class TestFilterable:
    def test_true_allows_equality_and_nothing_else(self):
        # The whitelist would be pointless if True opened every lookup: on
        # text that includes startswith, which is an oracle for the value.
        class Producto(Resource):
            id: int = Field(pk=True)
            nombre: str = Field(filterable=True)

        assert contract_of(Producto).field('nombre').lookups == ('exact', 'in')

    def test_any_other_lookup_has_to_be_named(self):
        class Producto(Resource):
            id: int = Field(pk=True)
            precio: Decimal = Field(filterable=['lt', 'gte'])

        assert contract_of(Producto).field('precio').lookups == ('gte', 'lt')

    def test_lookups_are_kept_in_canonical_order_whatever_the_order_written(self):
        # A set would print in hash order, which changes between runs; two
        # equal contracts have to print, and compare, the same.
        spec = FieldSpec(name='precio', type=int,
                         lookups=['lte', 'exact', 'gt', 'in'])

        assert spec.lookups == ('exact', 'in', 'gt', 'lte')

    def test_an_empty_list_means_not_filterable(self):
        class Producto(Resource):
            id: int = Field(pk=True)
            stock: int = Field(filterable=[])

        assert contract_of(Producto).field('stock').lookups == ()

    def test_a_string_is_refused_with_the_list_it_probably_meant(self):
        # A string is iterable: taken as a list it would be the lookups
        # 'g' and 't'.
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)
                precio: int = Field(filterable='gt')

        assert "Did you mean ['gt']?" in only_problem(caught)

    def test_an_unknown_lookup_is_refused_naming_the_ones_that_exist(self):
        problems = field_problems(lookups=['like'])

        assert len(problems) == 1
        assert "'like' is not a lookup" in problems[0]
        assert ', '.join(LOOKUPS) in problems[0]

    @pytest.mark.parametrize('field_type, lookup', [
        (str, 'gt'),              # collation: the database decides
        (bool, 'gt'),             # bool subclasses int, and must not pass as one
        (int, 'icontains'),
        (uuid.UUID, 'startswith'),
        (datetime.date, 'contains'),
    ])
    def test_a_lookup_that_does_not_fit_the_type_is_refused(self, field_type,
                                                           lookup):
        problems = field_problems(type=field_type, lookups=[lookup])

        assert len(problems) == 1
        assert f"{lookup!r} does not apply to" in problems[0]

    def test_isnull_on_a_field_that_is_never_null_is_refused(self):
        problems = field_problems(lookups=['isnull'])

        assert len(problems) == 1
        assert 'Optional[int]' in problems[0]

    def test_isnull_on_a_nullable_field_is_allowed(self):
        spec = FieldSpec(name='stock', type=int, nullable=True,
                         lookups=['isnull'])

        assert spec.lookups == ('isnull',)


class TestTypes:
    @pytest.mark.parametrize('field_type', SCALAR_TYPES)
    def test_every_scalar_type_is_accepted(self, field_type):
        spec = FieldSpec(name='valor', type=field_type)

        assert spec.type is field_type

    class Mixed(enum.Enum):
        RED = 1
        BLUE = 'blue'

    class Slug(str):
        pass

    @pytest.mark.parametrize('annotation', [
        list[int | None],      # a list holds values, never nulls
        list[dict[str, int]],
        dict[str, int],
        typing.Any,
        Slug,                            # a subclass is not the type
        bytes,
        typing.Union[int, str],
        typing.ClassVar[int],
        type(None),
    ])
    def test_a_type_outside_the_vocabulary_is_refused(self, annotation):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)
                valor: annotation

        problem = only_problem(caught)
        assert problem.startswith('valor: ')
        assert ('is not a type a contract can carry' in problem
                or 'Optional[X]' in problem)

    def test_an_enumeration_of_mixed_types_is_refused(self):
        with pytest.raises(ContractError, match='only text or only integers'):
            class Producto(Resource):
                id: int = Field(pk=True)
                valor: self.Mixed


class TestEnumerationsAndLists:
    """Literal[...], Enum and list[scalar]."""

    class Color(enum.Enum):
        RED = 'red'
        BLUE = 'blue'

    def resource(self, **fields):
        annotations = {'id': int, **{n: k for n, (k, _) in fields.items()}}
        body = {'__annotations__': annotations, 'id': Field(pk=True),
                **{n: f for n, (_, f) in fields.items() if f is not None}}
        return contract_of(type('Producto', (Resource,), body,
                                operations=['list', 'get', 'create']))

    def test_a_literal_is_an_enumeration_of_its_values(self):
        field = self.resource(estado=(typing.Literal['a', 'b'], None)).field('estado')

        assert (field.type, field.choices) == (str, ('a', 'b'))

    def test_an_enum_is_reduced_to_its_values(self):
        # The contract carries what travels; a document read back has no
        # class to rebuild.
        field = self.resource(color=(self.Color, None)).field('color')

        assert (field.type, field.choices) == (str, ('red', 'blue'))

    def test_an_enumeration_is_filtered_by_equality_only(self):
        with pytest.raises(ContractError, match="'startswith' does not apply"):
            self.resource(estado=(typing.Literal['a', 'b'],
                                  Field(filterable=['startswith'])))

    def test_a_default_has_to_be_one_of_the_choices(self):
        with pytest.raises(ContractError, match='not one of its choices'):
            self.resource(estado=(typing.Literal['a', 'b'], Field(default='c')))

    def test_a_list_holds_values_of_its_type(self):
        field = self.resource(tags=(list[str], Field(default=['x']))).field('tags')

        assert field.many is True and field.default == ('x',)

    def test_a_list_cannot_be_filtered_searched_or_ordered(self):
        with pytest.raises(ContractError, match='a list cannot be filtered'):
            self.resource(tags=(list[str], Field(filterable=True)))
        with pytest.raises(ContractError, match='neither searched nor ordered'):
            self.resource(tags=(list[str], Field(orderable=True)))

    def test_a_list_of_choices_is_allowed(self):
        field = self.resource(colores=(list[self.Color], None)).field('colores')

        assert field.many and field.choices == ('red', 'blue')

    def test_a_list_default_of_another_type_is_refused(self):
        with pytest.raises(ContractError, match='the default has to be'):
            self.resource(numeros=(list[int], Field(default=['1'])))

    def test_a_generic_is_named_in_full(self):
        # list[int] passes for the class `list` on 3.9 and 3.10, and a message
        # saying "list is not a type" would not say which list.
        problems = field_problems(type=list[int])

        assert problems[0].startswith('precio: list[int] is not a type')

    def test_a_resource_is_held_by_its_key_not_inline(self):
        class Categoria(Resource):
            id: int = Field(pk=True)

        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)
                categoria: Categoria

        assert "Field(ref='Categoria')" in only_problem(caught)

    def test_a_bool_is_not_an_int_primary_key(self):
        # `issubclass(bool, int)` is true. Membership has to be by identity.
        problems = field_problems(name='id', type=bool, pk=True)

        assert len(problems) == 1
        assert 'must be int, str or UUID, not bool' in problems[0]

    def test_an_annotation_that_cannot_be_evaluated_is_blamed_on_its_field(
            self, declare):
        # One bad annotation must not hide the rest of the class's problems.
        with pytest.raises(ContractError) as caught:
            declare("""
                from __future__ import annotations

                from remote_framework.contract import Field, Resource

                class Producto(Resource):
                    id: int = Field(pk=True)
                    precio: Money
                    stock: int = Field(searchable=True)
            """)

        problems = caught.value.problems
        assert len(problems) == 2, problems
        assert problems[0].startswith("precio: its annotation 'Money' could "
                                      "not be evaluated (NameError")
        assert problems[1].startswith('stock: only text can be searchable')


    def test_a_field_named_like_its_type_says_how_to_fix_it(self, declare):
        # Without `from __future__ import annotations` the value is bound
        # before the annotation is evaluated, so `date` is the Field by then.
        with pytest.raises(ContractError) as caught:
            declare("""
                from datetime import date

                from remote_framework.contract import Field, Resource

                class Evento(Resource):
                    id: int = Field(pk=True)
                    date: date = Field()
            """)

        problem = only_problem(caught)
        assert problem.startswith(
            'date: the annotation resolved to the field itself')
        assert 'import datetime; date: datetime.date' in problem

    def test_the_hint_for_a_shadowed_type_does_not_borrow_the_fields_name(
            self, declare):
        # The fix is an example about `date`; interpolating the field's own
        # name into it told a field called `uuid` to become a datetime.date.
        with pytest.raises(ContractError) as caught:
            declare("""
                from uuid import UUID as uuid

                from remote_framework.contract import Field, Resource

                class Evento(Resource):
                    id: int = Field(pk=True)
                    uuid: uuid = Field()
            """)

        assert 'uuid: datetime.date' not in only_problem(caught)


class TestNames:
    @pytest.mark.parametrize('name, reason', [
        ('precio__lt', "'__' separates a field from its lookup"),
        ('precio_', 'a trailing underscore runs into the lookup separator'),
        ('_precio', 'private in Python'),
        ('año', 'not an ASCII identifier'),
        ('1precio', 'not an ASCII identifier'),
        ('', 'not an ASCII identifier'),
    ])
    def test_a_name_that_could_not_travel_is_refused(self, name, reason):
        problems = field_problems(name=name)

        assert len(problems) == 1, problems
        assert reason in problems[0]

    @pytest.mark.parametrize('name', sorted(RESERVED_FIELD_NAMES))
    def test_a_reserved_name_is_refused_saying_what_holds_it(self, name):
        problems = field_problems(name=name)

        assert problems == (f'{name} is reserved: '
                            f'{RESERVED_FIELD_NAMES[name]}. Rename the field',)

    def test_a_reserved_name_is_refused_in_a_declaration_too(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)
                limit: int = Field(filterable=True)

        assert only_problem(caught).startswith('limit is reserved')

    def test_a_non_ascii_resource_name_is_refused(self, declare):
        with pytest.raises(ContractError) as caught:
            declare("""
                from remote_framework.contract import Field, Resource

                class Categoría(Resource):
                    id: int = Field(pk=True)
            """)

        assert 'not an ASCII identifier' in only_problem(caught)


class TestThePrimaryKey:
    def test_a_resource_without_one_is_refused(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                nombre: str

        assert 'Field(pk=True)' in only_problem(caught)

    def test_two_are_refused(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)
                sku: str = Field(pk=True)

        assert 'declares 2 primary keys' in only_problem(caught)

    @pytest.mark.parametrize('pk_type', [int, str, uuid.UUID])
    def test_an_identity_type_is_accepted(self, pk_type):
        assert FieldSpec(name='id', type=pk_type, pk=True).pk

    @pytest.mark.parametrize('pk_type', [float, Decimal, datetime.date,
                                         datetime.datetime])
    def test_a_type_that_cannot_identify_a_record_is_refused(self, pk_type):
        problems = field_problems(name='id', type=pk_type, pk=True)

        assert len(problems) == 1
        assert 'a primary key must be int, str or UUID' in problems[0]

    def test_a_nullable_one_is_refused(self):
        problems = field_problems(name='id', nullable=True, pk=True)

        assert len(problems) == 1
        assert 'a primary key cannot be Optional' in problems[0]

    def test_a_bad_one_is_not_also_reported_missing(self):
        # Counting the keys that built successfully would add "it has no
        # primary key" to the real problem, and send the reader after it.
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: float = Field(pk=True)

        assert 'a primary key must be int, str or UUID' in only_problem(caught)


class TestFieldOptions:
    def test_only_text_can_be_searchable(self):
        problems = field_problems(searchable=True)

        assert len(problems) == 1
        assert 'only text can be searchable' in problems[0]

    def test_max_length_only_applies_to_text(self):
        problems = field_problems(max_length=10)

        assert problems == ('precio: max_length only applies to str, not int',)

    @pytest.mark.parametrize('value', [0, -1, True, 1.5, '10'])
    def test_max_length_has_to_be_a_positive_integer(self, value):
        problems = field_problems(type=str, max_length=value)

        assert problems == (f'precio: max_length must be a positive integer, '
                            f'not {value!r}',)

    @pytest.mark.parametrize('option, value', [
        ('pk', 1), ('searchable', 'yes'), ('orderable', None),
        ('nullable', 0),
    ])
    def test_a_flag_has_to_be_a_boolean(self, option, value):
        problems = field_problems(type=str, **{option: value})

        assert (f'precio: {option} must be True or False, not {value!r}'
                in problems)

    def test_a_misspelt_option_fails_on_its_own_line(self):
        with pytest.raises(TypeError, match='filterabel'):
            Field(filterabel=True)

    def test_options_are_keyword_only(self):
        with pytest.raises(TypeError):
            Field(True)

    def test_the_repr_shows_what_was_set(self):
        assert (repr(Field(pk=True, filterable=['gt']))
                == "Field(pk=True, filterable=['gt'])")
        assert repr(Field()) == 'Field()'


class TestWriteSemantics:
    """What a create has to carry, said by the contract itself."""

    def resource(self, **fields):
        annotations = {'id': int, **{name: kind for name, (kind, _) in fields.items()}}
        body = {'__annotations__': annotations, 'id': Field(pk=True),
                **{name: field for name, (_, field) in fields.items()}}
        return contract_of(type('Producto', (Resource,), body,
                                operations=['list', 'get', 'create']))

    def test_the_primary_key_is_read_only_unless_said_otherwise(self):
        # The server assigns identity in the common case. Changing this
        # default later would break contracts in one direction or the other.
        assert self.resource().pk.read_only is True

    def test_a_client_assigned_key_is_required_on_create(self):
        @service(name='catalogo', version='v1')
        class Catalogo:
            class Producto(Resource):
                sku: str = Field(pk=True, read_only=False)

        pk = contract_of(Catalogo).resource('Producto').pk
        assert pk.read_only is False and pk.required is True

    def test_required_means_writable_never_null_and_no_default(self):
        spec = self.resource(
            nombre=(str, Field()),
            notas=(Optional[str], Field()),
            stock=(int, Field(default=0)),
            alta=(datetime.datetime, Field(read_only=True)))

        assert [f.name for f in spec.fields if f.required] == ['nombre']

    @pytest.mark.parametrize('kind, default', [
        (bool, True), (int, 3), (float, 1.5), (float, 2), (Decimal, Decimal('9.99')),
        (str, 'x'), (datetime.date, datetime.date(2024, 1, 1)),
        (datetime.datetime, datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)),
        (uuid.UUID, uuid.UUID(int=1)),
    ])
    def test_a_default_of_the_field_type_is_accepted(self, kind, default):
        assert self.resource(campo=(kind, Field(default=default))).field(
            'campo').default == default

    @pytest.mark.parametrize('kind, default', [
        (int, True),                      # a bool is a different JSON value
        (bool, 1),
        (Decimal, 9.99),                  # the float's rounding, in every row
        (datetime.date, datetime.datetime(2024, 1, 1)),
        (str, 3),
        (uuid.UUID, '00000000-0000-0000-0000-000000000001'),
    ])
    def test_a_default_of_another_type_is_refused(self, kind, default):
        with pytest.raises(ContractError, match='the default has to be'):
            self.resource(campo=(kind, Field(default=default)))

    def test_a_naive_datetime_default_is_refused(self):
        with pytest.raises(ContractError, match='needs a time zone'):
            self.resource(alta=(datetime.datetime,
                                Field(default=datetime.datetime(2024, 1, 1))))

    def test_none_is_a_default_only_for_an_optional_field(self):
        assert self.resource(notas=(Optional[str], Field(default=None))).field(
            'notas').default is None
        with pytest.raises(ContractError, match='default=None on a field that is never null'):
            self.resource(notas=(str, Field(default=None)))

    def test_a_read_only_field_cannot_have_a_default(self):
        with pytest.raises(ContractError, match='default would never apply'):
            self.resource(alta=(int, Field(read_only=True, default=0)))

    def test_a_default_longer_than_max_length_is_refused(self):
        with pytest.raises(ContractError, match='longer than its max_length'):
            self.resource(nombre=(str, Field(max_length=3, default='abcd')))

    def test_read_only_must_be_a_boolean(self):
        with pytest.raises(ContractError, match='read_only must be True or False'):
            self.resource(nombre=(str, Field(read_only='yes')))

    def test_a_default_on_a_resource_nobody_writes_is_refused(self):
        # It would never apply, and the export could not carry it.
        with pytest.raises(ContractError, match="neither 'create' nor 'update'"):
            class Producto(Resource):
                id: int = Field(pk=True)
                stock: int = Field(default=0)

    def test_specs_with_different_defaults_differ(self):
        # The diff compares specs; a changed default has to be visible.
        one = self.resource(stock=(int, Field(default=0)))
        other = self.resource(stock=(int, Field(default=1)))
        assert one != other


class TestValueConstraints:
    """What a value may be, beyond its type, said once in the contract."""

    def test_bounds_lengths_and_a_pattern_read_back_as_written(self):
        class Existencia(Resource):
            sku: str = Field(pk=True, read_only=False, min_length=3, max_length=12,
                             pattern=r'^[A-Z0-9-]+$')
            cantidad: int = Field(ge=0)
            precio: Decimal = Field(gt=Decimal('0'), le=Decimal('9999.99'))
            descuento: float = Field(ge=0, lt=1)

        sku, cantidad, precio, descuento = contract_of(Existencia).fields
        assert (sku.min_length, sku.max_length, sku.pattern) == (3, 12, r'^[A-Z0-9-]+$')
        assert (cantidad.ge, cantidad.gt, cantidad.le, cantidad.lt) == (0, None, None, None)
        assert (precio.gt, precio.le) == (Decimal('0'), Decimal('9999.99'))
        assert (descuento.ge, descuento.lt) == (0, 1)
        assert cantidad.constrained and not FieldSpec(name='x', type=int).constrained

    @pytest.mark.parametrize('options, expected', [
        ({'type': str, 'ge': 1}, 'bound a number'),
        ({'type': bool, 'le': 1}, 'bound a number'),
        ({'ge': 1.5}, 'ge has to be a finite int'),
        ({'ge': True}, 'ge has to be a finite int'),
        ({'type': float, 'le': float('inf')}, 'le has to be a finite float'),
        ({'type': float, 'le': float('nan')}, 'le has to be a finite float'),
        ({'type': Decimal, 'ge': 0.1}, 'binary expansion'),
        ({'type': Decimal, 'ge': Decimal('NaN')}, 'finite int or Decimal'),
        ({'ge': 0, 'gt': 0}, 'ge and gt both'),
        ({'le': 9, 'lt': 9}, 'le and lt both'),
        ({'ge': 5, 'le': 4}, 'no number is within its bounds'),
        ({'type': float, 'gt': 1, 'le': 1}, 'no number is within its bounds'),
        ({'min_length': 2}, 'min_length only applies to str'),
        ({'type': str, 'min_length': 0}, 'min_length must be a positive integer'),
        ({'type': str, 'min_length': 5, 'max_length': 4}, 'more than max_length'),
        ({'pattern': 'x'}, 'pattern only applies to str'),
        ({'type': str, 'pattern': 7}, 'as text'),
        ({'type': str, 'pattern': '(unclosed'}, 'not a regular expression'),
    ])
    def test_a_constraint_that_could_not_be_honoured_is_refused(self, options, expected):
        problems = field_problems(**options)
        assert any(expected in problem for problem in problems), problems

    def test_equal_inclusive_bounds_admit_exactly_one_value(self):
        assert FieldSpec(name='precio', type=int, ge=3, le=3).ge == 3

    @pytest.mark.parametrize('options', [
        {'default': -1, 'ge': 0},
        {'type': str, 'default': 'ab', 'min_length': 3},
        {'type': str, 'default': 'abc', 'pattern': '^[0-9]+$'},
        {'type': int, 'many': True, 'default': (1, 0), 'gt': 0},
    ])
    def test_a_default_outside_the_constraints_is_refused(self, options):
        problems = field_problems(**options)
        assert any('the default is' in p and 'could never be stored' in p
                   for p in problems), problems

    def test_a_choice_outside_the_constraints_is_refused(self):
        problems = field_problems(type=int, choices=(1, 2, 30), le=10)
        assert list(problems) == ['precio: the choice 30 is more than its maximum of 10 (le), '
                            'so it could never be stored']

    def test_a_pattern_is_searched_as_json_schema_does(self):
        from remote_framework.contract import constraint_problem
        loose = FieldSpec(name='sku', type=str, pattern='[0-9]')
        whole = FieldSpec(name='sku', type=str, pattern='^[0-9]+$')

        assert constraint_problem(loose, 'abc1') is None
        assert constraint_problem(whole, 'abc1') == 'not a match for its pattern ^[0-9]+$'

    def test_a_nan_is_outside_any_bound(self):
        # NaN compares false with everything: without this it passes them all.
        from remote_framework.contract import constraint_problem
        assert constraint_problem(FieldSpec(name='x', type=float, le=1), float('nan'))

    def test_a_list_bounds_each_element(self):
        class Lote(Resource):
            id: int = Field(pk=True)
            medidas: list[int] = Field(ge=1)

        assert contract_of(Lote).field('medidas').ge == 1


class TestConstrainedParameters:
    def test_a_parameter_is_constrained_with_annotated(self):
        class Existencia(Resource, operations=['get']):
            sku: str = Field(pk=True, read_only=False)

            @action()
            def reservar(self, cantidad: typing.Annotated[int, Field(ge=1)],
                         nota: typing.Annotated[str, Field(max_length=20)] = '') -> None: ...

        cantidad, nota = contract_of(Existencia).action('reservar').params
        assert (cantidad.ge, cantidad.required) == (1, True)
        assert (nota.max_length, nota.default, nota.required) == (20, '', False)

    def test_or_with_a_field_as_its_default(self):
        class Existencia(Resource, operations=['get']):
            sku: str = Field(pk=True, read_only=False)

            @action()
            def reservar(self, cantidad: int = Field(ge=1, default=1)) -> None: ...

        (cantidad,) = contract_of(Existencia).action('reservar').params
        assert (cantidad.ge, cantidad.default) == (1, 1)

    def test_annotated_also_declares_a_field(self):
        class Existencia(Resource):
            sku: str = Field(pk=True, read_only=False)
            cantidad: typing.Annotated[int, Field(ge=0)] | None = Field(filterable=True)

        cantidad = contract_of(Existencia).field('cantidad')
        assert (cantidad.ge, cantidad.nullable, cantidad.lookups) == (0, True, ('exact', 'in'))

    def test_an_option_said_twice_is_refused(self):
        with pytest.raises(ContractError) as caught:
            class Existencia(Resource):
                sku: str = Field(pk=True, read_only=False)
                cantidad: typing.Annotated[int, Field(ge=0)] = Field(ge=1)

        assert 'ge set both in Annotated[...]' in only_problem(caught)

    @pytest.mark.parametrize('metadata', ["'meta'", 'Field(ge=0), Field(le=9)',
                                          "Field(ge=0), 'meta'"])
    def test_annotated_carries_one_field_and_nothing_else(self, metadata, declare):
        # Metadata nobody reads would look like a constraint and enforce none.
        with pytest.raises(ContractError) as caught:
            declare(f"""
                import typing
                from remote_framework.contract import Field, Resource

                class Existencia(Resource):
                    sku: str = Field(pk=True, read_only=False)
                    cantidad: typing.Annotated[int, {metadata}]
            """)
        assert 'carries one Field(...) and nothing else' in only_problem(caught)


class TestInitialValues:
    """Where a read-only field starts, which the server sets on every create."""

    def test_a_read_only_field_states_where_it_starts(self):
        class Existencia(Resource, operations=['get', 'create']):
            sku: str = Field(pk=True, read_only=False)
            reservada: int = Field(read_only=True, initial=0)
            marcas: list[str] = Field(read_only=True, initial=['nueva'])

        reservada, marcas = contract_of(Existencia).fields[1:]
        assert (reservada.initial, reservada.has_initial, reservada.required) == (0, True, False)
        assert marcas.initial == ('nueva',)

    @pytest.mark.parametrize('options, expected', [
        ({'initial': 0}, 'initial is what the server stores in a read-only field'),
        ({'pk': True, 'initial': 1}, 'initial is what the server stores'),
        ({'read_only': True, 'initial': 'x'}, 'the initial value has to be a int'),
        ({'read_only': True, 'initial': -1, 'ge': 0}, 'the initial value is less than'),
        ({'read_only': True, 'initial': None}, 'initial=None on a field that is never null'),
        ({'read_only': True, 'many': True, 'initial': 3}, 'a list of int'),
    ])
    def test_an_initial_value_that_could_not_apply_is_refused(self, options, expected):
        problems = field_problems(**options)
        assert any(expected in problem for problem in problems), problems

    def test_null_is_an_initial_value_only_of_a_nullable_field(self):
        assert FieldSpec(name='x', type=int, read_only=True, nullable=True,
                         initial=None).has_initial


class Linea(Message):
    producto: int = Field(ref='catalogo.Producto')
    cantidad: int = Field(ge=1)
    nota: str = Field(default='', max_length=40)


class Direccion(Message):
    calle: str
    cp: str | None


class Cotizacion(Message):
    total: Decimal
    lineas: list[Linea]


class TestMessages:
    """Structures without identity, declared once and used by name."""

    @staticmethod
    def pedidos():
        @service(name='pedidos', version='v1')
        class Pedidos:
            class Pedido(Resource, operations=['list', 'get', 'create']):
                id: int = Field(pk=True)
                lineas: list[Linea]
                envio: Direccion | None = Field(default=None)

                @action()
                def cotizar(self, destino: Direccion) -> Cotizacion: ...

        return contract_of(Pedidos)

    def test_a_field_a_parameter_and_an_answer_hold_one(self):
        pedido = self.pedidos().resource('Pedido')
        lineas, envio = pedido.field('lineas'), pedido.field('envio')
        cotizar = pedido.action('cotizar')

        assert (lineas.message, lineas.many, lineas.required) == (contract_of(Linea), True, True)
        assert (envio.message.name, envio.nullable, envio.default) == ('Direccion', True, None)
        assert cotizar.param('destino').message == contract_of(Direccion)
        assert cotizar.message == contract_of(Cotizacion)
        assert lineas.stored_as_json and not pedido.field('id').stored_as_json

    def test_the_service_lists_every_message_it_uses_inner_ones_first(self):
        assert [m.name for m in self.pedidos().messages] == ['Linea', 'Direccion', 'Cotizacion']

    def test_its_fields_take_a_resource_fields_options(self):
        linea = contract_of(Linea)
        assert (linea.field('cantidad').ge, linea.field('nota').default) == (1, '')
        assert linea.field('producto').ref_service == 'catalogo'

    def test_a_value_fills_what_has_a_default_and_refuses_what_is_missing(self):
        assert Linea(producto=1, cantidad=2).as_dict() == {
            'producto': 1, 'cantidad': 2, 'nota': ''}
        assert Direccion(calle='Mayor 1').cp is None       # Optional: None
        with pytest.raises(TypeError, match='missing: cantidad'):
            Linea(producto=1)
        with pytest.raises(TypeError, match='unknown: cantidd'):
            Linea(producto=1, cantidad=2, cantidd=3)

    def test_a_value_inside_a_value_comes_out_as_a_dict(self):
        cotizacion = Cotizacion(total=Decimal('3'), lineas=[Linea(producto=1, cantidad=3)])
        assert cotizacion.as_dict()['lineas'] == [{'producto': 1, 'cantidad': 3, 'nota': ''}]
        assert cotizacion == Cotizacion(total=Decimal('3'),
                                        lineas=[Linea(producto=1, cantidad=3)])

    def test_its_repr_names_it_and_nothing_it_holds(self):
        # A value can hold anything, and reprs end up in logs.
        assert repr(Direccion(calle='secreto')) == '<Direccion>'

    def test_the_base_class_is_not_a_value(self):
        with pytest.raises(TypeError, match='declare a subclass'):
            Message()

    @pytest.mark.parametrize('body, expected', [
        ("id: int = Field(pk=True)", 'a message has no identity'),
        ("total: int = Field(read_only=True)", 'a message is written whole'),
        ("total: int = Field(filterable=True)", 'nothing inside a message is filtered'),
        ("total: int = Field(read_only=True, initial=0)", 'a message is written whole'),
        ("total: dict", 'dict is not a type a contract can carry'),
    ])
    def test_what_needs_an_identity_or_a_column_is_refused_inside(self, body, expected, declare):
        with pytest.raises(ContractError) as caught:
            declare(f"""
                from remote_framework.contract import Field, Message

                class Suelto(Message):
                    {body}
            """)
        assert expected in str(caught.value)

    def test_an_empty_one_is_refused(self):
        with pytest.raises(ContractError, match='it has no fields'):
            MessageSpec(name='Vacio', fields=[])

    def test_an_action_inside_is_refused(self):
        with pytest.raises(ContractError, match='a message has none'):
            class ConAccion(Message):
                total: int

                @action()
                def recalcular(self) -> None: ...

    def test_it_derives_from_message_alone(self):
        with pytest.raises(ContractError, match='derives from Message alone'):
            class Hija(Direccion):
                piso: int

    @pytest.mark.parametrize('options, expected', [
        ({'filterable': True}, 'can be neither filtered'),
        ({'ge': 1}, "constrain a value of Direccion's own fields"),
        ({'default': {'calle': 'x'}}, 'None, on an Optional one'),
        ({'pk': True}, 'a primary key is one scalar value'),
    ])
    def test_a_field_holding_one_refuses_what_belongs_to_its_fields(self, options,
                                                                    expected):
        with pytest.raises(ContractError) as caught:
            class Pedido(Resource):
                id: int = Field(pk=True) if not options.get('pk') else Field()
                envio: Direccion = Field(**options)

        assert expected in str(caught.value)

    def test_a_list_of_them_defaults_to_an_empty_one_only(self):
        with pytest.raises(ContractError, match='an empty list'):
            FieldSpec(name='lineas', type=contract_of(Linea), many=True,
                      default=({'producto': 1, 'cantidad': 1},))
        assert FieldSpec(name='lineas', type=contract_of(Linea), many=True,
                         default=[]).default == ()

    def test_an_answer_is_named_by_class_or_by_text(self, declare):
        module = declare("""
            from remote_framework.contract import Field, Message, Resource, action

            class Recibo(Message):
                total: int

            class Pedido(Resource):
                id: int = Field(pk=True)

                @action()
                def pagar(self) -> 'Recibo': ...
        """)
        assert module.Pedido.__remote_contract__.action('pagar').message.name == 'Recibo'

    def test_anything_else_as_an_answer_is_refused(self):
        with pytest.raises(ContractError, match=r'returns the resource \(Pedido\), a Message'):
            class Pedido(Resource):
                id: int = Field(pk=True)

                @action()
                def pagar(self) -> int: ...

    def test_two_different_messages_cannot_share_a_name(self, declare):
        with pytest.raises(ContractError, match='two different messages are called Linea'):
            declare("""
                from remote_framework.contract import Field, Message, Resource, service

                class Linea(Message):
                    cantidad: int

                A = Linea

                class Linea(Message):
                    unidades: int

                @service(name='pedidos', version='v1')
                class Pedidos:
                    class Pedido(Resource):
                        id: int = Field(pk=True)
                        lineas: list[A]
                        otras: list[Linea]
            """)

    def test_a_message_named_as_a_resource_is_refused(self, declare):
        with pytest.raises(ContractError, match='named as the resource Pedido'):
            declare("""
                from remote_framework.contract import Field, Message, Resource, service

                class Pedido(Message):
                    total: int

                @service(name='pedidos', version='v1')
                class Pedidos:
                    class Factura(Resource):
                        id: int = Field(pk=True)
                        pedido: Pedido

                    class Pedido(Resource):
                        id: int = Field(pk=True)
            """)

    def test_a_reference_inside_one_is_checked_like_any_other(self, declare):
        with pytest.raises(ContractError, match='Renglon.producto refers to Producto'):
            declare("""
                from remote_framework.contract import Field, Message, Resource, service

                class Renglon(Message):
                    producto: int = Field(ref='Producto')

                @service(name='pedidos', version='v1')
                class Pedidos:
                    class Pedido(Resource):
                        id: int = Field(pk=True)
                        lineas: list[Renglon]
            """)


class TestPageSizes:
    def test_a_resource_has_the_default_page_sizes(self):
        @service(name='catalogo', version='v1')
        class Catalogo:
            class Producto(Resource):
                id: int = Field(pk=True)

        resource = contract_of(Catalogo).resource('Producto')
        assert (resource.page_size, resource.max_page_size) == (100, 1000)

    def test_page_sizes_are_declared_in_the_header(self):
        class Producto(Resource, page_size=20, max_page_size=50):
            id: int = Field(pk=True)

        assert contract_of(Producto).page_size == 20

    @pytest.mark.parametrize('options, expected', [
        ({'page_size': 0}, 'page_size must be a positive integer'),
        ({'max_page_size': True}, 'max_page_size must be a positive integer'),
        ({'page_size': 60, 'max_page_size': 50}, 'larger than max_page_size'),
    ])
    def test_impossible_page_sizes_are_refused(self, options, expected):
        with pytest.raises(ContractError, match=expected):
            class Producto(Resource, **options):
                id: int = Field(pk=True)

    def test_page_sizes_on_a_resource_nobody_lists_are_refused(self):
        with pytest.raises(ContractError, match="only apply to 'list'"):
            class Producto(Resource, operations=['get'], page_size=10):
                id: int = Field(pk=True)


class TestReferences:
    """Field(ref=...), the key of another resource of the service."""

    def test_a_reference_holds_the_key_of_its_target(self):
        @service(name='tienda', version='v1')
        class Tienda:
            class Categoria(Resource):
                id: int = Field(pk=True)

            class Producto(Resource):
                id: int = Field(pk=True)
                categoria: int = Field(ref='Categoria', filterable=True)

        assert contract_of(Tienda).resource('Producto').field('categoria').ref == 'Categoria'

    def test_a_resource_of_another_service_is_named_with_its_service(self):
        # Nothing here can check it, so nothing is checked but the
        # spelling; the schema documents it.
        @service(name='pedidos', version='v1')
        class Pedidos:
            class Pedido(Resource):
                id: int = Field(pk=True)
                producto: int = Field(ref='catalogo.Producto', filterable=True)
                sku: str = Field(ref='inventario.Existencia')

        pedido = contract_of(Pedidos).resource('Pedido')
        assert pedido.field('producto').ref_service == 'catalogo'
        assert pedido.field('sku').ref == 'inventario.Existencia'
        assert FieldSpec(name='x', type=int, ref='Categoria').ref_service is None

    @pytest.mark.parametrize('ref, expected', [
        ('.Producto', "before the dot goes the other service's name"),
        ('Catalogo.Producto', "before the dot goes the other service's name"),
        ('cata-logo.Producto', "before the dot goes the other service's name"),
        ('catalogo.', 'not an ASCII identifier'),
    ])
    def test_a_malformed_name_of_another_service_is_refused(self, ref, expected):
        with pytest.raises(ContractError, match=expected):
            class Pedido(Resource):
                id: int = Field(pk=True)
                producto: int = Field(ref=ref)

    def test_this_service_named_as_another_is_refused(self):
        # One resource, two spellings: a diff would see a change that is not.
        with pytest.raises(ContractError, match="write ref='Categoria'"):
            @service(name='tienda', version='v1')
            class Tienda:
                class Categoria(Resource):
                    id: int = Field(pk=True)

                class Producto(Resource):
                    id: int = Field(pk=True)
                    categoria: int = Field(ref='tienda.Categoria')

    def test_a_target_the_service_does_not_declare_is_refused(self):
        with pytest.raises(ContractError, match="ref='catalog.Marca'"):
            @service(name='tienda', version='v1')
            class Tienda:
                class Producto(Resource):
                    id: int = Field(pk=True)
                    marca: int = Field(ref='Marca')

        with pytest.raises(ContractError, match='refers to Marca, which this service'):
            @service(name='tienda', version='v1')
            class Tienda:
                class Producto(Resource):
                    id: int = Field(pk=True)
                    marca: int = Field(ref='Marca')

    def test_a_key_of_the_wrong_type_is_refused(self):
        with pytest.raises(ContractError, match='holds a str, and Categoria.id is a int'):
            @service(name='tienda', version='v1')
            class Tienda:
                class Categoria(Resource):
                    id: int = Field(pk=True)

                class Producto(Resource):
                    id: int = Field(pk=True)
                    categoria: str = Field(ref='Categoria')

    @pytest.mark.parametrize('annotation, option, expected', [
        (int, Field(pk=True, ref='Otro'), 'not a reference to another one'),
        (float, Field(ref='Otro'), 'a reference holds a key'),
        (typing.Literal[1, 2], Field(ref='Otro'), 'not a fixed list of values'),
    ])
    def test_what_cannot_be_a_reference(self, annotation, option, expected):
        with pytest.raises(ContractError, match=expected):
            type('Producto', (Resource,), {
                '__annotations__': {'id': int, 'otro': annotation}
                if not option.pk else {'otro': annotation},
                **({'id': Field(pk=True)} if not option.pk else {}), 'otro': option})


class TestActions:
    """Operations on a record that are not CRUD."""

    def test_an_action_is_declared_as_a_method(self):
        class Pedido(Resource, operations=['get']):
            id: int = Field(pk=True)

            @action(idempotent=True)
            def cancelar(self, motivo: str, urgente: bool = False) -> 'Pedido': ...

            @action()
            def avisar(self) -> None: ...

            def ayuda(self):          # a plain method is not an action
                return 'texto'

        cancelar, avisar = contract_of(Pedido).actions
        assert (cancelar.name, cancelar.returns, cancelar.idempotent) == (
            'cancelar', 'record', True)
        assert [(p.name, p.required) for p in cancelar.params] == [
            ('motivo', True), ('urgente', False)]
        assert (avisar.returns, avisar.params) == ('nothing', ())

    def test_the_resource_can_be_named_as_a_type_checker_resolves_it(self):
        # Inside its service, the bare name is not one mypy can find; the
        # service's name in front of it, or Self, is.
        @service(name='ventas', version='v1')
        class Ventas:
            class Pedido(Resource, operations=['get']):
                id: int = Field(pk=True)

                @action()
                def cerrar(self) -> 'Ventas.Pedido': ...

                @action()
                def abrir(self) -> 'Self': ...  # noqa: F821 -- read by name

        assert [a.returns for a in contract_of(Ventas.Pedido).actions] == ['record', 'record']

    @pytest.mark.skipif(sys.version_info < (3, 11), reason='typing.Self is 3.11')
    def test_typing_self_is_the_resource(self):
        from typing import Self

        class Pedido(Resource, operations=['get']):
            id: int = Field(pk=True)

            @action()
            def cerrar(self) -> Self: ...

        assert contract_of(Pedido).action('cerrar').returns == 'record'

    @pytest.mark.parametrize('method, expected', [
        ('def x(self, motivo) -> None: ...', 'motivo has no annotation'),
        ('def x(self, *motivos: str) -> None: ...', 'have no wire form'),
        ('def x(self) -> int: ...', 'returns the resource'),
        ('def x(self, cuanto: complex) -> None: ...', 'is not a type a contract'),
    ])
    def test_what_an_action_cannot_be(self, method, expected):
        namespace = {}
        exec(method, {}, namespace)
        with pytest.raises(ContractError, match=expected):
            type('Pedido', (Resource,), {'__annotations__': {'id': int},
                                         'id': Field(pk=True),
                                         'x': action()(namespace['x'])})

    def test_an_action_cannot_share_a_name_with_a_field_or_an_operation(self):
        with pytest.raises(ContractError, match="shares its name"):
            class Pedido(Resource):
                id: int = Field(pk=True)

                @action()
                def delete(self) -> None: ...

    def test_the_options_go_as_keywords(self):
        with pytest.raises(TypeError, match='keywords'):
            action(lambda self: None)


class TestTheShapeOfAResource:
    def test_a_field_without_an_annotation_is_refused(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)
                precio = Field(filterable=True)

        assert 'precio: <type> = Field(...)' in only_problem(caught)

    def test_a_plain_default_is_refused_without_echoing_it(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)
                api_key: str = 'sk-live-do-not-print-me'

        problem = only_problem(caught)
        assert 'api_key has a plain value (str)' in problem
        assert 'Field(default=...)' in problem
        assert 'sk-live-do-not-print-me' not in str(caught.value)

    def test_a_stray_constant_is_refused_without_echoing_it(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)
                TOKEN = 'sk-live-do-not-print-me'

        assert 'TOKEN = <str> has no annotation' in only_problem(caught)
        assert 'sk-live-do-not-print-me' not in str(caught.value)

    def test_a_django_meta_is_refused_rather_than_ignored(self):
        # Silently ignoring it would leave a reader believing its options
        # applied.
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)

                class Meta:
                    ordering = ['nombre']

        assert '`class Meta` means nothing here' in only_problem(caught)

    def test_operations_in_the_class_body_point_to_the_header(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)
                operations = ['list', 'get', 'delete']

        assert 'It goes in the class header' in only_problem(caught)

    def test_inheriting_from_another_resource_is_refused(self):
        class Base(Resource):
            id: int = Field(pk=True)

        with pytest.raises(ContractError) as caught:
            class Producto(Base):
                nombre: str

        problems = caught.value.problems
        assert 'a resource derives from Resource alone' in problems[0]

    def test_mixing_in_another_base_is_refused(self):
        class Mixin:
            pass

        with pytest.raises(ContractError) as caught:
            class Producto(Resource, Mixin):
                id: int = Field(pk=True)

        assert 'it inherits from Resource, ' in only_problem(caught)

    def test_an_instance_is_a_whole_record(self):
        # Records of a resource are instances of the declaration,
        # typed by its own annotations.
        class Producto(Resource):
            id: int = Field(pk=True)
            nombre: str

        record = Producto(id=1, nombre='eje')

        assert (record.id, record.nombre) == (1, 'eje')
        assert record == Producto(id=1, nombre='eje')
        assert record.as_dict() == {'id': 1, 'nombre': 'eje'}

    @pytest.mark.parametrize('values, expected', [
        ({'id': 1}, 'missing: nombre'),
        ({'id': 1, 'nombre': 'x', 'coste': 3}, 'unknown: coste'),
    ])
    def test_a_record_has_exactly_the_declared_fields(self, values, expected):
        class Producto(Resource):
            id: int = Field(pk=True)
            nombre: str

        with pytest.raises(TypeError, match=expected):
            Producto(**values)

    def test_a_record_repr_shows_the_key_and_nothing_else(self):
        class Cuenta(Resource):
            id: int = Field(pk=True)
            token: str

        assert repr(Cuenta(id=7, token='sk-live-secret')) == '<Cuenta id=7>'

    def test_the_base_itself_builds_nothing(self):
        with pytest.raises(TypeError, match='base of a declaration'):
            Resource()

    def test_every_problem_in_one_declaration_is_reported_at_once(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource, operations=['list', 'purge']):
                id: float = Field(pk=True)
                nombre: str = Field(filterable=['gt'])
                stock: int = Field(searchable=True)

        assert len(caught.value.problems) == 4, caught.value.problems

    def test_a_bad_filterable_does_not_hide_the_fields_other_problems(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)
                precio__x: int = Field(filterable='gt')

        problems = caught.value.problems
        assert len(problems) == 2, problems
        assert "'__' separates a field from its lookup" in problems[0]
        assert "Did you mean ['gt']?" in problems[1]

    def test_the_message_lists_every_problem_under_the_declaration(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource):
                id: int = Field(pk=True)
                limit: int
                offset: int

        message = str(caught.value)
        assert message.startswith(
            'TestTheShapeOfAResource.test_the_message_lists_every_problem_'
            'under_the_declaration.<locals>.Producto is not a valid contract:'
            '\n  - limit is reserved')
        assert '\n  - offset is reserved' in message
        assert isinstance(caught.value, RemoteModelException)


class TestOperations:
    def test_a_resource_is_read_only_by_default(self):
        class Producto(Resource):
            id: int = Field(pk=True)

        assert contract_of(Producto).operations == ('list', 'get')

    def test_writing_is_opt_in(self):
        class Producto(Resource, operations=['list', 'get', 'create']):
            id: int = Field(pk=True)

        assert contract_of(Producto).operations == ('list', 'get', 'create')

    def test_they_are_kept_in_canonical_order(self):
        class Producto(Resource, operations=('delete', 'get', 'list')):
            id: int = Field(pk=True)

        assert contract_of(Producto).operations == ('list', 'get', 'delete')

    def test_an_unknown_operation_is_refused_naming_the_real_ones(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource, operations=['list', 'purge']):
                id: int = Field(pk=True)

        problem = only_problem(caught)
        assert "'purge' is not an operation" in problem
        assert ', '.join(OPERATIONS) in problem

    def test_none_at_all_is_refused(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource, operations=[]):
                id: int = Field(pk=True)

        assert "the default, ['list', 'get']" in only_problem(caught)

    def test_a_string_is_refused(self):
        with pytest.raises(ContractError) as caught:
            class Producto(Resource, operations='list'):
                id: int = Field(pk=True)

        assert "a list such as ['list', 'get']" in only_problem(caught)

    @pytest.mark.parametrize('option, reported', [
        ({'filterable': True}, 'filterable'),
        ({'searchable': True}, 'searchable'),
        ({'orderable': True}, 'orderable'),
        ({'filterable': ['icontains'], 'orderable': True},
         'filterable and orderable'),
    ])
    def test_a_capability_on_a_resource_that_cannot_be_listed_is_refused(
            self, option, reported):
        # Filters, search and ordering only apply to list. Without it they
        # promise what nothing serves, and an export could not carry them.
        with pytest.raises(ContractError) as caught:
            class Producto(Resource, operations=['get', 'create']):
                id: int = Field(pk=True)
                nombre: str = Field(**option)

        assert only_problem(caught).startswith(
            f"nombre is {reported}, but the resource does not allow 'list'")

    def test_the_same_holds_for_a_spec_built_by_hand(self):
        with pytest.raises(ContractError) as caught:
            ResourceSpec(name='Producto', operations=['get'], fields=[
                FieldSpec(name='id', type=int, pk=True, lookups=['exact'])])

        assert "does not allow 'list'" in only_problem(caught)

    def test_a_misspelt_class_keyword_is_a_type_error(self):
        with pytest.raises(TypeError, match='operation'):
            class Producto(Resource, operation=['list']):
                id: int = Field(pk=True)


def producto():
    """A fresh, valid resource class, for tests about the service around it."""
    class Producto(Resource):
        id: int = Field(pk=True)

    return Producto


class TestTheService:
    def test_it_needs_a_name_and_a_version(self):
        with pytest.raises(ContractError) as caught:
            @service()
            class Catalogo:
                Producto = producto()

        problems = caught.value.problems
        assert problems == (
            "the service has no name: @service(name='catalog', version='v1')",
            "the service has no version: "
            "@service(name='catalog', version='v1')")

    @pytest.mark.parametrize('name', ['Catalogo', 'catalogo-v1', '1catalogo',
                                      '', 'catálogo', 'catalogo '])
    def test_a_name_that_is_not_a_url_segment_and_a_package_is_refused(
            self, name):
        with pytest.raises(ContractError) as caught:
            ServiceSpec(name=name, version='v1',
                        resources=[contract_of(producto())])

        assert 'lowercase ASCII letters' in only_problem(caught)

    @pytest.mark.parametrize('version', ['v0', 'v1', 'v12'])
    def test_a_major_version_is_accepted(self, version):
        spec = ServiceSpec(name='catalogo', version=version,
                           resources=[contract_of(producto())])

        assert spec.version == version

    @pytest.mark.parametrize('version', ['1', 'V1', 'v01', 'v1.2', 'v1beta1',
                                         '', 1])
    def test_anything_finer_or_differently_spelt_is_refused(self, version):
        with pytest.raises(ContractError) as caught:
            ServiceSpec(name='catalogo', version=version,
                        resources=[contract_of(producto())])

        assert 'the major number alone' in only_problem(caught)

    def test_the_decorator_has_to_be_called(self):
        with pytest.raises(TypeError, match=r"@service\(name='catalog'"):
            @service
            class Catalogo:
                Producto = producto()

    def test_it_decorates_classes_only(self):
        with pytest.raises(TypeError, match='not a function'):
            @service(name='catalogo', version='v1')
            def catalogo():
                pass

    def test_a_service_with_no_resources_is_refused(self):
        with pytest.raises(ContractError) as caught:
            @service(name='catalogo', version='v1')
            class Catalogo:
                pass

        assert 'it declares no resources' in only_problem(caught)

    def test_anything_but_a_resource_is_refused(self):
        with pytest.raises(ContractError) as caught:
            @service(name='catalogo', version='v1')
            class Catalogo:
                Producto = producto()
                TIMEOUT = 5

                def cancelar(self):
                    pass

        assert caught.value.problems == (
            'TIMEOUT is not a resource (<int>). A service holds resources and '
            'events, and nothing else, for now: move it out of the class',
            'cancelar is not a resource (a method). A service holds resources '
            'and events, and nothing else, for now: move it out of the class')

    def test_an_alias_would_rename_a_resource_and_is_refused(self):
        with pytest.raises(ContractError) as caught:
            @service(name='catalogo', version='v1')
            class Catalogo:
                Item = producto()

        # And only that: "no resources" would be the same problem twice.
        assert 'Call the attribute Producto' in only_problem(caught)

    def test_a_resource_belongs_to_one_service(self):
        shared = producto()

        @service(name='catalogo', version='v1')
        class Catalogo:
            Producto = shared

        with pytest.raises(ContractError) as caught:
            @service(name='tienda', version='v1')
            class Tienda:
                Producto = shared

        assert 'already belongs to' in only_problem(caught)

    def test_a_failed_declaration_claims_no_resource(self):
        shared = producto()

        with pytest.raises(ContractError):
            @service(name='Not-Valid', version='v1')
            class Broken:
                Producto = shared

        @service(name='catalogo', version='v1')
        class Catalogo:
            Producto = shared

        assert contract_of(Catalogo).resources == (contract_of(shared),)

    def test_it_does_not_inherit_resources(self):
        # A subclass's __dict__ holds none of its parent's resources: accepted,
        # it would be a service that silently served less than it appeared to.
        @service(name='catalogo', version='v1')
        class Catalogo:
            Producto = producto()

        with pytest.raises(ContractError) as caught:
            @service(name='catalogo', version='v2')
            class CatalogoV2(Catalogo):
                Categoria = producto()

        assert any(p.startswith('it inherits from ')
                   and p.endswith('a new version is a new declaration')
                   for p in caught.value.problems), caught.value.problems

    def test_decorating_twice_is_refused(self):
        @service(name='catalogo', version='v1')
        class Catalogo:
            Producto = producto()

        with pytest.raises(ContractError) as caught:
            service(name='catalogo', version='v2')(Catalogo)

        assert 'already a service' in only_problem(caught)

    def test_a_resource_cannot_be_a_service(self):
        with pytest.raises(ContractError) as caught:
            service(name='catalogo', version='v1')(producto())

        assert 'a resource cannot also be a service' in only_problem(caught)

    def test_resources_differing_only_in_case_are_refused(self):
        # Both would end up at the same URL once paths are derived from names.
        with pytest.raises(ContractError) as caught:
            ServiceSpec(name='catalogo', version='v1', resources=[
                ResourceSpec(name='Producto',
                             fields=[FieldSpec(name='id', type=int, pk=True)]),
                ResourceSpec(name='PRODUCTO',
                             fields=[FieldSpec(name='id', type=int, pk=True)]),
            ])

        assert 'Producto and PRODUCTO differ only in case' in (
            only_problem(caught))

    def test_subclassing_a_service_does_not_make_a_service(self):
        @service(name='catalogo', version='v1')
        class Catalogo:
            Producto = producto()

        class Derived(Catalogo):
            pass

        with pytest.raises(TypeError, match='is not a contract'):
            contract_of(Derived)

    def test_contract_of_something_undeclared_is_a_type_error(self):
        with pytest.raises(TypeError, match='is not a contract'):
            contract_of(object)


class TestTheSpecs:
    """The contract without the syntax. The diff and OpenAPI import build
    these directly, so they have to hold the same guarantees on their own."""

    def test_two_identical_declarations_produce_equal_specs(self):
        # What a contract diff will rest on: equality means "the same
        # contract", independently of which classes produced it.
        def declare():
            @service(name='catalogo', version='v1')
            class Catalogo:
                class Producto(Resource, operations=['get', 'list']):
                    id: int = Field(pk=True)
                    precio: Decimal = Field(filterable=['lt', 'gt'])
            return contract_of(Catalogo)

        first, second = declare(), declare()

        assert first == second
        assert hash(first) == hash(second)

    def test_one_lookup_of_difference_makes_them_unequal(self):
        assert (FieldSpec(name='precio', type=int, lookups=['lt'])
                != FieldSpec(name='precio', type=int, lookups=['lte']))

    def test_they_are_frozen(self):
        spec = FieldSpec(name='precio', type=int)

        with pytest.raises(dataclasses.FrozenInstanceError):
            spec.lookups = ('gt',)

    def test_one_built_by_hand_is_validated_like_a_declaration(self):
        with pytest.raises(ContractError) as caught:
            FieldSpec(name='precio', type=int, lookups=['like'])

        assert str(caught.value).startswith(
            "field 'precio' is not a valid contract:")

    def test_one_built_by_hand_is_normalised(self):
        spec = ResourceSpec(name='Producto',
                            fields=[FieldSpec(name='id', type=int, pk=True)],
                            operations={'list', 'delete'})

        assert isinstance(spec.fields, tuple)
        assert spec.operations == ('list', 'delete')

    def test_a_resource_spec_refuses_a_field_declared_twice(self):
        with pytest.raises(ContractError) as caught:
            ResourceSpec(name='Producto', fields=[
                FieldSpec(name='id', type=int, pk=True),
                FieldSpec(name='nombre', type=str),
                FieldSpec(name='nombre', type=str),
            ])

        assert "field 'nombre' is declared more than once" in (
            only_problem(caught))

    def test_a_resource_spec_takes_field_specs_only(self):
        with pytest.raises(ContractError) as caught:
            ResourceSpec(name='Producto', fields=[{'name': 'id'}])

        assert only_problem(caught) == 'fields must be a list of FieldSpec'

    def test_a_service_spec_refuses_a_resource_declared_twice(self):
        resource = contract_of(producto())

        with pytest.raises(ContractError) as caught:
            ServiceSpec(name='catalogo', version='v1',
                        resources=[resource, resource])

        assert 'Producto is declared more than once' in only_problem(caught)


class TestItIsPurePython:
    def test_the_contract_imports_and_works_with_django_unimportable(self):
        """The first piece of the framework-free core must stay one.

        Django is a dependency of the package, so "installed but unused" has
        to be proved by making it unimportable: any import of it, however
        indirect, fails the declaration below.
        """
        script = textwrap.dedent("""
            import sys
            sys.modules['django'] = None

            from decimal import Decimal
            from typing import Optional

            from remote_framework import (
                ContractError, Field, Resource, contract_of, service)

            @service(name='catalogo', version='v1')
            class Catalogo:
                class Producto(Resource):
                    id: int = Field(pk=True)
                    precio: Optional[Decimal] = Field(filterable=['lt'])

            assert contract_of(Catalogo).resource('Producto').pk.name == 'id'
            try:
                class Broken(Resource):
                    precio__lt: int
            except ContractError:
                pass
            else:
                raise SystemExit('an invalid resource was accepted')
            print('ok')
        """)

        result = subprocess.run([sys.executable, '-c', script],
                                capture_output=True, text=True)

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == 'ok'


class TestDeprecation:
    """Fields and versions on their way out."""

    def test_a_field_carries_why_and_what_instead(self):
        class Producto(Resource):
            id: int = Field(pk=True)
            coste: int = Field(deprecated='use precio_neto')

        assert contract_of(Producto).field('coste').deprecated == 'use precio_neto'

    @pytest.mark.parametrize('option, expected', [
        (Field(deprecated=True), 'deprecated takes the reason'),
        (Field(pk=True, deprecated='x'), 'cannot be deprecated'),
    ])
    def test_what_a_deprecation_cannot_be(self, option, expected):
        with pytest.raises(ContractError, match=expected):
            type('Producto', (Resource,), {
                '__annotations__': {'id': int, 'otro': int} if not option.pk
                else {'otro': int}, **({'id': Field(pk=True)} if not option.pk else {}),
                'otro': option})

    def test_a_version_can_be_deprecated_with_a_sunset(self):
        @service(name='tienda', version='v1', deprecated='use v2', sunset='2027-06-30')
        class Tienda:
            class Producto(Resource):
                id: int = Field(pk=True)

        assert (contract_of(Tienda).deprecated, contract_of(Tienda).sunset) == (
            'use v2', '2027-06-30')

    @pytest.mark.parametrize('options, expected', [
        ({'sunset': '2027-06-30'}, 'end of a deprecated version'),
        ({'deprecated': 'use v2', 'sunset': '30/06/2027'}, 'YYYY-MM-DD'),
    ])
    def test_a_sunset_needs_a_deprecation_and_a_date(self, options, expected):
        with pytest.raises(ContractError, match=expected):
            @service(name='tienda', version='v1', **options)
            class Tienda:
                class Producto(Resource):
                    id: int = Field(pk=True)


class TestCallers:
    """Who may call each operation (callers=), as the contract declares it."""

    def declare(self, resource_callers=None, operations=('list', 'get', 'create'),
                **action_options):
        @service(name='tienda', version='v1')
        class Tienda:
            class Pedido(Resource, operations=list(operations), callers=resource_callers):
                id: int = Field(pk=True)

                @action(**action_options)
                def cerrar(self) -> 'Pedido': ...  # noqa: F821 -- read by name
        return contract_of(Tienda).resource('Pedido')

    def test_by_default_anyone_the_door_admits_may_call(self):
        pedido = self.declare()

        assert pedido.callers is None
        assert pedido.callers_for('list') is None
        assert pedido.callers_for(pedido.action('cerrar')) is None

    def test_a_list_is_every_operation_and_every_action(self):
        pedido = self.declare(['backoffice', 'tienda'])

        assert {pedido.callers_for(op) for op in pedido.operations} == {
            frozenset({'backoffice', 'tienda'})}
        assert pedido.callers_for(pedido.action('cerrar')) == {'backoffice', 'tienda'}

    def test_an_action_of_its_own_narrows_the_resources_list(self):
        pedido = self.declare(['backoffice', 'tienda'], callers=['backoffice'])

        assert pedido.callers_for(pedido.action('cerrar')) == {'backoffice'}
        assert pedido.callers_for('get') == {'backoffice', 'tienda'}

    def test_a_mapping_says_it_per_operation(self):
        pedido = self.declare({'list': ['a', 'b'], 'get': ['a', 'b'], 'create': ['a'],
                               'actions': ['b']})

        assert pedido.callers_for('create') == {'a'} and pedido.callers_for('list') == {'a', 'b'}
        assert pedido.callers_for(pedido.action('cerrar')) == {'b'}

    def test_a_mapping_that_leaves_an_operation_out_is_refused(self):
        # Left out, it would be open, and nothing would say so.
        with pytest.raises(ContractError, match='not get: name it too'):
            self.declare({'list': ['a'], 'create': ['a'], 'actions': ['a']})

    def test_a_mapping_that_leaves_an_action_without_callers_is_refused(self):
        with pytest.raises(ContractError, match='not the action cerrar'):
            self.declare({'list': ['a'], 'get': ['a'], 'create': ['a']})

    def test_an_action_of_its_own_is_enough_under_a_mapping(self):
        pedido = self.declare({'list': ['a'], 'get': ['a'], 'create': ['a']}, callers=['b'])

        assert pedido.callers_for(pedido.action('cerrar')) == {'b'}

    @pytest.mark.parametrize('callers, problem', [
        ([], 'nobody could call it'),
        ('tienda', 'takes a list of identities'),
        (['tienda', ''], 'is not an identity'),
        (['tienda', 7], 'is not an identity'),
        ({'list': ['a'], 'get': ['a'], 'create': ['a'], 'delete': ['a'], 'actions': ['a']},
         "'delete', which is not one of its operations"),
    ])
    def test_what_cannot_name_a_caller_is_refused(self, callers, problem):
        with pytest.raises(ContractError, match=problem):
            self.declare(callers)

    def test_an_actions_callers_are_checked_as_the_resources(self):
        with pytest.raises(ContractError, match='nobody could call it'):
            self.declare(callers=[])

    def test_the_order_and_repeats_of_a_list_do_not_make_another_contract(self):
        assert self.declare(['b', 'a', 'a']) == self.declare(['a', 'b'])

    def test_a_spec_read_from_elsewhere_may_restrict_some_operations_only(self):
        # A document written by hand names what it restricts; the class
        # syntax is the strict one, because that is where omissions happen.
        spec = ResourceSpec(name='Pedido', fields=[FieldSpec(name='id', type=int, pk=True)],
                            operations=['list', 'get'], callers={'get': ['a']})

        assert spec.callers_for('get') == {'a'} and spec.callers_for('list') is None


def test_a_field_made_from_another_is_judged_by_its_own_options():
    # What a spec works out once is not carried over to a changed copy of it.
    plain = FieldSpec(name='x', type=int)
    assert not plain.constrained and not plain.stored_as_json and plain.message is None

    assert dataclasses.replace(plain, ge=1).constrained
    assert dataclasses.replace(plain, many=True).stored_as_json
    line = MessageSpec(name='Line', fields=[plain])
    assert dataclasses.replace(plain, type=line).message is line
    assert plain == FieldSpec(name='x', type=int) and hash(plain) == hash(
        FieldSpec(name='x', type=int))
