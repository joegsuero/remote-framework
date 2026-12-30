"""The server generated from a contract, over a real table, through Django.

Requests go through the URL resolver, DRF and the ORM as they would in
production; only the socket is missing. What is checked, in order of how much
a mistake would cost: that it serves what the contract says and nothing else
(operations, fields, filters), that a record breaking the contract is never
sent, and that a configuration it could not honour refuses to start.
"""
import datetime
import types
import uuid
from decimal import Decimal
from typing import Optional

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, connection
from django.urls import include, path

from remote_framework import Field, Resource, action, service
from remote_framework.binding.rest import item_url
from remote_framework.server import serve
from tests.serverapp.models import Categoria, Part, Producto, current_owner

EVERYTHING = ['list', 'get', 'create', 'update', 'delete']
COLLECTION = '/api/v1/productos/'


def catalogo(operations=EVERYTHING):
    @service(name='catalogo', version='v1')
    class Catalogo:
        class Producto(Resource, operations=operations):
            id: int = Field(pk=True, filterable=['in'])
            sku: str = Field(max_length=20, filterable=True)
            nombre: str = Field(max_length=100, filterable=['icontains'],
                                searchable=True, orderable=True)
            precio: Decimal = Field(filterable=['lt', 'gt'], orderable=True)
            stock: int | None = Field(filterable=['gt', 'isnull'])
            activo: bool = Field(filterable=True)
            ratio: float
            alta: datetime.datetime = Field(filterable=['gte'])
            caduca: datetime.date | None
            lote: uuid.UUID | None

    return Catalogo


def moment(days):
    return (datetime.datetime(2024, 1, 1, 10, 0, tzinfo=datetime.timezone.utc)
            + datetime.timedelta(days=days))


@pytest.fixture
def mount(settings, db, client):
    """Serve a contract at /api/ and hand back the test client."""
    settings.USE_TZ = True

    def serving(contract=None, **querysets):
        urls = types.ModuleType('served_urls')
        urls.urlpatterns = [path('api/', include(serve(
            contract or catalogo(),
            **(querysets or {'Producto': Producto.objects.all()}))))]
        settings.ROOT_URLCONF = urls
        return client

    return serving


@pytest.fixture
def rows(mount):
    return [
        Producto.objects.create(
            sku='A-1', nombre='Tornillo', precio=Decimal('9.99'), stock=10,
            activo=True, ratio=0.5, alta=moment(0)),
        Producto.objects.create(
            # Fifteen significant digits: SQLite keeps a DecimalField as a
            # REAL, and would round a longer one before the server saw it.
            sku='A-2', nombre='Tuerca', precio=Decimal('12345.1234567891'),
            stock=None, activo=False, ratio=1.0, alta=moment(1),
            caduca=datetime.date(2025, 1, 1), lote=uuid.UUID(int=5)),
        Producto.objects.create(
            sku='B-1', nombre='Arandela grande', precio=Decimal('0.5'),
            stock=0, activo=True, ratio=2.0, alta=moment(2)),
    ]


def skus(response):
    assert response.status_code == 200, response.content
    return [record['sku'] for record in response.json()['results']]


def item(record):
    return f'{COLLECTION}{record.pk}/'


