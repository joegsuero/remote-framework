"""``path=``: where a resource is served, when its name with an ``s`` is not it.

``Category`` was at ``/v1/categorys/`` with no way out but another name. The
path is part of the contract: every door serves it, every client asks for it,
the document carries it, and changing it is a breaking change.
"""
import pytest

from remote_framework import Field, RemoteModel, Resource, action, contract_of, service
from remote_framework.contract_diff import BREAKING, diff
from remote_framework.exceptions import ContractError
from remote_framework.handler import MemoryStore
from remote_framework.openapi import from_openapi, to_openapi
from remote_framework.testing import fake


@service(name='shop', version='v1')
class Shop:
    class Category(Resource, operations=['list', 'get', 'create'], path='categories'):
        id: int = Field(pk=True)
        name: str

        @action()
        def empty(self) -> None: ...

        @action(on='collection')
        def tidy(self) -> None: ...

    class GiftCard(Resource, path='gift-cards'):
        id: int = Field(pk=True)

    class Order(Resource):
        id: int = Field(pk=True)


SHOP = contract_of(Shop)
ROWS = [{'id': 1, 'name': 'Tools'}]
ACTIONS = {'Category': {'empty': lambda record: None, 'tidy': lambda: None}}


def stores():
    return {'Category': MemoryStore(Shop.Category, ROWS), 'Order': MemoryStore(Shop.Order),
            'GiftCard': MemoryStore(Shop.GiftCard, [{'id': 3}])}


def test_the_generated_client_and_a_model_ask_for_it():
    class Category(RemoteModel, contract=Shop.Category):
        pass

    with fake(Shop, seed={'Category': ROWS}, actions=ACTIONS) as served:
        shop = served.client()
        assert shop.Category.get(1).name == 'Tools'
        shop.Category.empty(1)
        shop.Category.tidy()
        shop.GiftCard.objects.count()
        shop.Order.objects.count()
        with served.attach():
            assert Category.objects.create(name='Garden').pk == 2
    assert [call.path for call in served.calls] == [
        '/v1/categories/1/', '/v1/categories/1/empty/', '/v1/categories/tidy/',
        '/v1/gift-cards/', '/v1/orders/', '/v1/categories/']


def wsgi():
    from wsgiref.util import setup_testing_defaults

    from remote_framework.wsgi import wsgi_app
    app = wsgi_app(Shop, stores(), actions=ACTIONS, anonymous=True)

    def get(path):
        environ, seen = {'PATH_INFO': path}, []
        setup_testing_defaults(environ)
        list(app(environ, lambda status, headers, *_: seen.append(int(status[:3]))))
        return seen[0]
    return get


def test_a_server_serves_it_there_and_nowhere_else():
    get = wsgi()

    assert get('/v1/categories/') == get('/v1/categories/1/') == 200
    assert get('/v1/gift-cards/3/') == 200
    assert get('/v1/categorys/') == get('/v1/giftcards/') == 404


def test_django_routes_it_and_a_django_model_asks_for_it():
    from remote_framework.django import RemoteModel as DjangoRemoteModel
    from remote_framework.server import serve
    from tests.serverapp.models import Categoria as CategoriaModel

    @service(name='tienda', version='v1')
    class Tienda:
        class Categoria(Resource, path='secciones'):
            id: int = Field(pk=True)
            nombre: str = Field(max_length=50)

    class Seccion(DjangoRemoteModel, contract=Tienda.Categoria):
        class Meta:
            app_label = 'tests'

    routes = [str(url.pattern) for url in serve(
        Tienda, Categoria=CategoriaModel.objects.all())]
    assert 'v1/secciones/' in routes and 'v1/secciones/<int:id>/' in routes
    assert not [route for route in routes if 'categoria' in route]
    assert Seccion.get_remote_endpoint() == 'v1/secciones/'


def test_the_document_carries_it_and_reads_back():
    document = to_openapi(SHOP)

    assert '/v1/categories/{id}/empty/' in document['paths']
    assert document['components']['schemas']['Category']['x-remote-path'] == 'categories'
    # A path that is the name's own is not written: the documents of a
    # contract that declares none are the ones they were.
    assert 'x-remote-path' not in document['components']['schemas']['Order']
    assert from_openapi(document) == SHOP


def test_moving_it_is_a_breaking_change_and_naming_the_default_is_none():
    def shop(**options):
        @service(name='shop', version='v1')
        class Moved:
            class Category(Resource, **options):
                id: int = Field(pk=True)
        return contract_of(Moved)

    change, = diff(shop(), shop(path='categories')).changes
    assert change.kind == BREAKING
    assert 'served at categories/ instead of categorys/' in change.what
    assert shop(path='categorys') == shop()


@pytest.mark.parametrize('path', ['Categories', '/categories', 'categories/', 'a/b', '', '-a',
                                  'a--b', 'categorías', 'a b', '..', 7])
def test_what_is_not_one_segment_of_a_url_is_refused(path):
    with pytest.raises(ContractError, match='one segment of a URL'):
        class Category(Resource, path=path):
            id: int = Field(pk=True)


def test_two_resources_cannot_be_served_at_one_place():
    with pytest.raises(ContractError, match='Product and Item are both served at products/'):
        @service(name='shop', version='v1')
        class Twice:
            class Product(Resource):
                id: int = Field(pk=True)

            class Item(Resource, path='products'):
                id: int = Field(pk=True)


def test_the_table_is_named_after_it():
    sa = pytest.importorskip('sqlalchemy')
    from remote_framework.sqlalchemy_store import table_for

    assert table_for(Shop.Category, sa.MetaData()).name == 'categories'
    assert table_for(Shop.GiftCard, sa.MetaData()).name == 'gift_cards'
