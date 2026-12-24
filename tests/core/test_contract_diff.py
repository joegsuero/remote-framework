"""What a change to a contract breaks, for a client built against the old one.

The verdicts are the product here: a diff that calls a breaking change
compatible lets it through CI, and one that calls a compatible change breaking
teaches everyone to bump the version for nothing, after which the version
means nothing. So each rule is pinned on its own, and the ones that depend on
whether the resource accepts writes are pinned both ways.
"""
import dataclasses
import random
import uuid
from decimal import Decimal

import pytest

from remote_framework.contract import (
    ActionSpec,
    FieldSpec,
    MessageSpec,
    ResourceSpec,
    ServiceSpec,
)
from remote_framework.contract_diff import BREAKING, COMPATIBLE, diff
from tests.contracts import random_service

READ_ONLY = ('list', 'get')
WRITABLE = ('list', 'get', 'create', 'update')


def field(name, field_type=int, **options):
    return FieldSpec(name=name, type=field_type, **options)


def producto(*fields, operations=READ_ONLY, pk=None):
    return ResourceSpec(name='Producto', operations=operations,
                        fields=(pk or field('id', pk=True),) + fields)


def catalogo(*resources, version='v1'):
    return ServiceSpec(name='catalogo', version=version, resources=resources)


def verdicts(old, new):
    """(kind, where, the part of the sentence before the colon) per change."""
    return [(c.kind, c.where, c.what.split(':')[0])
            for c in diff(old, new).changes]


def only_verdict(old, new):
    (verdict,) = verdicts(old, new)
    return verdict


class TestWhatBreaks:
    def test_removing_a_resource(self):
        old = catalogo(producto(), ResourceSpec(
            name='Categoria', fields=[field('slug', str, pk=True)]))

        assert only_verdict(old, catalogo(producto())) == (
            BREAKING, 'Categoria', 'was removed')

    def test_removing_an_operation(self):
        old = catalogo(producto(operations=('list', 'get', 'delete')))

        assert only_verdict(old, catalogo(producto())) == (
            BREAKING, 'Producto', 'no longer allows delete')

    def test_removing_a_field(self):
        old = catalogo(producto(field('coste', Decimal)))

        assert only_verdict(old, catalogo(producto())) == (
            BREAKING, 'Producto.coste', 'was removed')

    def test_changing_a_type_and_nothing_else_is_said_about_the_field(self):
        # Lookups and lengths compared across types would only add noise to
        # the one thing the reader needs: the type changed.
        old = catalogo(producto(field('precio', float, lookups=['lt'],
                                      orderable=True)))
        new = catalogo(producto(field('precio', Decimal, lookups=['gt'])))

        assert only_verdict(old, new) == (
            BREAKING, 'Producto.precio', 'changed from float to Decimal')

    def test_letting_a_field_be_null(self):
        old = catalogo(producto(field('stock')))
        new = catalogo(producto(field('stock', nullable=True)))

        assert only_verdict(old, new) == (
            BREAKING, 'Producto.stock', 'can now be null')

    def test_identifying_records_by_another_field(self):
        old = catalogo(ResourceSpec(name='Producto', fields=[
            field('id', pk=True), field('sku', str)]))
        new = catalogo(ResourceSpec(name='Producto', fields=[
            field('id'), field('sku', str, pk=True)]))

        assert only_verdict(old, new) == (
            BREAKING, 'Producto', 'is identified by sku instead of id')

    def test_removing_a_lookup(self):
        old = catalogo(producto(field('precio', lookups=['lt', 'gt'])))
        new = catalogo(producto(field('precio', lookups=['gt'])))

        assert only_verdict(old, new) == (
            BREAKING, 'Producto.precio', 'can no longer be filtered with lt')

    def test_no_longer_searching_a_field(self):
        old = catalogo(producto(field('nombre', str, searchable=True)))
        new = catalogo(producto(field('nombre', str)))

        assert only_verdict(old, new) == (
            BREAKING, 'Producto.nombre', 'is no longer searched')

    def test_no_longer_ordering_by_a_field(self):
        old = catalogo(producto(field('precio', orderable=True)))
        new = catalogo(producto(field('precio')))

        assert only_verdict(old, new) == (
            BREAKING, 'Producto.precio', 'can no longer be ordered by')

    @pytest.mark.parametrize('before, after', [(100, 50), (None, 50)])
    def test_a_shorter_max_length_on_a_resource_that_accepts_writes(
            self, before, after):
        old = catalogo(producto(field('nombre', str, max_length=before),
                                operations=WRITABLE))
        new = catalogo(producto(field('nombre', str, max_length=after),
                                operations=WRITABLE))

        kind, where, what = only_verdict(old, new)
        assert (kind, where) == (BREAKING, 'Producto.nombre')
        assert what.startswith('accepts at most 50 characters instead of')

    def test_refusing_null_on_a_resource_that_accepts_writes(self):
        old = catalogo(producto(field('stock', nullable=True),
                                operations=WRITABLE))
        new = catalogo(producto(field('stock'), operations=WRITABLE))

        # Two consequences, both breaking: writing null is refused, and with
        # no default, so is omitting the field from a create.
        assert verdicts(old, new) == [
            (BREAKING, 'Producto.stock', 'can no longer be null'),
            (BREAKING, 'Producto.stock', 'is required on create now')]