class TestItServesTheContract:
    def test_list_is_a_page_even_without_a_limit(self, mount, rows):
        body = mount().get(COLLECTION).json()

        assert (body['count'], body['next'], body['previous']) == (3, None, None)
        assert [r['sku'] for r in body['results']] == ['A-1', 'A-2', 'B-1']

    def test_a_limit_pages_and_zero_counts(self, mount, rows):
        client = mount()

        page = client.get(COLLECTION, {'limit': 2}).json()
        count = client.get(COLLECTION, {'limit': 0}).json()

        assert [r['sku'] for r in page['results']] == ['A-1', 'A-2']
        assert count == {'count': 3, 'next': None, 'next_cursor': None, 'previous': None,
                         'results': []}
        assert page['next'] == (f'http://testserver{COLLECTION}?cursor={page["next_cursor"]}'
                                '&limit=2')
        second = client.get(page['next']).json()
        assert [r['sku'] for r in second['results']] == ['B-1']
        assert (second['count'], second['next']) == (None, None)
        assert second['previous'] == f'http://testserver{COLLECTION}?limit=2'

    def test_an_offset_without_a_limit_skips_and_still_counts_all(self, mount,
                                                                   rows):
        body = mount().get(COLLECTION, {'offset': 1}).json()

        assert body['count'] == 3
        assert [r['sku'] for r in body['results']] == ['A-2', 'B-1']

    @pytest.mark.parametrize('value', ['-1', 'many', '1.5'])
    def test_a_limit_that_is_not_a_whole_number_is_a_400(self, mount, rows,
                                                         value):
        response = mount().get(COLLECTION, {'limit': value})

        assert response.status_code == 400
        assert 'limit' in response.json()

    def test_only_the_declared_fields_are_sent(self, mount, rows):
        (record, *_) = mount().get(COLLECTION).json()['results']

        assert set(record) == {'id', 'sku', 'nombre', 'precio', 'stock',
                               'activo', 'ratio', 'alta', 'caduca', 'lote'}

    def test_types_travel_as_the_binding_writes_them(self, mount, rows):
        record = mount().get(item(rows[1])).json()

        assert Decimal(record['precio']) == Decimal('12345.1234567891')
        assert isinstance(record['precio'], str)
        # In the project's TIME_ZONE, with its offset: the same instant.
        sent = datetime.datetime.fromisoformat(
            record['alta'].replace('Z', '+00:00'))
        assert sent.tzinfo is not None and sent == moment(1)
        assert (record['caduca'], record['lote']) == ('2025-01-01',
                                                      str(uuid.UUID(int=5)))

    def test_the_binding_wins_over_the_projects_drf_settings(self, mount,
                                                              rows, settings):
        # A project may render its own API's decimals as numbers and its
        # dates its own way; a contract's wire form is not its to change.
        settings.REST_FRAMEWORK = {'COERCE_DECIMAL_TO_STRING': False,
                                   'DATETIME_FORMAT': '%d/%m/%Y %H:%M',
                                   'DATE_FORMAT': '%d/%m/%Y'}

        record = mount().get(item(rows[1])).json()

        assert isinstance(record['precio'], str)
        assert record['caduca'] == '2025-01-01'
        assert datetime.datetime.fromisoformat(
            record['alta'].replace('Z', '+00:00')) == moment(1)

    def test_a_record_is_addressed_by_its_key(self, mount, rows):
        client = mount()

        assert client.get(item(rows[0])).json()['sku'] == 'A-1'
        missing = client.get(f'{COLLECTION}999999/')
        assert missing.status_code == 404
        assert 'detail' in missing.json()

    def test_a_text_key_is_the_path(self, mount, rows):
        @service(name='almacen', version='v2')
        class Almacen:
            class Producto(Resource):
                sku: str = Field(pk=True, max_length=20)
                nombre: str = Field(max_length=100)

        response = mount(Almacen).get('/api/v2/productos/A-2/')

        assert response.json() == {'sku': 'A-2', 'nombre': 'Tuerca'}

    def test_create_stores_exactly_what_was_sent(self, mount):
        response = mount().post(COLLECTION, {
            'sku': 'C-1', 'nombre': 'Clavo', 'precio': '12345.1234567891',
            'stock': None, 'activo': True, 'ratio': 1.5,
            'alta': '2024-03-01T00:00:00Z', 'caduca': None, 'lote': None,
        }, content_type='application/json')

        assert response.status_code == 201, response.content
        stored = Producto.objects.get(sku='C-1')
        assert stored.precio == Decimal('12345.1234567891')
        assert response.json()['id'] == stored.pk

    def test_a_refused_payload_is_a_400_by_field(self, mount, rows):
        response = mount().post(COLLECTION, {'sku': 'A-1'},
                                content_type='application/json')

        assert response.status_code == 400
        assert {'sku', 'nombre', 'precio'} <= set(response.json())

    def test_patch_changes_what_it_names(self, mount, rows):
        response = mount().patch(item(rows[0]), {'stock': 5},
                                 content_type='application/json')

        assert response.status_code == 200, response.content
        assert Producto.objects.get(pk=rows[0].pk).stock == 5

    def test_delete_is_a_204(self, mount, rows):
        response = mount().delete(item(rows[2]))

        assert response.status_code == 204
        assert not Producto.objects.filter(pk=rows[2].pk).exists()

    @pytest.mark.parametrize('method, target', [
        ('post', 'collection'), ('put', 'item'), ('patch', 'item'),
        ('delete', 'item'),
    ])
    def test_an_operation_the_contract_does_not_declare_is_a_405(
            self, mount, rows, method, target):
        client = mount(catalogo(['list', 'get']))
        url = COLLECTION if target == 'collection' else item(rows[0])

        response = getattr(client, method)(url, {},
                                           content_type='application/json')

        assert response.status_code == 405

    def test_without_an_item_operation_there_is_no_item_path(self, mount,
                                                             rows):
        client = mount(catalogo(['list', 'create']))

        assert client.get(item(rows[0])).status_code == 404

    def test_a_body_that_is_not_json_is_refused(self, mount):
        response = mount().post(COLLECTION, {'sku': 'C-2'})   # form-encoded

        assert response.status_code == 415


