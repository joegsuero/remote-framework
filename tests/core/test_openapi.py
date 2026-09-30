"""A contract written as OpenAPI 3.1, and read back.

Three properties, in order of how badly their absence would hurt. The document
has to be valid, or no tool reads it; the reference validator decides, not a
hand-written check. It has to describe what actually travels: the parameters
the client sends and the shapes DRF emits, checked against the client's own
encoder and a real DRF serializer rather than restated. And it has to come out
the same, byte for byte, for the same contract, or a committed export produces
a diff on every run and nobody reads them any more.

Reading a document back has one property that matters above the rest: what
was exported comes back as the same contract, for every contract, not for the
three somebody thought of. The rest of the import is refusals, each naming
the place in the document and the rule it breaks.
"""
import copy
import datetime
import json
import random
import subprocess
import sys
import textwrap
import uuid
from decimal import Decimal
from typing import Optional

import jsonschema
import pytest
from openapi_spec_validator import validate
from rest_framework import serializers

from remote_framework.contract import (
    LOOKUPS_BY_TYPE,
    OPERATIONS,
    PK_TYPES,
    SCALAR_TYPES,
    Field,
    FieldSpec,
    Resource,
    ResourceSpec,
    ServiceSpec,
    contract_of,
    service,
)
from remote_framework.exceptions import ContractError
from remote_framework.openapi import (
    BINDING_VERSION,
    TYPE_SCHEMAS,
    collection_path,
    dumps,
    from_openapi,
    item_path,
    loads,
    to_openapi,
)
from remote_framework.querystring import encode_filters


def catalogo():
    """A service using every type, every capability and every operation."""
    @service(name='catalogo', version='v1')
    class Catalogo:
        class Producto(Resource, operations=['list', 'get', 'create', 'update',
                                             'delete']):
            id: int = Field(pk=True, filterable=['in'])
            nombre: str = Field(max_length=100, filterable=True, searchable=True,
                                orderable=True)
            precio: Decimal = Field(filterable=['lt', 'gt'], orderable=True)
            stock: Optional[int] = Field(filterable=['gt', 'isnull'])
            activo: bool = Field(filterable=True)
            ratio: float
            alta: datetime.datetime = Field(filterable=['gte'])
            caduca: Optional[datetime.date]
            lote: Optional[uuid.UUID]

        class Categoria(Resource):
            slug: str = Field(pk=True)

    return contract_of(Catalogo)


@pytest.fixture(scope='module')
def document():
    return to_openapi(catalogo())


def parameters(document, path='/v1/productos/'):
    return {p['name']: p for p in document['paths'][path]['get']['parameters']}


class TestItIsValidOpenAPI:
    def test_the_reference_validator_accepts_it(self, document):
        validate(document)

    def test_it_declares_openapi_3_1_and_the_binding_it_follows(self, document):
        assert document['openapi'] == '3.1.0'
        assert document['x-remote-binding'] == BINDING_VERSION
        assert document['info'] == {'title': 'catalogo', 'version': 'v1'}

    @pytest.mark.parametrize('operations', [
        ['list'], ['get'], ['create'], ['update'], ['delete'],
        ['create', 'delete'],
    ])
    def test_any_subset_of_operations_is_still_valid(self, operations):
        @service(name='tienda', version='v3')
        class Tienda:
            class Pedido(Resource, operations=operations):
                numero: str = Field(pk=True)

        validate(to_openapi(contract_of(Tienda)))

    def test_every_contract_type_has_a_form(self):
        # A type added to the contract without one here would fail at export,
        # in someone else's CI.
        assert set(TYPE_SCHEMAS) == set(SCALAR_TYPES)