class TestWhatDoesNot:
    def test_the_same_contract_has_no_changes(self):
        spec = catalogo(producto(field('precio', Decimal, lookups=['lt'])))

        assert diff(spec, spec).changes == ()

    @pytest.mark.parametrize('old, new, expected', [
        (catalogo(producto()),
         catalogo(producto(), ResourceSpec(name='Categoria', fields=[
             field('slug', str, pk=True)])),
         (COMPATIBLE, 'Categoria', 'was added')),
        (catalogo(producto()),
         catalogo(producto(operations=('list', 'get', 'delete'))),
         (COMPATIBLE, 'Producto', 'now allows delete')),
        (catalogo(producto()),
         catalogo(producto(field('lote', uuid.UUID))),
         (COMPATIBLE, 'Producto.lote', 'was added')),
        (catalogo(producto(field('precio'))),
         catalogo(producto(field('precio', lookups=['lt']))),
         (COMPATIBLE, 'Producto.precio', 'can now be filtered with lt')),
        (catalogo(producto(field('nombre', str))),
         catalogo(producto(field('nombre', str, searchable=True))),
         (COMPATIBLE, 'Producto.nombre', 'is searched now')),
        (catalogo(producto(field('precio'))),
         catalogo(producto(field('precio', orderable=True))),
         (COMPATIBLE, 'Producto.precio', 'can be ordered by now')),
    ], ids=['resource', 'operation', 'field', 'lookup', 'search', 'ordering'])
    def test_adding_anything(self, old, new, expected):
        assert only_verdict(old, new) == expected

    @pytest.mark.parametrize('before, after', [(50, 100), (50, None)])
    def test_a_longer_max_length(self, before, after):
        old = catalogo(producto(field('nombre', str, max_length=before),
                                operations=WRITABLE))
        new = catalogo(producto(field('nombre', str, max_length=after),
                                operations=WRITABLE))

        assert only_verdict(old, new)[0] == COMPATIBLE

    def test_tightening_a_resource_nobody_writes_to(self):
        # A shorter limit or a refused null only matters to a writer; on a
        # read-only resource the answers just became narrower.
        old = catalogo(producto(field('nombre', str, max_length=100),
                                field('stock', nullable=True)))
        new = catalogo(producto(field('nombre', str, max_length=50),
                                field('stock')))

        assert [kind for kind, _, _ in verdicts(old, new)] == [
            COMPATIBLE, COMPATIBLE]

    def test_reordering_fields_is_not_a_change(self):
        old = catalogo(producto(field('a'), field('b')))
        new = catalogo(producto(field('b'), field('a')))

        assert diff(old, new).changes == ()