class TestTheQueryString:
    @pytest.mark.parametrize('params, orm', [
        ({'sku': 'A-1'}, {'sku': 'A-1'}),
        ({'nombre__icontains': 'TUER'}, {'nombre__icontains': 'tuer'}),
        ({'precio__lt': '10'}, {'precio__lt': Decimal('10')}),
        ({'precio__gt': '1'}, {'precio__gt': Decimal('1')}),
        ({'stock__isnull': 'true'}, {'stock__isnull': True}),
        ({'stock__gt': '0'}, {'stock__gt': 0}),
        ({'activo': 'false'}, {'activo': False}),
        ({'alta__gte': '2024-01-02T10:00:00Z'}, {'alta__gte': moment(1)}),
    ], ids=lambda value: str(value))
    def test_each_declared_lookup_filters_as_the_orm_does(self, mount, rows,
                                                         params, orm):
        expected = list(Producto.objects.filter(**orm).order_by('pk')
                        .values_list('sku', flat=True))

        assert skus(mount().get(COLLECTION, params)) == expected

    def test_in_is_one_comma_separated_parameter(self, mount, rows):
        ids = f'{rows[0].pk},{rows[2].pk}'

        assert skus(mount().get(COLLECTION, {'id__in': ids})) == ['A-1', 'B-1']

    def test_each_exclusion_leaves_out_its_own(self, mount, rows):
        response = mount().get(COLLECTION, {'exclude__activo': 'false',
                                            'exclude__sku': 'B-1'})

        assert skus(response) == ['A-1']

    @pytest.mark.parametrize('name', ['coste', 'precio__gte', 'nombre',
                                      'sku__icontains', 'notas__icontains',
                                      'exclude__coste'])
    def test_an_undeclared_parameter_is_a_400_not_ignored(self, mount, rows,
                                                         name):
        # Ignored, it would look exactly like a filter that matched: the
        # mixin behaves that way, and the answer is quietly wrong.
        response = mount().get(COLLECTION, {name: '1'})

        assert response.status_code == 400
        (message,) = response.json()[name]
        assert 'refused rather than ignored' in message
        assert 'id__in' in message and 'ordering' in message

    def test_a_parameter_sent_twice_is_a_400(self, mount, rows):
        response = mount().get(COLLECTION, {'sku': ['A-1', 'A-2']})

        assert response.status_code == 400
        assert 'more than once' in response.json()['sku'][0]

    @pytest.mark.parametrize('name, value', [
        ('stock__gt', 'many'), ('precio__lt', 'NaN'), ('activo', 'yes'),
        ('alta__gte', 'yesterday'), ('id__in', '1,x'), ('stock__isnull', '1'),
    ])
    def test_a_value_of_the_wrong_type_is_a_400(self, mount, rows, name,
                                               value):
        response = mount().get(COLLECTION, {name: value})

        assert response.status_code == 400, response.content
        assert name in response.json()

    def test_ordering_by_a_declared_field(self, mount, rows):
        response = mount().get(COLLECTION, {'ordering': '-precio'})

        assert skus(response) == ['A-2', 'A-1', 'B-1']

    @pytest.mark.parametrize('value', ['sku', '--precio', 'coste'])
    def test_ordering_by_anything_else_is_a_400(self, mount, rows, value):
        response = mount().get(COLLECTION, {'ordering': value})

        assert response.status_code == 400
        assert 'it can be ordered by nombre, precio' in response.json()[
            'ordering'][0]

    def test_search_needs_every_word_in_some_searched_field(self, mount,
                                                           rows):
        client = mount()

        assert skus(client.get(COLLECTION, {'search': 'torn'})) == ['A-1']
        assert skus(client.get(COLLECTION, {'search': 'grande arandela'})) == [
            'B-1']
        assert skus(client.get(COLLECTION, {'search': 'grande tornillo'})) == []

    def test_searching_what_is_not_searchable_is_a_400(self, mount, rows):
        @service(name='almacen', version='v1')
        class Almacen:
            class Producto(Resource):
                id: int = Field(pk=True)

        response = mount(Almacen).get(COLLECTION, {'search': 'x'})

        assert response.status_code == 400

    def test_without_ordering_records_come_in_key_order(self, mount, rows):
        assert skus(mount().get(COLLECTION)) == ['A-1', 'A-2', 'B-1']


class TestARecordThatBreaksTheContractIsNeverSent:
    @pytest.fixture
    def too_long(self, rows):
        # SQLite does not enforce a CharField's length; plenty of real data
        # arrives by routes that skip the model's validation too. On PostgreSQL,
        # a column that is not what the model says does the same.
        if connection.vendor == 'postgresql':
            connection.check_constraints()      # a table with checks to come cannot be altered
            with connection.cursor() as cursor:
                cursor.execute('ALTER TABLE serverapp_producto ALTER COLUMN nombre TYPE text')
        return Producto.objects.create(
            sku='X-1', nombre='secreto ' * 20, precio=Decimal('1'),
            activo=True, alta=moment(3))

    @pytest.mark.parametrize('url', ['collection', 'item'])
    def test_it_is_a_500_and_a_log_line_without_the_value(
            self, mount, too_long, caplog, url):
        target = COLLECTION if url == 'collection' else item(too_long)

        with caplog.at_level('ERROR', logger='remote_framework.server'):
            response = mount().get(target)

        assert response.status_code == 500
        assert 'breaks its own contract' in response.json()['detail']
        (line,) = [r.getMessage() for r in caplog.records
                   if r.name == 'remote_framework.server']
        assert 'Producto' in line and str(too_long.pk) in line
        assert 'nombre: longer than its max_length of 100' in line
        assert 'secreto' not in line


def pedidos(**fields):
    """A writable contract over the Producto table, with ``fields`` as given."""
    annotations = {'id': int, 'sku': str, 'nombre': str, 'precio': Decimal,
                   'alta': datetime.datetime}
    namespace = {'id': Field(pk=True), 'sku': Field(max_length=20),
                 'nombre': Field(max_length=100)}
    for name, (annotation, option) in fields.items():
        annotations[name] = annotation
        namespace[name] = option
    namespace['__annotations__'] = annotations
    resource = type('Producto', (Resource,), namespace,
                    operations=['list', 'get', 'create', 'update'])
    return service(name='catalogo', version='v1')(
        type('Catalogo', (), {'Producto': resource}))