class TestPaths:
    def test_the_version_comes_first_then_the_resource(self, document):
        assert list(document['paths']) == [
            '/v1/productos/', '/v1/productos/{id}/',
            '/v1/categorias/', '/v1/categorias/{slug}/']

    def test_the_path_is_the_one_remote_model_derives(self):
        # RemoteModel.get_remote_endpoint(): model_name + 's/'. A client that
        # never set remote_endpoint finds the served resource under
        # base_url + '/v1'.
        spec = catalogo()
        producto = spec.resource('Producto')

        assert collection_path(spec, producto) == '/v1/productos/'
        assert item_path(spec, producto) == '/v1/productos/{id}/'

    def test_the_item_is_addressed_by_the_primary_key(self, document):
        (parameter,) = document['paths']['/v1/categorias/{slug}/']['parameters']

        assert parameter == {'name': 'slug', 'in': 'path', 'required': True,
                             'schema': {'type': 'string'}}

    def test_each_operation_is_the_method_the_client_sends(self, document):
        collection = document['paths']['/v1/productos/']
        item = document['paths']['/v1/productos/{id}/']

        assert [m for m in collection if m != 'parameters'] == ['get', 'post']
        assert [m for m in item if m != 'parameters'] == [
            'get', 'put', 'patch', 'delete']
        assert collection['post']['responses']['201']
        assert item['delete']['responses']['204'] == {'description': 'Deleted.'}

    def test_a_read_only_resource_offers_no_writes(self, document):
        assert list(document['paths']['/v1/categorias/']) == ['get']
        assert [m for m in document['paths']['/v1/categorias/{slug}/']
                if m != 'parameters'] == ['get']
        assert 'Categoria.Write' not in document['components']['schemas']

    def test_operation_ids_are_unique(self, document):
        ids = [op['operationId'] for item in document['paths'].values()
               for method, op in item.items() if method != 'parameters']

        assert len(ids) == len(set(ids))
        assert 'Producto_partial_update' in ids


class TestSchemas:
    @pytest.mark.parametrize('name, expected', [
        ('id', {'type': 'integer', 'format': 'int64'}),
        ('nombre', {'type': 'string', 'maxLength': 100}),
        ('precio', {'type': 'string', 'format': 'decimal'}),
        ('stock', {'type': ['integer', 'null'], 'format': 'int64'}),
        ('activo', {'type': 'boolean'}),
        ('ratio', {'type': 'number', 'format': 'double'}),
        ('alta', {'type': 'string', 'format': 'date-time'}),
        ('caduca', {'type': ['string', 'null'], 'format': 'date'}),
        ('lote', {'type': ['string', 'null'], 'format': 'uuid'}),
    ])
    def test_each_field_has_its_type(self, document, name, expected):
        schema = document['components']['schemas']['Producto']

        assert schema['properties'][name] == expected

    def test_every_field_is_in_every_answer(self, document):
        schema = document['components']['schemas']['Producto']

        assert schema['required'] == list(schema['properties'])

    def test_an_answer_may_carry_fields_added_later(self, document):
        # additionalProperties: false would make adding a field -- the most
        # compatible change there is -- break every strict client.
        assert 'additionalProperties' not in (
            document['components']['schemas']['Producto'])

    def test_a_write_requires_nothing_the_contract_does_not_say(self, document):
        write = document['components']['schemas']['Producto.Write']

        assert 'required' not in write
        assert write['properties'] == (
            document['components']['schemas']['Producto']['properties'])

    def test_a_list_answers_a_page(self, document):
        page = document['components']['schemas']['Producto.Page']

        assert page['required'] == ['count', 'results']
        assert page['properties']['results']['items'] == {
            '$ref': '#/components/schemas/Producto'}

    def test_no_resource_name_can_collide_with_a_generated_schema(self):
        # A resource may well be called Error; the generated names carry a
        # dot, which a resource name cannot.
        @service(name='errores', version='v1')
        class Errores:
            class Error(Resource, operations=['get', 'create']):
                id: int = Field(pk=True)

        schemas = to_openapi(contract_of(Errores))['components']['schemas']

        assert list(schemas) == ['Error', 'Error.Page', 'Error.Write',
                                 'remote.Error', 'remote.ValidationError']


class TestTheListParameters:
    def test_pagination_is_always_there(self, document):
        params = parameters(document, '/v1/categorias/')

        assert list(params) == ['limit', 'offset']
        assert params['limit']['schema'] == {'type': 'integer', 'minimum': 0}

    def test_each_allowed_lookup_is_one_parameter_and_its_negation(
            self, document):
        names = [n for n in parameters(document)
                 if n.split('__')[-1] != 'in' and 'precio' in n]

        assert names == ['precio__gt', 'precio__lt',
                         'exclude__precio__gt', 'exclude__precio__lt']

    def test_equality_is_the_bare_field_name(self, document):
        params = parameters(document)

        assert 'nombre' in params and 'nombre__exact' not in params
        assert params['activo']['schema'] == {'type': 'boolean'}

    def test_a_field_with_no_lookups_has_no_parameters(self, document):
        assert not [n for n in parameters(document) if 'ratio' in n]

    def test_in_is_one_comma_separated_parameter(self, document):
        # Never a repeated key: the server keeps only the last of those.
        parameter = parameters(document)['id__in']

        assert (parameter['style'], parameter['explode']) == ('form', False)
        assert parameter['schema'] == {
            'type': 'array', 'minItems': 1,
            'items': {'type': 'integer', 'format': 'int64'}}

    def test_a_value_parameter_is_never_null(self, document):
        # Null is asked for with isnull, which is a boolean.
        params = parameters(document)

        assert params['stock__gt']['schema'] == {'type': 'integer',
                                                 'format': 'int64'}
        assert params['stock__isnull']['schema'] == {'type': 'boolean'}

    def test_ordering_offers_each_orderable_field_both_ways(self, document):
        ordering = parameters(document)['ordering']

        assert ordering['schema']['items']['enum'] == [
            'nombre', '-nombre', 'precio', '-precio']
        assert (ordering['style'], ordering['explode']) == ('form', False)

    def test_search_names_the_fields_it_covers(self, document):
        search = parameters(document)['search']

        assert search['x-remote-search-fields'] == ['nombre']