class TestWhatAWriteMeans:
    """Required, read-only and defaults, on a resource that accepts writes."""

    def test_a_field_a_create_now_requires_breaks(self):
        old = catalogo(producto(field('stock', default=0), operations=WRITABLE))
        new = catalogo(producto(field('stock'), operations=WRITABLE))

        assert (BREAKING, 'Producto.stock', 'is required on create now') in \
            verdicts(old, new)

    def test_adding_a_required_field_breaks_a_create(self):
        old = catalogo(producto(operations=WRITABLE))
        new = catalogo(producto(field('stock'), operations=WRITABLE))

        assert only_verdict(old, new) == (
            BREAKING, 'Producto.stock', 'was added as required on create')

    def test_adding_a_required_field_without_create_is_compatible(self):
        old = catalogo(producto(operations=('get', 'update')))
        new = catalogo(producto(field('stock'), operations=('get', 'update')))

        assert only_verdict(old, new) == (COMPATIBLE, 'Producto.stock', 'was added')

    def test_a_writable_field_turned_read_only_breaks(self):
        old = catalogo(producto(field('stock'), operations=WRITABLE))
        new = catalogo(producto(field('stock', read_only=True), operations=WRITABLE))

        assert (BREAKING, 'Producto.stock', 'is read-only now') in verdicts(old, new)

    def test_removing_a_default_breaks(self):
        old = catalogo(producto(field('notas', str, nullable=True, default='-'),
                                operations=WRITABLE))
        new = catalogo(producto(field('notas', str, nullable=True),
                                operations=WRITABLE))

        assert only_verdict(old, new) == (
            BREAKING, 'Producto.notas', 'has no default now')

    def test_changing_a_default_breaks(self):
        old = catalogo(producto(field('stock', default=0), operations=WRITABLE))
        new = catalogo(producto(field('stock', default=1), operations=WRITABLE))

        assert only_verdict(old, new)[0] == BREAKING

    def test_adding_a_default_and_dropping_required_is_compatible(self):
        old = catalogo(producto(field('stock'), operations=WRITABLE))
        new = catalogo(producto(field('stock', default=0), operations=WRITABLE))

        assert {kind for kind, _, _ in verdicts(old, new)} == {COMPATIBLE}

    def test_read_only_to_writable_is_compatible(self):
        old = catalogo(producto(field('notas', str, nullable=True, read_only=True),
                                operations=WRITABLE))
        new = catalogo(producto(field('notas', str, nullable=True),
                                operations=WRITABLE))

        assert only_verdict(old, new) == (COMPATIBLE, 'Producto.notas',
                                          'can be written now')

    def test_on_a_read_only_resource_write_semantics_change_nothing(self):
        old = catalogo(producto(field('stock')))
        new = catalogo(producto(field('stock', read_only=True)))

        assert verdicts(old, new) == []


class TestEnumerationsAndLists:
    def test_losing_a_choice_breaks_and_gaining_one_does_not(self):
        old = catalogo(producto(field('estado', str, choices=('a', 'b'))))
        new = catalogo(producto(field('estado', str, choices=('a', 'c'))))

        assert verdicts(old, new) == [
            (BREAKING, 'Producto.estado', "can no longer be 'b'"),
            (COMPATIBLE, 'Producto.estado', "can also be 'c' now")]

    def test_limiting_a_free_field_to_choices_breaks(self):
        old = catalogo(producto(field('estado', str)))
        new = catalogo(producto(field('estado', str, choices=('a',))))

        assert only_verdict(old, new)[0] == BREAKING

    def test_turning_a_value_into_a_list_breaks(self):
        old = catalogo(producto(field('tags', str)))
        new = catalogo(producto(field('tags', str, many=True)))

        assert only_verdict(old, new) == (BREAKING, 'Producto.tags', 'is a list now')


class TestReferences:
    @staticmethod
    def tienda(ref):
        return catalogo(
            ResourceSpec(name='Categoria', fields=[field('id', pk=True)]),
            ResourceSpec(name='Marca', fields=[field('id', pk=True)]),
            producto(field('origen', ref=ref)))

    def test_pointing_at_another_resource_breaks(self):
        assert only_verdict(self.tienda('Categoria'), self.tienda('Marca')) == (
            BREAKING, 'Producto.origen', 'refers to Marca instead of Categoria')

    def test_declaring_a_plain_key_a_reference_is_compatible(self):
        assert only_verdict(self.tienda(None), self.tienda('Marca'))[0] == COMPATIBLE