BASE = {'sku': 'P-1', 'nombre': 'Perno', 'precio': '1.50',
        'alta': '2024-03-01T00:00:00Z'}


class TestTheContractDecidesWhatAWriteRequires:
    """The serializer comes from the contract, not from the model."""

    def post(self, client, **extra):
        return client.post(COLLECTION, {**BASE, **extra},
                           content_type='application/json')

    def test_a_contract_default_wins_over_the_model_default(self, mount):
        # The model says activo defaults to True; the contract says False.
        client = mount(pedidos(activo=(bool, Field(default=False))))

        response = self.post(client)

        assert response.status_code == 201, response.content
        assert Producto.objects.get(sku='P-1').activo is False

    def test_an_omitted_optional_field_is_stored_null(self, mount):
        client = mount(pedidos(stock=(Optional[int], Field())))

        assert self.post(client).status_code == 201
        assert Producto.objects.get(sku='P-1').stock is None

    def test_a_field_the_contract_requires_is_required_even_with_a_model_default(
            self, mount):
        # The column has a default; the contract says a create carries it.
        client = mount(pedidos(activo=(bool, Field())))

        response = self.post(client)

        assert response.status_code == 400
        assert 'activo' in response.json()

    def test_a_read_only_field_sent_by_a_client_is_ignored(self, mount):
        client = mount(pedidos(ratio=(float, Field(read_only=True))))

        response = self.post(client, ratio=9.5)

        assert response.status_code == 201, response.content
        assert Producto.objects.get(sku='P-1').ratio == 0
        assert response.json()['ratio'] == 0

    def test_a_server_assigned_key_sent_by_a_client_is_ignored(self, mount):
        client = mount(pedidos())

        response = self.post(client, id=999)

        assert response.status_code == 201
        assert response.json()['id'] != 999

    def test_a_patch_requires_nothing(self, mount, rows):
        client = mount(pedidos(activo=(bool, Field())))

        response = client.patch(item(rows[0]), {'nombre': 'Otro'},
                                content_type='application/json')

        assert response.status_code == 200, response.content

    def test_an_update_cannot_move_a_record_to_another_key(self, mount, rows):
        @service(name='catalogo', version='v1')
        class Almacen:
            class Producto(Resource, operations=['get', 'create', 'update']):
                sku: str = Field(pk=True, read_only=False, max_length=20)
                nombre: str = Field(max_length=100)

        client = mount(Almacen)
        response = client.patch('/api/v1/productos/A-1/', {'sku': 'Z-9'},
                                content_type='application/json')

        assert response.status_code == 200, response.content
        assert Producto.objects.filter(sku='A-1').exists()
        assert not Producto.objects.filter(sku='Z-9').exists()

    @pytest.mark.parametrize('sku', ['DRILL 8mm', 'caf\u00e9', 'a:b', 'a?b', 'a#b', '100%'])
    def test_a_record_is_found_by_any_key_the_client_encodes(self, mount, rows, sku):
        @service(name='catalogo', version='v1')
        class Almacen:
            class Producto(Resource, operations=['get', 'update']):
                sku: str = Field(pk=True, read_only=False, max_length=20)
                nombre: str = Field(max_length=100)

        Producto.objects.filter(sku='A-1').update(sku=sku)
        url = item_url('/api', 'v1/productos/', sku)

        assert mount(Almacen).get(url).json()['sku'] == sku


class TestEveryAnswerIsAPageOfTheContractSize:
    def small_pages(self):
        @service(name='catalogo', version='v1')
        class Catalogo:
            class Producto(Resource, page_size=2, max_page_size=2):
                id: int = Field(pk=True)
                sku: str = Field(max_length=20)

        return Catalogo

    def test_without_a_limit_the_page_has_page_size_records(self, mount, rows):
        response = mount(self.small_pages()).get(COLLECTION)

        body = response.json()
        assert len(body['results']) == 2 and body['count'] == 3
        assert body['next'] is not None

    def test_a_limit_above_the_ceiling_is_cut_down_and_next_says_so(
            self, mount, rows):
        body = mount(self.small_pages()).get(COLLECTION + '?limit=50').json()

        assert len(body['results']) == 2
        assert body['next'] is not None

    def test_limit_zero_is_still_the_count_alone(self, mount, rows):
        body = mount(self.small_pages()).get(COLLECTION + '?limit=0').json()

        assert body['results'] == [] and body['count'] == 3 and body['next'] is None