class TestTheClientSendsWhatTheDocumentDeclares:
    """The document against the client's own encoder, not against a copy of
    its rules: a rule that changed in one place and not the other fails here.
    """

    SAMPLES = {
        bool: True, int: 7, float: 1.5, Decimal: Decimal('9.99'), str: 'ana',
        datetime.date: datetime.date(2024, 1, 1),
        datetime.datetime: datetime.datetime(2024, 1, 1, 10, 0),
        uuid.UUID: uuid.UUID(int=1),
    }

    def filters_for(self, field, lookup):
        if lookup == 'isnull':
            return True
        sample = self.SAMPLES[field.type]
        return [sample, sample] if lookup == 'in' else sample

    def test_every_filter_the_client_can_send_is_a_declared_parameter(
            self, document):
        declared = parameters(document)
        producto = catalogo().resource('Producto')

        for field in producto.fields:
            for lookup in field.lookups:
                key = field.name if lookup == 'exact' else f'{field.name}__{lookup}'
                for prefix in ('', 'exclude__'):
                    sent = encode_filters({prefix + key: self.filters_for(
                        field, lookup)})

                    assert set(sent) <= set(declared), (field.name, lookup)

    def test_a_sequence_goes_out_as_form_serialisation_writes_it(self, document):
        # style=form, explode=false: one parameter, members joined by commas.
        assert encode_filters({'id__in': [1, 2, 3]}) == {'id__in': '1,2,3'}
        assert parameters(document)['id__in']['explode'] is False

    def test_equality_with_none_is_a_declared_isnull(self, document):
        assert set(encode_filters({'stock': None})) <= set(parameters(document))

    def test_the_lookup_table_admits_nothing_the_document_cannot_describe(self):
        from remote_framework.openapi import _LOOKUP_DESCRIPTIONS

        allowed = {lookup for lookups in LOOKUPS_BY_TYPE.values()
                   for lookup in lookups} | {'isnull'}
        assert allowed <= set(_LOOKUP_DESCRIPTIONS)


class TestTheDocumentDescribesWhatDRFEmits:
    """A record serialised by DRF, the server this binding was written for,
    has to validate against the schema the document gives it."""

    class ProductoSerializer(serializers.Serializer):
        id = serializers.IntegerField()
        nombre = serializers.CharField(max_length=100)
        precio = serializers.DecimalField(max_digits=10, decimal_places=2)
        stock = serializers.IntegerField(allow_null=True)
        activo = serializers.BooleanField()
        ratio = serializers.FloatField()
        alta = serializers.DateTimeField()
        caduca = serializers.DateField(allow_null=True)
        lote = serializers.UUIDField(allow_null=True)

    def validator(self, document):
        schemas = document['components']['schemas']
        return jsonschema.Draft202012Validator(schemas['Producto'])

    @pytest.mark.parametrize('stock, caduca, lote', [
        (3, datetime.date(2025, 1, 1), uuid.UUID(int=5)),
        (None, None, None),
    ])
    def test_a_serialised_record_is_valid(self, document, stock, caduca, lote):
        record = {
            'id': 1, 'nombre': 'Tornillo', 'precio': Decimal('9.99'),
            'stock': stock, 'activo': True, 'ratio': 0.5,
            'alta': datetime.datetime(2024, 1, 1, 10, 0,
                                      tzinfo=datetime.timezone.utc),
            'caduca': caduca, 'lote': lote,
        }
        payload = json.loads(json.dumps(self.ProductoSerializer(record).data))

        self.validator(document).validate(payload)

    def test_drf_sends_a_decimal_as_the_string_the_schema_says(self, document):
        field = serializers.DecimalField(max_digits=10, decimal_places=2)

        assert field.to_representation(Decimal('9.99')) == '9.99'
        assert document['components']['schemas']['Producto']['properties'][
            'precio']['type'] == 'string'