class TestActions:
    @staticmethod
    def with_action(**options):
        from remote_framework.contract import ActionSpec
        options.setdefault('name', 'cerrar')
        return catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)],
                                     actions=[ActionSpec(**options)]))

    def test_removing_an_action_breaks(self):
        old = self.with_action()
        new = catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)]))

        assert only_verdict(old, new) == (BREAKING, 'Producto.cerrar()', 'was removed')

    def test_an_action_that_stops_being_idempotent_breaks(self):
        assert only_verdict(self.with_action(idempotent=True),
                            self.with_action(idempotent=False))[0] == BREAKING

    def test_a_new_required_parameter_breaks_and_an_optional_one_does_not(self):
        old = self.with_action()
        required = self.with_action(params=[field('motivo', str)])
        optional = self.with_action(params=[field('motivo', str, default='-')])

        assert only_verdict(old, required)[0] == BREAKING
        assert only_verdict(old, optional)[0] == COMPATIBLE


class TestValueConstraints:
    """Tightening what a write accepts breaks it; the rest is compatible."""

    @staticmethod
    def change(old, new, field_type=int, operations=WRITABLE, **common):
        return only_verdict(
            catalogo(producto(field('cantidad', field_type, **common, **old),
                              operations=operations)),
            catalogo(producto(field('cantidad', field_type, **common, **new),
                              operations=operations)))

    @pytest.mark.parametrize('old, new, said', [
        ({}, {'ge': 0}, 'must be at least 0 now (was no minimum)'),
        ({'ge': 0}, {'ge': 1}, 'must be at least 1 now (was at least 0)'),
        ({'le': 9}, {'lt': 9}, 'must be at most 8 now (was at most 9)'),
        ({}, {'lt': 100}, 'must be at most 99 now (was no maximum)'),
    ])
    def test_a_tighter_bound_on_a_writable_field_breaks(self, old, new, said):
        assert self.change(old, new) == (BREAKING, 'Producto.cantidad', said)

    def test_an_exclusive_bound_on_a_real_number_is_tighter_at_the_same_value(self):
        assert self.change({'ge': 0}, {'gt': 0}, float) == (
            BREAKING, 'Producto.cantidad', 'must be more than 0 now (was at least 0)')
        assert self.change({'gt': 0}, {'ge': 0}, float)[0] == COMPATIBLE

    def test_the_same_integers_said_another_way_is_no_change(self):
        assert verdicts(catalogo(producto(field('cantidad', ge=1), operations=WRITABLE)),
                        catalogo(producto(field('cantidad', gt=0), operations=WRITABLE))) == []

    @pytest.mark.parametrize('old, new', [({'ge': 1}, {'ge': 0}), ({'le': 5}, {}),
                                          ({'ge': 0}, {})])
    def test_a_looser_bound_is_compatible(self, old, new):
        assert self.change(old, new)[0] == COMPATIBLE

    def test_a_tighter_bound_on_a_field_nobody_writes_is_compatible(self):
        assert self.change({}, {'ge': 0}, operations=READ_ONLY)[0] == COMPATIBLE
        assert self.change({}, {'ge': 0}, read_only=True)[0] == COMPATIBLE

    def test_a_longer_minimum_length_breaks_a_write(self):
        assert self.change({}, {'min_length': 2}, str) == (
            BREAKING, 'Producto.cantidad', 'accepts at least 2 characters instead of 1')
        assert self.change({'min_length': 2}, {}, str)[0] == COMPATIBLE

    def test_a_new_or_changed_pattern_breaks_a_write_and_dropping_one_does_not(self):
        # Whether one expression accepts less than another is not decided:
        # any new one may refuse what was valid.
        assert self.change({}, {'pattern': '^a'}, str)[0] == BREAKING
        assert self.change({'pattern': '^a'}, {'pattern': '^b'}, str)[0] == BREAKING
        assert self.change({'pattern': '^a'}, {}, str)[0] == COMPATIBLE
        assert self.change({}, {'pattern': '^a'}, str, operations=READ_ONLY)[0] == COMPATIBLE

    def test_an_initial_value_changing_is_reported_and_breaks_nothing(self):
        assert self.change({'initial': 0}, {'initial': 1}, read_only=True) == (
            COMPATIBLE, 'Producto.cantidad', 'has another initial value')
        assert self.change({}, {'initial': 0}, read_only=True)[0] == COMPATIBLE

    def test_a_parameter_is_always_written(self):
        from remote_framework.contract import ActionSpec

        def with_param(**options):
            return catalogo(ResourceSpec(
                name='Producto', fields=[field('id', pk=True)],
                actions=[ActionSpec(name='reservar',
                                    params=[field('cantidad', **options)])]))

        assert only_verdict(with_param(), with_param(ge=1)) == (
            BREAKING, 'Producto.reservar() cantidad',
            'must be at least 1 now (was no minimum)')
        assert only_verdict(with_param(ge=1), with_param())[0] == COMPATIBLE
        assert only_verdict(with_param(field_type=str, max_length=9),
                            with_param(field_type=str, max_length=5))[0] == BREAKING