class TestItRefusesToStartWhatItCannotHonour:
    def problems(self, contract, **querysets):
        with pytest.raises(ImproperlyConfigured) as caught:
            serve(contract, **querysets)
        return str(caught.value)

    def one_field(self, annotation, option=None):
        """A contract whose one field besides the key is ``annotation``."""
        namespace = {'__annotations__': {'id': int, 'campo': annotation},
                     'id': Field(pk=True)}
        if option is not None:
            namespace['campo'] = option

        resource = type('Producto', (Resource,), namespace)
        return service(name='catalogo', version='v1')(
            type('Catalogo', (), {'Producto': resource}))

    def test_every_resource_needs_a_queryset(self, settings):
        settings.USE_TZ = True

        assert 'Producto: no queryset' in self.problems(catalogo())

    def test_a_queryset_for_no_resource_is_a_typo(self, settings):
        settings.USE_TZ = True

        assert 'Productos: no resource of catalogo v1' in self.problems(
            catalogo(), Producto=Producto.objects.all(),
            Productos=Producto.objects.all())

    @pytest.mark.parametrize('name, annotation, option, expected', [
        ('peso', float, None, 'Producto has no field peso'),
        ('sku', int, None, 'the contract says int, and Producto.sku is a '
                           'CharField, which holds str'),
        ('ratio', Decimal, None, 'Producto.ratio is a FloatField, which holds '
                                 'float'),
        ('stock', int, None, 'the column admits NULL'),
        ('nombre', str, Field(max_length=50), 'holds up to 100 characters'),
        ('notas', str, Field(max_length=500), 'holds any number of characters'),
    ], ids=['missing', 'text as int', 'float as Decimal', 'NULL column',
            'shorter length', 'unbounded text'])
    def test_a_field_the_model_cannot_serve(self, name, annotation, option,
                                           expected):
        namespace = {'__annotations__': {'id': int, name: annotation},
                     'id': Field(pk=True)}
        if option is not None:
            namespace[name] = option
        resource = type('Producto', (Resource,), namespace)
        contract = service(name='catalogo', version='v1')(
            type('Catalogo', (), {'Producto': resource}))

        assert expected in self.problems(contract,
                                         Producto=Producto.objects.all())

    def test_a_server_assigned_key_the_model_cannot_assign_is_refused(self):
        @service(name='catalogo', version='v1')
        class Catalogo:
            class Producto(Resource, operations=['get', 'create']):
                sku: str = Field(pk=True, max_length=20)

        assert 'every create would fail' in self.problems(
            Catalogo, Producto=Producto.objects.all())

    def test_a_writable_field_the_model_does_not_let_anyone_edit_is_refused(
            self, settings):
        settings.USE_TZ = True
        contract = pedidos(actualizado=(Optional[datetime.datetime], Field()))

        assert 'would be dropped without a word' in self.problems(
            contract, Producto=Producto.objects.all())

    def test_a_read_only_field_the_model_cannot_fill_is_refused(self, settings):
        settings.USE_TZ = True
        namespace = {'__annotations__': {'id': int, 'alta': datetime.datetime},
                     'id': Field(pk=True), 'alta': Field(read_only=True)}
        resource = type('Producto', (Resource,), namespace,
                        operations=['get', 'create'])
        contract = service(name='catalogo', version='v1')(
            type('Catalogo', (), {'Producto': resource}))

        assert 'Give the column a default' in self.problems(
            contract, Producto=Producto.objects.all())

    def test_an_initial_value_is_what_fills_a_column_with_no_default(
            self, mount, settings):
        # The contract says where it starts, so the column needs no
        # default of its own, and every create stores it.
        settings.USE_TZ = True
        start = datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)

        @service(name='catalogo', version='v1')
        class Catalogo:
            class Producto(Resource, operations=['get', 'create']):
                id: int = Field(pk=True)
                sku: str = Field(max_length=20, pattern=r'^[A-Z]-[0-9]+$')
                nombre: str = Field(max_length=100)
                precio: Decimal = Field(gt=Decimal('0'))
                alta: datetime.datetime = Field(read_only=True, initial=start)

        client = mount(Catalogo)
        created = client.post(COLLECTION, {'sku': 'A-1', 'nombre': 'Eje', 'precio': '2.50'},
                              content_type='application/json')
        assert created.status_code == 201, created.content
        assert created.json()['alta'] == '2024-01-01T00:00:00Z'

        refused = client.post(COLLECTION, {'sku': 'a1', 'nombre': 'Eje', 'precio': '0'},
                              content_type='application/json')
        assert refused.status_code == 400
        assert set(refused.json()) == {'sku', 'precio'}

    def test_a_key_that_is_not_unique_is_refused(self):
        @service(name='catalogo', version='v1')
        class Catalogo:
            class Producto(Resource):
                nombre: str = Field(pk=True, max_length=100)

        assert 'one URL could name several rows' in self.problems(
            Catalogo, Producto=Producto.objects.all())

    def test_datetimes_need_use_tz(self, settings):
        settings.USE_TZ = False

        assert 'Set USE_TZ=True' in self.problems(
            catalogo(), Producto=Producto.objects.all())

    def test_every_problem_is_reported_at_once(self, settings):
        settings.USE_TZ = False

        @service(name='catalogo', version='v1')
        class Catalogo:
            class Producto(Resource):
                id: int = Field(pk=True)
                peso: float
                alta: datetime.datetime

        message = self.problems(Catalogo, Producto=Producto.objects.all(),
                                Otro=Producto.objects.all())
        assert message.count('\n  - ') == 3

    def test_a_resource_is_not_a_service(self):
        with pytest.raises(ImproperlyConfigured, match='is a resource'):
            serve(catalogo().Producto, Producto=Producto.objects.all())