class TestItIsStable:
    def test_the_same_contract_gives_the_same_bytes(self):
        assert dumps(catalogo()) == dumps(catalogo())

    def test_order_follows_the_declaration(self, document):
        properties = document['components']['schemas']['Producto']['properties']

        assert list(properties) == ['id', 'nombre', 'precio', 'stock', 'activo',
                                    'ratio', 'alta', 'caduca', 'lote']

    def test_the_text_ends_in_one_newline(self):
        text = dumps(catalogo())

        assert text.endswith('}\n') and not text.endswith('\n\n')


def test_it_exports_with_django_unimportable():
    script = textwrap.dedent("""
        import sys
        sys.modules['django'] = None

        from remote_framework import Field, Resource, contract_of, service
        from remote_framework.openapi import dumps

        @service(name='catalogo', version='v1')
        class Catalogo:
            class Producto(Resource):
                id: int = Field(pk=True)

        assert '"/v1/productos/"' in dumps(contract_of(Catalogo))
        print('ok')
    """)

    result = subprocess.run([sys.executable, '-c', script],
                            capture_output=True, text=True)

    assert result.returncode == 0, result.stderr


# --- READING A DOCUMENT BACK --------------------------------------------------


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


def edited(change):
    """The catalogo document, changed by hand."""
    document = copy.deepcopy(to_openapi(catalogo()))
    change(document)
    return document


def listing(document):
    return document['paths']['/v1/productos/']['get']['parameters']


def parameter(document, name):
    return next(p for p in listing(document) if p['name'] == name)


def problems_importing(document):
    with pytest.raises(ContractError) as caught:
        from_openapi(document)
    return caught.value.problems


def the_problem(document):
    problems = problems_importing(document)
    assert len(problems) == 1, problems
    return problems[0]


class TestWhatWasExportedComesBack:
    def test_every_contract_comes_back_unchanged(self):
        # Not three contracts somebody thought of: three hundred drawn from
        # everything the contract admits. The seed is fixed, so a failure
        # names an attempt that can be replayed.
        rng = random.Random(20260930)
        for attempt in range(300):
            spec = random_service(rng)

            assert from_openapi(to_openapi(spec)) == spec, attempt

    def test_what_is_drawn_at_random_is_valid_openapi_too(self):
        rng = random.Random(1)
        for _ in range(20):
            validate(to_openapi(random_service(rng)))

    def test_through_json_text_as_well(self):
        assert loads(dumps(catalogo())) == catalogo()

    def test_a_resource_with_no_item_path_keeps_its_primary_key(self):
        # With neither get, update nor delete there is no /{pk}/ path; the
        # schema has to say which field is the identity.
        spec = ServiceSpec(name='eventos', version='v1', resources=[
            ResourceSpec(name='Evento', operations=['create'], fields=[
                FieldSpec(name='uid', type=uuid.UUID, pk=True),
                FieldSpec(name='cuando', type=datetime.datetime)])])

        assert from_openapi(to_openapi(spec)).resource('Evento').pk.name == 'uid'

    def test_prose_is_not_contract(self):
        def rewrite(document):
            document['info']['description'] = 'Written by a person.'
            document['tags'] = []
            for item in document['paths'].values():
                for operation in item.values():
                    if isinstance(operation, dict):
                        operation['summary'] = 'Something else.'
                        operation['operationId'] = 'renamed'
            for p in listing(document):
                p['description'] = 'Reworded.'

        assert from_openapi(edited(rewrite)) == catalogo()


class TestOnlyTheBindingIsRead:
    def test_a_document_not_written_under_it_is_refused_saying_why(self):
        problem = the_problem(edited(lambda d: d.pop('x-remote-binding')))

        assert 'no x-remote-binding' in problem
        assert 'a service the client cannot talk to' in problem

    def test_another_binding_is_refused(self):
        problem = the_problem(edited(lambda d: d.update({'x-remote-binding': 2})))

        assert 'written under binding 2' in problem

    def test_another_openapi_version_is_refused(self):
        assert "OpenAPI '3.0.3'" in the_problem(
            edited(lambda d: d.update({'openapi': '3.0.3'})))

    def test_something_that_is_not_a_document_is_refused(self):
        assert 'OpenAPI None' in the_problem([])

    def test_a_missing_version_is_the_only_problem_reported(self):
        # Every path is checked against the version; without one, each path
        # would look misplaced and the cause would be buried under them.
        problem = the_problem(edited(lambda d: d['info'].pop('version')))

        assert problem.startswith('info: the service has no version')