class TestMessages:
    """A message is compared field by field, where it is used."""

    @staticmethod
    def direccion(*extra, name='Direccion', **calle):
        return MessageSpec(name=name, fields=[field('calle', str, **calle), *extra])

    def change(self, old, new, operations=WRITABLE, **options):
        return verdicts(catalogo(producto(field('envio', old, **options), operations=operations)),
                        catalogo(producto(field('envio', new, **options), operations=operations)))

    def test_the_same_message_is_no_change(self):
        assert self.change(self.direccion(), self.direccion()) == []

    def test_a_required_field_added_to_a_written_one_breaks(self):
        assert self.change(self.direccion(), self.direccion(field('cp', str))) == [
            (BREAKING, 'Producto.envio.cp', 'was added as required')]

    def test_an_optional_one_or_one_nobody_writes_does_not(self):
        optional = self.direccion(field('cp', str, nullable=True))
        assert self.change(self.direccion(), optional) == [
            (COMPATIBLE, 'Producto.envio.cp', 'was added')]
        assert self.change(self.direccion(), self.direccion(field('cp', str)),
                           operations=READ_ONLY)[0][0] == COMPATIBLE

    def test_removing_a_field_of_it_breaks_and_names_the_missing_deprecation(self):
        old = catalogo(producto(field('envio', self.direccion(field('cp', str)))))
        new = catalogo(producto(field('envio', self.direccion())))
        report = diff(old, new)
        assert [c.where for c in report.breaking] == ['Producto.envio.cp']
        assert report.changes[0].unannounced

    def test_a_field_inside_follows_every_rule_a_field_does(self):
        assert self.change(self.direccion(), self.direccion(max_length=5)) == [
            (BREAKING, 'Producto.envio.calle',
             'accepts at most 5 characters instead of any length')]
        assert self.change(self.direccion(field('cp', str, default='0')),
                           self.direccion(field('cp', str, default='1')))[0][0] == BREAKING

    def test_renaming_it_is_compatible_since_no_wire_carries_the_name(self):
        assert self.change(self.direccion(), self.direccion(name='Domicilio')) == [
            (COMPATIBLE, 'Producto.envio',
             'holds Domicilio instead of Direccion, with the same rules for every '
             'field below')]

    def test_a_message_and_a_scalar_are_different_types(self):
        assert self.change(self.direccion(), str)[0] == (
            BREAKING, 'Producto.envio', 'changed from Direccion to str')

    def test_an_answer_is_read_and_never_written(self):
        def answering(message):
            return catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)],
                                         actions=[ActionSpec(name='cotizar',
                                                             returns=message)]))
        assert verdicts(answering(self.direccion()),
                        answering(self.direccion(field('cp', str)))) == [
            (COMPATIBLE, 'Producto.cotizar() answer.cp', 'was added')]
        assert verdicts(answering(self.direccion()), answering('record'))[0][0] == BREAKING

    def test_a_parameter_holding_one_is_always_written(self):
        def taking(message):
            return catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)],
                                         actions=[ActionSpec(name='enviar', params=[
                                             field('destino', message)])]))
        assert verdicts(taking(self.direccion()), taking(self.direccion(field('cp', str)))) == [
            (BREAKING, 'Producto.enviar() destino.cp', 'was added as required')]