class TestReferences:
    """A Field(ref=...) served by a ForeignKey, as its key."""

    @staticmethod
    def tienda():
        @service(name='tienda', version='v1')
        class Tienda:
            class Categoria(Resource, operations=['list', 'get']):
                id: int = Field(pk=True)
                nombre: str = Field(max_length=50)

            class Producto(Resource, operations=['list', 'get', 'create']):
                id: int = Field(pk=True)
                sku: str = Field(max_length=20)
                nombre: str = Field(max_length=100)
                precio: Decimal
                alta: datetime.datetime
                categoria: int | None = Field(ref='Categoria', filterable=['exact', 'in'],
                                                 orderable=True)

        return Tienda

    @pytest.fixture
    def shop(self, mount, rows):
        from tests.serverapp.models import Categoria
        a = Categoria.objects.create(nombre='a')
        z = Categoria.objects.create(nombre='z')
        Producto.objects.filter(sku='A-1').update(categoria=a)
        Producto.objects.filter(sku='A-2').update(categoria=z)
        client = mount(self.tienda(), Categoria=Categoria.objects.all(),
                       Producto=Producto.objects.all())
        return client, a, z

    def test_a_reference_travels_as_the_key(self, shop):
        client, a, _ = shop

        body = client.get(f'/api/v1/productos/{Producto.objects.get(sku="A-1").pk}/').json()
        assert body['categoria'] == a.pk

    def test_it_filters_by_the_key(self, shop):
        client, _, z = shop

        assert skus(client.get(f'/api/v1/productos/?categoria={z.pk}')) == ['A-2']

    def test_ordering_is_by_the_key_not_by_the_related_model(self, shop):
        # Categoria orders itself by -nombre, so z before a; by the key, a
        # (created first) comes first.
        client, _, _ = shop

        response = client.get('/api/v1/productos/?ordering=categoria&categoria__in='
                              + ','.join(str(c.pk) for c in shop[1:]))
        assert skus(response) == ['A-1', 'A-2']

    def test_a_create_takes_the_key(self, shop):
        client, a, _ = shop

        response = client.post('/api/v1/productos/', {
            'sku': 'N-1', 'nombre': 'Nuevo', 'precio': '1', 'categoria': a.pk,
            'alta': '2024-01-01T00:00:00Z'}, content_type='application/json')

        assert response.status_code == 201, response.content
        assert Producto.objects.get(sku='N-1').categoria_id == a.pk

    def test_a_relation_without_ref_is_refused(self, settings):
        from tests.serverapp.models import Categoria

        @service(name='tienda', version='v1')
        class Tienda:
            class Producto(Resource):
                id: int = Field(pk=True)
                categoria: int | None

        with pytest.raises(ImproperlyConfigured, match='only a ForeignKey serving a Field'):
            serve(Tienda, Producto=Producto.objects.all())
        assert Categoria   # imported for the table

    def test_a_reference_of_the_wrong_key_type_is_refused(self):
        @service(name='tienda', version='v1')
        class Tienda:
            class Categoria(Resource):
                id: str = Field(pk=True, read_only=False)

            class Producto(Resource):
                id: int = Field(pk=True)
                categoria: str | None = Field(ref='Categoria')

        with pytest.raises(ImproperlyConfigured, match='points at a'):
            from tests.serverapp.models import Categoria
            serve(Tienda, Categoria=Categoria.objects.all(), Producto=Producto.objects.all())


    def test_a_key_of_another_service_is_a_plain_column(self, mount, rows):
        # It is served as the value it is, never joined.
        @service(name='tienda', version='v1')
        class Tienda:
            class Producto(Resource, operations=['list', 'get']):
                id: int = Field(pk=True)
                sku: str = Field(max_length=20, ref='inventario.Existencia',
                                 filterable=True)

        found = mount(Tienda).get(COLLECTION, {'sku': 'A-1'}).json()
        assert [row['sku'] for row in found['results']] == ['A-1']

    def test_a_foreign_key_cannot_serve_a_key_of_another_service(self):
        @service(name='tienda', version='v1')
        class Tienda:
            class Producto(Resource):
                id: int = Field(pk=True)
                categoria: int | None = Field(ref='catalogo.Categoria')

        with pytest.raises(ImproperlyConfigured, match='Store the key in a plain column'):
            serve(Tienda, Producto=Producto.objects.all())


def test_a_deprecated_version_answers_with_its_headers_through_drf(mount, rows):
    @service(name='catalogo', version='v1', deprecated='use v2', sunset='2027-06-30')
    class Viejo:
        class Producto(Resource):
            id: int = Field(pk=True)
            sku: str = Field(max_length=20)

    response = mount(Viejo).get(COLLECTION)

    assert response['Deprecation'] == 'true'
    assert response['Sunset'] == 'Wed, 30 Jun 2027 00:00:00 GMT'


def test_serve_answers_the_health_route_and_only_for_reading(mount):
    # A plain Django view, outside DRF's authentication and permissions, as
    # the other doors leave it out of theirs: a liveness probe cannot sign.
    client = mount()
    answer = client.get('/api/_health')
    assert answer.status_code == 200
    assert answer.json() == {'status': 'ok', 'service': 'catalogo', 'version': 'v1'}
    assert client.post('/api/_health').status_code == 405


def test_a_writes_caller_is_who_signed_it_else_the_user():
    # A key is scoped by caller, so one service's key never answers
    # another's request; behind the signature middleware DRF has no user.
    from types import SimpleNamespace

    from remote_framework.server import _once
    user = SimpleNamespace(is_authenticated=True, pk=7)
    signed = SimpleNamespace(signed_by='pedidos', user=None, headers={'Idempotency-Key': 'k'})
    logged = SimpleNamespace(user=user, headers={})
    anonymous = SimpleNamespace(user=SimpleNamespace(is_authenticated=False), headers={})

    assert _once(signed) == {'idempotency_key': 'k', 'caller': 'pedidos'}
    assert _once(logged)['caller'] == '7'   # text, as every door's identity is
    assert _once(anonymous)['caller'] is None