class TestEachRuleIsChecked:
    def test_a_path_somewhere_else_is_refused(self):
        def move(document):
            document['paths']['/api/productos/'] = document['paths'].pop(
                '/v1/productos/')

        assert the_problem(edited(move)).startswith(
            'path /api/productos/: not where binding 1 serves')

    def test_update_is_put_and_patch_together(self):
        def drop_patch(document):
            del document['paths']['/v1/productos/{id}/']['patch']

        assert 'update is both PUT and PATCH' in the_problem(edited(drop_patch))

    def test_an_operation_the_binding_does_not_serve_is_refused(self):
        def post_to_an_item(document):
            item = document['paths']['/v1/productos/{id}/']
            item['post'] = item['put']

        assert the_problem(edited(post_to_an_item)).startswith(
            'POST /v1/productos/{id}/: binding 1 serves no operation there')

    def test_in_as_repeated_keys_is_refused(self):
        # The server keeps the last of repeated keys; a client generated from
        # such a document would get the wrong rows.
        def explode(document):
            parameter(document, 'id__in')['explode'] = True
            parameter(document, 'exclude__id__in')['explode'] = True

        problems = problems_importing(edited(explode))

        assert len(problems) == 2
        assert all('one comma-separated parameter' in p for p in problems)

    def test_a_filter_without_its_exclude_twin_is_refused(self):
        def drop_twin(document):
            document['paths']['/v1/productos/']['get']['parameters'] = [
                p for p in listing(document) if p['name'] != 'exclude__precio__lt']

        assert the_problem(edited(drop_twin)).startswith(
            'Producto.precio: its filters and their exclude__ twins differ')

    @pytest.mark.parametrize('name', ['precio__like', 'nombre__exact',
                                      'coste', 'coste__gt'])
    def test_a_parameter_that_names_no_field_and_lookup_is_refused(self, name):
        def add(document):
            listing(document).append({'name': name, 'in': 'query',
                                      'schema': {'type': 'string'}})

        assert the_problem(edited(add)).endswith(
            'names no field and lookup of this resource')

    def test_an_ordering_one_way_only_is_refused(self):
        def one_way(document):
            parameter(document, 'ordering')['schema']['items']['enum'].remove(
                '-precio')

        assert 'precio can be ordered one way only' in the_problem(
            edited(one_way))

    def test_a_search_that_does_not_say_what_it_covers_is_refused(self):
        def unnamed(document):
            del parameter(document, 'search')['x-remote-search-fields']

        assert 'x-remote-search-fields has to list' in the_problem(
            edited(unnamed))

    def test_a_type_outside_the_contract_is_refused(self):
        def nest(document):
            document['components']['schemas']['Producto']['properties'][
                'ratio'] = {'type': 'object'}

        assert the_problem(edited(nest)).startswith(
            "schema Producto.ratio: type 'object' with format None")

    def test_the_primary_key_has_to_be_named(self):
        def forget(document):
            del document['components']['schemas']['Categoria'][
                'x-remote-primary-key']

        problems = problems_importing(edited(forget))

        assert any(p.startswith('schema Categoria: x-remote-primary-key')
                   for p in problems), problems

    def test_every_property_has_to_be_required(self):
        def loosen(document):
            document['components']['schemas']['Producto']['required'].remove(
                'ratio')

        assert 'every property has to be required' in the_problem(
            edited(loosen))

    def test_a_resource_no_path_serves_is_refused(self):
        def unserve(document):
            del document['paths']['/v1/categorias/']
            del document['paths']['/v1/categorias/{slug}/']

        assert the_problem(edited(unserve)).startswith(
            'schema Categoria: no path serves it')

    def test_the_contracts_own_rules_still_apply(self):
        def lengthen(document):
            document['components']['schemas']['Producto']['properties'][
                'precio']['maxLength'] = 10

        assert the_problem(edited(lengthen)) == (
            'schema Producto: precio: max_length only applies to str, '
            'not Decimal')

    def test_every_problem_is_reported_at_once(self):
        def break_three_things(document):
            parameter(document, 'ordering')['schema']['items']['enum'].remove(
                '-precio')
            del parameter(document, 'search')['x-remote-search-fields']
            del document['paths']['/v1/productos/{id}/']['patch']

        assert len(problems_importing(edited(break_three_things))) == 3