class TestPages:
    def test_a_lower_ceiling_breaks(self):
        old = catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)],
                                    max_page_size=1000))
        new = catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)],
                                    max_page_size=500))

        assert only_verdict(old, new) == (
            BREAKING, 'Producto', 'pages hold at most 500 records instead of 1000')

    def test_a_different_default_page_is_compatible(self):
        old = catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)]))
        new = catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)],
                                    page_size=20))

        assert only_verdict(old, new)[0] == COMPATIBLE


class TestBatches:
    @pytest.mark.parametrize('before, after, kind, said', [
        (None, 500, COMPATIBLE, 'takes up to 500 records'),
        (100, 500, COMPATIBLE, 'takes up to 500 records'),
        (500, 100, BREAKING, 'takes at most 100 records in one write instead of 500'),
        (500, None, BREAKING, 'takes no batch now')])
    def test_taking_fewer_breaks_and_more_does_not(self, before, after, kind, said):
        def taking(batch):
            return catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)],
                                         operations=['create'], batch=batch))
        found, _, what = only_verdict(taking(before), taking(after))
        assert found == kind and said in what

    @pytest.mark.parametrize('before, after, kind', [
        (None, 50, COMPATIBLE), (50, 20, BREAKING), (50, None, BREAKING)])
    def test_those_of_an_action_too(self, before, after, kind):
        def taking(batch):
            return catalogo(ResourceSpec(
                name='Producto', fields=[field('id', pk=True)], operations=['get'],
                actions=[ActionSpec(name='vender', params=[field('n')], batch=batch)]))
        found, where, _ = only_verdict(taking(before), taking(after))
        assert (found, where) == (kind, 'Producto.vender()')


class TestTheCache:
    @pytest.mark.parametrize('before, after, said', [
        (None, 60, 'may be up to 60 s old'), (60, 300, 'may be up to 300 s old'),
        (60, None, 'is asked on every read')])
    def test_it_is_said_and_breaks_nobody(self, before, after, said):
        def good_for(cache):
            return catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)],
                                         operations=['get'], cache=cache))
        found, _, what = only_verdict(good_for(before), good_for(after))
        assert found == COMPATIBLE and said in what


class TestVersions:
    breaking_pair = (catalogo(producto(field('coste'))), catalogo(producto()))

    def test_a_breaking_change_within_a_version_fails(self):
        assert diff(*self.breaking_pair).fails

    def test_the_same_change_in_a_new_version_does_not_fail(self):
        # Changing a type, here, rather than removing a field: removals have
        # their own rule, below.
        old = catalogo(producto(field('coste')))
        new = catalogo(producto(field('coste', str)), version='v2')
        result = diff(old, new)

        assert result.breaking and result.new_version and not result.fails

    def test_removing_a_deprecated_field_in_a_new_version_does_not_fail(self):
        old = catalogo(producto(field('coste', deprecated='use precio_neto')))
        result = diff(old, catalogo(producto(), version='v2'))

        assert result.breaking and not result.fails

    def test_removing_a_field_nobody_deprecated_fails_even_in_a_new_version(self):
        # The clients of v1 were never told; deprecating it in a
        # version they run is what tells them.
        old, new = self.breaking_pair
        result = diff(old, catalogo(*new.resources, version='v2'))

        assert result.fails
        assert 'never deprecated' in result.changes[0].what

    def test_deprecating_a_field_is_compatible(self):
        old = catalogo(producto(field('coste')))
        new = catalogo(producto(field('coste', deprecated='use precio_neto')))

        assert only_verdict(old, new) == (COMPATIBLE, 'Producto.coste',
                                          'is deprecated now')

    def test_a_compatible_change_never_fails(self):
        assert not diff(catalogo(producto()),
                        catalogo(producto(field('lote')))).fails

    def test_two_different_services_cannot_be_compared(self):
        other = ServiceSpec(name='tienda', version='v1',
                            resources=[producto()])

        with pytest.raises(ValueError, match='different services'):
            diff(catalogo(producto()), other)

    def test_the_new_side_cannot_be_the_older_one(self):
        with pytest.raises(ValueError, match='old first'):
            diff(catalogo(producto(), version='v3'),
                 catalogo(producto(), version='v2'))

    def test_as_dict_says_everything_a_ci_step_needs(self):
        result = diff(*self.breaking_pair).as_dict()

        assert result == {
            'service': 'catalogo', 'old_version': 'v1', 'new_version': 'v1',
            'fails': True,
            'changes': [{'kind': BREAKING, 'where': 'Producto.coste',
                         'what': result['changes'][0]['what']}],
        }