def test_a_django_store_takes_the_resource_class_as_the_sqlalchemy_store_does(db):
    from remote_framework.server import DjangoStore
    from tests.conformance.test_servers import PRODUCT, Catalog
    from tests.serverapp.models import Product as Tabla

    assert DjangoStore(Catalog.Product, Tabla.objects.all()).resource == PRODUCT


def despacho():
    @service(name='catalogo', version='v1')
    class Catalogo:
        class Producto(Resource, operations=['list', 'get'], callers=['tienda']):
            id: int = Field(pk=True)
            sku: str = Field(max_length=20)
    return Catalogo


@pytest.mark.parametrize('key_id, status', [('tienda', 200), ('otro', 403)])
def test_the_key_id_that_signed_is_who_callers_is_checked_against(
        settings, mount, key_id, status):
    # Behind RemoteSignatureMiddleware: the caller is what it verified.
    from remote_framework.signing import RequestSigner
    settings.MIDDLEWARE = [*settings.MIDDLEWARE,
                           'remote_framework.middleware.RemoteSignatureMiddleware']
    settings.REMOTE_MODEL_SIGNING_KEYS = {'tienda': 'k' * 32, 'otro': 'o' * 32}
    settings.REMOTE_MODEL_SIGNATURE_REQUIRED_PREFIXES = ['/api/']
    client = mount(despacho())
    Producto.objects.create(sku='A-1', nombre='x', precio=Decimal('1'), stock=1,
                            activo=True, ratio=0.5, alta=moment(0))
    secret = settings.REMOTE_MODEL_SIGNING_KEYS[key_id]
    headers = RequestSigner(secret, key_id=key_id).headers_for('GET', COLLECTION, b'')

    assert client.get(COLLECTION, headers=headers).status_code == status


def test_without_an_identity_a_restricted_resource_is_a_401(mount):
    assert mount(despacho()).get(COLLECTION).status_code == 401


PARTS = '/api/v1/parts/'


def parts_contract():
    @service(name='store', version='v1')
    class Store:
        class Category(Resource, operations=['list']):
            id: int = Field(pk=True)
            nombre: str = Field(max_length=50)

        class Part(Resource, operations=EVERYTHING, batch=10):
            id: int = Field(pk=True)
            code: str = Field(max_length=20)
            quantity: Decimal = Field(default=Decimal('0'))
            category: int | None = Field(ref='Category')

            @action()
            def rename(self, code: str) -> 'Store.Part': ...

    return Store


@pytest.fixture
def as_owner():
    """Who the requests are from, as a middleware of the project would set it."""
    def become(name):
        current_owner.set(name)
    token = current_owner.set('')
    yield become
    current_owner.reset(token)


@pytest.fixture
def parts(mount, as_owner):
    as_owner('acme')
    return mount(parts_contract(), Category=Categoria.objects, Part=Part.objects,
                 actions={'Part': {'rename': lambda record, code: {'code': code}}})


def post(client, body, path=PARTS):
    return client.post(path, body, content_type='application/json')


class TestAManagerThatLooksAtTheRequest:
    """``serve(Part=Part.objects)``: a manager with tenants answers each its own."""

    def test_each_request_gets_the_rows_of_whoever_asks(self, parts, as_owner):
        # The URLs were loaded as acme, which is what the first request does
        # under a server that imports them lazily.
        assert post(parts, {'code': 'secret'}).status_code == 201
        assert parts.get(PARTS).json()['count'] == 1
        as_owner('globex')

        assert parts.get(PARTS).json()['count'] == 0
        assert parts.get(f'{PARTS}{Part.everyone.get().pk}/').status_code == 404

    def test_a_queryset_of_one_is_warned_of(self, mount, as_owner, caplog):
        as_owner('acme')
        mount(parts_contract(), Category=Categoria.objects, Part=Part.objects.all(),
              actions={'Part': {'rename': lambda record, code: None}})

        (record,) = caplog.records
        assert 'Part=Part.objects' in record.getMessage()

    def test_and_nothing_else_is(self, mount, caplog):
        mount(parts_contract(), Category=Categoria.objects.filter(nombre='a'),
              Part=Part.everyone.all(), actions={'Part': {'rename': lambda record, code: None}})

        assert caplog.records == []