class TestAsAProperty:
    """Over contracts drawn at random, not only the ones above."""

    def test_nothing_changes_between_a_contract_and_itself(self):
        rng = random.Random(7)
        for attempt in range(100):
            spec = random_service(rng)

            assert diff(spec, spec).changes == (), attempt

    def test_removing_any_field_breaks_and_adding_it_back_does_not(self):
        rng = random.Random(8)
        for attempt in range(100):
            spec = random_service(rng)
            resource = spec.resources[0]
            dropped = next((f for f in resource.fields if not f.pk), None)
            if dropped is None:
                continue
            smaller = ServiceSpec(
                name=spec.name, version=spec.version,
                # Everything else kept: actions, page sizes, callers.
                resources=[dataclasses.replace(
                    resource, fields=[f for f in resource.fields if f is not dropped])]
                + list(spec.resources[1:]))

            assert diff(spec, smaller).fails, attempt
            # Adding a field breaks only a create that now has to carry it.
            required_on_create = (dropped.required
                                  and 'create' in resource.operations)
            assert diff(smaller, spec).fails is required_on_create, attempt


class TestCallers:
    """Narrowing who may call refuses a caller that worked; widening refuses nobody."""

    @staticmethod
    def restricted(callers):
        return catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)],
                                     operations=READ_ONLY,
                                     callers=None if callers is None
                                     else {'get': callers}))

    @staticmethod
    def action(callers):
        from remote_framework.contract import ActionSpec
        return catalogo(ResourceSpec(name='Producto', fields=[field('id', pk=True)],
                                     actions=[ActionSpec(name='cerrar', callers=callers)]))

    def test_restricting_an_open_operation_breaks(self):
        assert only_verdict(self.restricted(None), self.restricted(['tienda'])) == (
            BREAKING, 'Producto get', 'is only for tienda now')

    def test_dropping_a_caller_breaks(self):
        assert only_verdict(self.restricted(['a', 'b']), self.restricted(['a'])) == (
            BREAKING, 'Producto get', 'no longer allows b')

    def test_adding_a_caller_or_opening_it_does_not(self):
        assert only_verdict(self.restricted(['a']), self.restricted(['a', 'b']))[0] == COMPATIBLE
        assert only_verdict(self.restricted(['a']), self.restricted(None))[0] == COMPATIBLE

    def test_swapping_one_caller_for_another_is_both(self):
        assert sorted(v[0] for v in verdicts(self.restricted(['a']),
                                             self.restricted(['b']))) == [BREAKING, COMPATIBLE]

    def test_an_actions_callers_are_compared_as_an_operations(self):
        assert only_verdict(self.action(['a', 'b']), self.action(['b'])) == (
            BREAKING, 'Producto.cerrar()', 'no longer allows a')
        assert only_verdict(self.action(['b']), self.action(None))[0] == COMPATIBLE