class TestWhatTheModelRefusesIsTheClientsToKnow:
    """A 400 by field, and not a 500: the rules were there before the contract."""

    @pytest.mark.parametrize(('body', 'errors'), [
        ({'code': 'a', 'quantity': '-1'}, {'quantity': ['not enough parts']}),
        ({'code': 'closed'}, {'non_field_errors': ['the store is closed']}),
        # A column the contract does not have: the caller knows no such name.
        ({'code': 'hidden'}, {'non_field_errors': ['has no store']}),
    ])
    def test_a_validation_error_of_save(self, parts, body, errors):
        response = post(parts, body)

        assert (response.status_code, response.json()) == (400, errors)
        assert not Part.everyone.exists()

    def test_in_an_update_and_in_a_batch_too(self, parts):
        pk = post(parts, {'code': 'a'}).json()['id']

        change = parts.patch(f'{PARTS}{pk}/', {'quantity': '-1'},
                             content_type='application/json')
        batch = post(parts, {'records': [{'code': 'b'}, {'code': 'c', 'quantity': '-1'}]},
                     f'{PARTS}_batch_create/')

        assert (change.status_code, change.json()) == (400, {'quantity': ['not enough parts']})
        assert (batch.status_code, batch.json()) == (
            400, {'record 1: quantity': ['not enough parts']})
        assert Part.everyone.count() == 1

    def test_a_constraint_over_a_column_save_fills(self, parts, as_owner):
        assert post(parts, {'code': 'a'}).status_code == 201

        again = post(parts, {'code': 'a'})
        as_owner('globex')
        another_owner = post(parts, {'code': 'a'})

        assert again.status_code == 400
        assert set(again.json()) == {'non_field_errors'}
        assert another_owner.status_code == 201

    def test_a_constraint_broken_by_an_action(self, parts):
        post(parts, {'code': 'a'})
        pk = post(parts, {'code': 'b'}).json()['id']

        response = post(parts, {'code': 'a'}, f'{PARTS}{pk}/rename/')

        assert response.status_code == 400
        assert Part.everyone.get(pk=pk).code == 'b'

    def test_a_key_nothing_has(self, parts):
        response = post(parts, {'code': 'a', 'category': 999})

        assert (response.status_code, response.json()) == (
            400, {'category': ['no Category has the key 999']})

    @pytest.mark.parametrize('quantity', ['1.234', '12345', '1e9'])
    def test_a_decimal_the_column_cannot_hold(self, parts, quantity):
        response = post(parts, {'code': 'a', 'quantity': quantity})

        assert response.status_code == 400
        assert set(response.json()) == {'quantity'}
        # On SQLite it used to be stored, and no list could be read after it.
        assert parts.get(PARTS).status_code == 200

    @pytest.mark.parametrize('quantity', ['1.500', '1234.56', '1e3'])
    def test_and_one_it_can(self, parts, quantity):
        assert post(parts, {'code': 'a', 'quantity': quantity}).status_code == 201
        assert Part.everyone.get().quantity == Decimal(quantity)

    def test_what_the_service_itself_sets_is_not_the_clients_to_correct(self, mount, as_owner):
        @service(name='store', version='v1')
        class Store:
            class Part(Resource, operations=['create'], batch=10):
                id: int = Field(pk=True)
                code: str = Field(max_length=20)
                quantity: Decimal = Field(read_only=True)

        client = mount(Store, Part=Part.objects, hooks={
            'Part': {'create': lambda values: dict(values, quantity=Decimal('10') / 3)}})

        assert post(client, {'code': 'a'}).status_code == 201
        # A batch asks the store after the hooks have run.
        assert post(client, {'records': [{'code': 'b'}]},
                    f'{PARTS}_batch_create/').status_code == 201

    def test_an_integrity_error_no_rule_explains_is_still_a_500(self, parts, monkeypatch):
        def broken(self, *args, **kwargs):
            raise IntegrityError('a trigger of the database')
        monkeypatch.setattr(Part, 'save', broken)
        parts.raise_request_exception = False

        assert post(parts, {'code': 'a'}).status_code == 500


class TestReadyAndTheBodyLimit:
    """In serve(): /_ready asks the tables, and a declared length over
    the limit is a 413 before DRF reads anything."""

    def test_ready_is_200_while_the_table_answers(self, mount):
        answer = mount().get('/api/_ready')

        assert (answer.status_code, answer.json()['status']) == (200, 'ready')

    def test_a_declared_length_over_the_limit_is_413_and_nothing_is_created(self, mount,
                                                                            settings):
        settings.REMOTE_MODEL_MAX_BODY_SIZE = 20
        client = mount()

        answer = client.post('/api/v1/productos/', data='{"sku": "' + 'x' * 30 + '"}',
                             content_type='application/json')

        assert answer.status_code == 413
        assert Producto.objects.count() == 0

    def test_ready_is_503_when_a_table_does_not_answer(self, mount, monkeypatch):
        from django.db import DatabaseError
        from django.db.models import QuerySet

        def down(self):
            raise DatabaseError('could not connect to postgres://u:pw@db/x')
        client = mount()
        monkeypatch.setattr(QuerySet, 'exists', down)

        answer = client.get('/api/_ready')

        assert (answer.status_code, answer.json()['failing']) == (503, ['Producto store'])
        assert 'pw' not in answer.content.decode()

    def test_a_connection_that_died_is_let_go_before_the_table_is_asked(self, monkeypatch):
        # Over gRPC one thread asks for as long as the process lives, and no
        # request_started closes what the database dropped when it restarted.
        from django.db import connection
        from django.db.models import QuerySet

        from remote_framework.server import DjangoStore
        done = []
        monkeypatch.setattr(connection, 'close_if_unusable_or_obsolete',
                            lambda: done.append('let go'))
        monkeypatch.setattr(QuerySet, 'exists', lambda self: done.append('asked'))

        assert DjangoStore(catalogo().Producto, Producto.objects.all()).ready()
        assert done == ['let go', 'asked']
