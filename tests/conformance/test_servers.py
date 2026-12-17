"""One client, every server, every store: the same answers.

The conformance suite of the plan (``docs/PLAN_FRAMEWORK_MICROSERVICIOS.md``
§3.5). The client is the real one -- ``RemoteModel`` over its HTTP backend --
and what answers it changes: the DRF server ``serve()`` builds over a Django
table, the framework-free ASGI and WSGI doors over a Django table or over
memory, and the contract's generated fake. Each sees the same rows and is asked the same things.

Nothing new is done until it passes here: a server or a store that answers
one query differently is a server that lies about the contract.
"""
import asyncio
import datetime
import io
import re
import types
from decimal import Decimal
from typing import Annotated, Literal, Optional
from urllib.parse import urlsplit

import pytest
import responses
from django.conf import settings as django_settings
from django.db import models
from django.test import Client
from django.urls import include, path

from remote_framework import Field, Message, Resource, action, service
from remote_framework.asgi import asgi_app
from remote_framework.django import RemoteModel
from remote_framework.handler import InvalidInput, MemoryStore, ResourceHandler
from remote_framework.server import DjangoStore, serve
from remote_framework.testing import fake
from remote_framework.wsgi import wsgi_app
from tests.serverapp.models import Producto as Tabla

UTC = datetime.timezone.utc
BASE = django_settings.REMOTE_MODEL_BASE_URL          # http://testserver/api/v1
MOUNT = urlsplit(BASE).path.rsplit('/v1', 1)[0]        # /api


class Direccion(Message):
    """A structure without identity (ADR-030), stored whole in a JSON column."""
    calle: str = Field(min_length=1)
    cp: Optional[str] = Field(default=None, pattern=r'^[0-9]{5}$')


class Cuenta(Message):
    """What an action on the collection answers (P-23, ADR-043)."""
    lineas: int


@service(name='catalogo', version='v1')
class Catalogo:
    class Producto(Resource, operations=['list', 'get', 'create', 'update', 'delete'],
                   page_size=2, max_page_size=3):
        id: int = Field(pk=True, filterable=['in'], orderable=True)
        sku: str = Field(max_length=20, filterable=['exact', 'in', 'startswith'],
                         orderable=True)
        nombre: str = Field(max_length=100, filterable=['icontains'], searchable=True)
        precio: Decimal = Field(filterable=['lt', 'gte'], orderable=True)
        stock: Optional[int] = Field(ge=0, filterable=['gt', 'isnull'])
        activo: bool = Field(default=True, filterable=True)
        alta: datetime.datetime = Field(filterable=['gte'])
        estado: Literal['abierto', 'cerrado'] = Field(default='abierto',
                                                       filterable=True)
        etiquetas: list[str] = Field(default=[])
        envio: Optional[Direccion] = Field(default=None)

        @action(idempotent=True)
        def cerrar(self, motivo: str) -> 'Producto': ...  # noqa: F821 -- read by name

        @action()
        def destino(self) -> Direccion: ...

        @action(on='collection')
        def contar(self, skus: Annotated[list[str], Field(min_items=1)]) -> Cuenta: ...


def cerrar(record, motivo):
    """One implementation for every server and store: it returns the changes."""
    if record['estado'] == 'cerrado':
        raise InvalidInput({'estado': ['ya está cerrado']})
    return {'estado': 'cerrado'}


def destino(record):
    """An answer that is a message (ADR-030), not the record."""
    return record['envio'] or Direccion(calle='Recogida en tienda')


def contar(skus):
    """An action on the collection: no record, only its parameters."""
    return Cuenta(lineas=len(skus))


ACTIONS = {'Producto': {'cerrar': cerrar, 'destino': destino, 'contar': contar}}


PRODUCTO = Catalogo.Producto.__remote_contract__


class Remoto(RemoteModel):
    """The client side, as somebody writes it by hand today."""
    sku = models.CharField(max_length=20)
    nombre = models.CharField(max_length=100)
    precio = models.DecimalField(max_digits=20, decimal_places=10)
    stock = models.IntegerField(null=True)
    activo = models.BooleanField(default=True)
    alta = models.DateTimeField()
    estado = models.CharField(max_length=10, default='abierto')
    etiquetas = models.JSONField(default=list)
    envio = models.JSONField(null=True)

    remote_endpoint = 'productos/'

    class Meta:
        app_label = 'tests'
        managed = False


def rows():
    def at(day):
        return datetime.datetime(2024, 1, 1, 10, tzinfo=UTC) + datetime.timedelta(days=day)
    return [
        {'id': 1, 'sku': 'A-1', 'nombre': 'Tornillo', 'precio': Decimal('9.99'),
         'stock': 10, 'activo': True, 'alta': at(0), 'estado': 'cerrado',
         'etiquetas': ['acero', 'm8'], 'envio': {'calle': 'Mayor 1', 'cp': '28001'}},
        {'id': 2, 'sku': 'A-2', 'nombre': 'Tuerca', 'precio': Decimal('0.50'),
         'stock': None, 'activo': False, 'alta': at(1), 'estado': 'abierto',
         'etiquetas': []},
        {'id': 3, 'sku': 'B-1', 'nombre': 'Arandela grande', 'precio': Decimal('0.10'),
         'stock': 0, 'activo': True, 'alta': at(2), 'estado': 'cerrado',
         'etiquetas': ['zinc']},
        {'id': 4, 'sku': 'B-2', 'nombre': 'Tuerca ciega', 'precio': Decimal('0.75'),
         'stock': 3, 'activo': True, 'alta': at(3), 'estado': 'abierto',
         'etiquetas': []},
        {'id': 5, 'sku': 'C-1', 'nombre': 'Clavo', 'precio': Decimal('0.05'),
         'stock': 100, 'activo': False, 'alta': at(4), 'estado': 'abierto',
         'etiquetas': ['acero']},
    ]


# --- the servers --------------------------------------------------------------

def drf(settings):
    urls = types.ModuleType('conformance_urls')
    urls.urlpatterns = [path(MOUNT.lstrip('/') + '/', include(
        serve(Catalogo, actions=ACTIONS, Producto=Tabla.objects.all())))]
    settings.ROOT_URLCONF = urls
    client = Client()

    def reply(request):
        url = urlsplit(request.url)
        target = url.path + (f'?{url.query}' if url.query else '')
        call = getattr(client, request.method.lower())
        body = request.body or b''
        # The client's own headers, as a real server would see them.
        headers = {name: value for name, value in request.headers.items()
                   if name.lower() not in ('content-type', 'content-length', 'host')}
        response = (call(target, headers=headers) if request.method in ('GET', 'DELETE')
                    else call(target, body, content_type='application/json',
                              headers=headers))
        return response.status_code, dict(response.headers), response.content
    return reply


def asgi(store):
    # The default run_sync: each handler call in a thread, as in production.
    application = asgi_app(Catalogo, {'Producto': store}, anonymous=True, actions=ACTIONS)
    return asgi_reply(application, MOUNT)


def fastapi_server(store):
    from fastapi import FastAPI

    from remote_framework.fastapi import contract_router
    application = FastAPI()
    application.include_router(
        contract_router(Catalogo, {'Producto': store}, anonymous=True, actions=ACTIONS),
        prefix=MOUNT)
    # Mounted by include_router's prefix, not by a root_path.
    return asgi_reply(application, '')


def asgi_reply(application, root):
    def reply(request):
        url = urlsplit(request.url)
        body = request.body or b''
        body = body.encode() if isinstance(body, str) else body
        scope = {'type': 'http', 'method': request.method, 'path': url.path,
                 'root_path': root, 'query_string': url.query.encode(),
                 'scheme': url.scheme, 'server': (url.hostname, url.port or 80),
                 'headers': [(k.lower().encode(), v.encode())
                             for k, v in request.headers.items()]}
        sent = []

        async def receive():
            return {'type': 'http.request', 'body': body, 'more_body': False}

        async def send(message):
            sent.append(message)

        asyncio.run(application(scope, receive, send))
        headers = {k.decode(): v.decode() for k, v in sent[0]['headers']}
        return sent[0]['status'], headers, sent[1]['body']
    return reply


def wsgi(store):
    application = wsgi_app(Catalogo, {'Producto': store}, anonymous=True, actions=ACTIONS)

    def reply(request):
        url = urlsplit(request.url)
        body = request.body or b''
        body = body.encode() if isinstance(body, str) else body
        environ = {'REQUEST_METHOD': request.method, 'SCRIPT_NAME': MOUNT,
                   'PATH_INFO': url.path[len(MOUNT):], 'QUERY_STRING': url.query,
                   'wsgi.input': io.BytesIO(body), 'CONTENT_LENGTH': str(len(body)),
                   'wsgi.url_scheme': url.scheme, 'SERVER_NAME': url.hostname,
                   'SERVER_PORT': str(url.port or 80)}
        for name, value in request.headers.items():
            key = name.upper().replace('-', '_')
            environ[key if key in ('CONTENT_TYPE', 'CONTENT_LENGTH')
                    else f'HTTP_{key}'] = value
        started = {}

        def start_response(status, headers):
            started['status'], started['headers'] = int(status.split()[0]), dict(headers)

        content = b''.join(application(environ, start_response))
        return started['status'], started['headers'], content
    return reply


FAKE = 'fake'      # not a server at all: the contract's fake, in process


def sqlalchemy_store():
    """The same rows in a SQLAlchemy table, on its own in-memory SQLite."""
    import sqlalchemy as sa
    from sqlalchemy.pool import StaticPool

    from remote_framework.sqlalchemy_store import SQLAlchemyStore

    # One connection shared by every thread: the ASGI door runs the store in
    # a worker thread, and an in-memory database is per connection.
    engine = sa.create_engine('sqlite://', poolclass=StaticPool,
                              connect_args={'check_same_thread': False})
    metadata = sa.MetaData()
    table = sa.Table(
        'productos', metadata,
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('sku', sa.String(20), unique=True, nullable=False),
        sa.Column('nombre', sa.String(100), nullable=False),
        # SQLite keeps a Numeric as a float: fine for these fifteen digits.
        sa.Column('precio', sa.Numeric(20, 10, asdecimal=True), nullable=False),
        sa.Column('stock', sa.Integer, nullable=True),
        sa.Column('activo', sa.Boolean, nullable=False),
        sa.Column('alta', sa.DateTime, nullable=False),    # UTC, no time zone
        sa.Column('estado', sa.String(10), nullable=False),
        sa.Column('etiquetas', sa.JSON, nullable=False),
        sa.Column('envio', sa.JSON, nullable=True))
    metadata.create_all(engine)
    store = SQLAlchemyStore(Catalogo.Producto, table, engine)
    for row in rows():
        store.create(row)
    return store

SERVERS = {
    FAKE: None,
    'drf+django': lambda settings: drf(settings),
    'asgi+memory': lambda settings: asgi(MemoryStore(PRODUCTO, rows())),
    'wsgi+memory': lambda settings: wsgi(MemoryStore(PRODUCTO, rows())),
    'wsgi+django': lambda settings: wsgi(DjangoStore(PRODUCTO, Tabla.objects.all())),
    'wsgi+sqlalchemy': lambda settings: wsgi(sqlalchemy_store()),
    'fastapi+memory': lambda settings: fastapi_server(MemoryStore(PRODUCTO, rows())),
    'fastapi+sqlalchemy': lambda settings: fastapi_server(sqlalchemy_store()),
    'asgi+sqlalchemy': lambda settings: asgi(sqlalchemy_store()),
    # Not asgi+django: the ASGI door runs a store in a worker thread, whose
    # database connection cannot see the rows of the test's transaction on
    # an in-memory SQLite. The door is the same code over any store (covered
    # with memory here), and the two stores are compared query by query in
    # tests/integration/test_conformance.py.
}


def _by_framework(name):
    """The FastAPI servers run in CI's FastAPI job, the rest in the Django one (ADR-035)."""
    marks = [pytest.mark.fastapi] if name.startswith('fastapi+') else []
    return pytest.param(name, marks=marks, id=name)


@pytest.fixture(params=[_by_framework(name) for name in sorted(SERVERS)])
def server(request, db, settings):
    settings.USE_TZ = True
    if request.param == FAKE:
        # The plan's acceptance test for task 2.5: the fake passes the same
        # exam as the servers it stands in for.
        Remoto.objects.reset_backend()
        catalogo = fake(Catalogo, seed={'Producto': rows()}, actions=ACTIONS).attach(Remoto)
        yield catalogo
        catalogo.detach()
        return
    for row in rows():
        Tabla.objects.create(**row)
    reply = SERVERS[request.param](settings)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as wire:
        for method in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE'):
            wire.add_callback(getattr(responses, method), re.compile(re.escape(BASE)),
                              callback=reply)
        Remoto.objects.reset_backend()
        yield wire
    Remoto.objects.reset_backend()


def skus(queryset):
    return [item.sku for item in queryset]


# --- what every server has to agree on ------------------------------------------

READS = {
    'all, across pages': (lambda: skus(Remoto.objects.order_by('id')),
                          ['A-1', 'A-2', 'B-1', 'B-2', 'C-1']),
    'a filter': (lambda: skus(Remoto.objects.filter(sku__startswith='B').order_by('id')),
                 ['B-1', 'B-2']),
    'in': (lambda: skus(Remoto.objects.filter(id__in=[1, 4, 5]).order_by('id')),
           ['A-1', 'B-2', 'C-1']),
    'a decimal comparison': (
        lambda: skus(Remoto.objects.filter(precio__lt=Decimal('0.5')).order_by('precio')),
        ['C-1', 'B-1']),
    'a boolean': (lambda: skus(Remoto.objects.filter(activo=False).order_by('id')),
                  ['A-2', 'C-1']),
    'null': (lambda: skus(Remoto.objects.filter(stock=None)), ['A-2']),
    'exclude over a null keeps it, as the ORM does': (
        lambda: skus(Remoto.objects.exclude(stock__gt=5).order_by('id')),
        ['A-2', 'B-1', 'B-2']),
    'a date-time': (
        lambda: skus(Remoto.objects.filter(
            alta__gte=datetime.datetime(2024, 1, 4, tzinfo=UTC)).order_by('id')),
        ['B-2', 'C-1']),
    'search': (lambda: skus(Remoto.objects.filter(nombre__icontains='tuerca').order_by('id')),
               ['A-2', 'B-2']),
    'ordering, reversed': (lambda: skus(Remoto.objects.order_by('-precio'))[:3],
                           ['A-1', 'B-2', 'A-2']),
    'a slice spanning pages': (lambda: skus(Remoto.objects.order_by('id')[1:4]),
                               ['A-2', 'B-1', 'B-2']),
    'count': (lambda: Remoto.objects.filter(activo=True).count(), 3),
    'get': (lambda: Remoto.objects.get(sku='C-1').nombre, 'Clavo'),
    'an enumeration': (lambda: skus(Remoto.objects.filter(estado='cerrado').order_by('id')),
                       ['A-1', 'B-1']),
    'an enumeration, in': (
        lambda: skus(Remoto.objects.filter(estado__in=['cerrado']).order_by('id')),
        ['A-1', 'B-1']),
    'a list comes back whole': (lambda: Remoto.objects.get(sku='A-1').etiquetas,
                                ['acero', 'm8']),
}


@pytest.mark.parametrize('name', sorted(READS))
def test_every_server_reads_alike(server, name):
    query, expected = READS[name]

    assert query() == expected


def test_every_server_writes_alike(server):
    created = Remoto.objects.create(sku='D-1', nombre='Perno', precio=Decimal('1.25'),
                                    stock=None, alta=datetime.datetime(2024, 5, 1, tzinfo=UTC))
    assert created.id == 6

    created.stock = 7
    created.save(update_fields=['stock'])
    assert Remoto.objects.get(sku='D-1').stock == 7

    Remoto.objects.get(sku='A-1').delete()
    assert skus(Remoto.objects.order_by('id')) == ['A-2', 'B-1', 'B-2', 'C-1', 'D-1']


def test_every_server_refuses_alike(server):
    from remote_framework.exceptions import RemoteAPIError
    with pytest.raises(RemoteAPIError) as caught:
        list(Remoto.objects.filter(nombre='Clavo'))     # nombre has no exact lookup

    assert caught.value.status_code == 400


def test_every_server_refuses_a_value_outside_the_enumeration(server):
    from remote_framework.exceptions import RemoteAPIError
    with pytest.raises(RemoteAPIError) as caught:
        list(Remoto.objects.filter(estado='perdido'))

    assert caught.value.status_code == 400


def test_every_server_refuses_a_value_outside_its_bounds(server):
    # ADR-027: the bound is the contract's, so no server needs telling.
    from remote_framework.exceptions import RemoteValidationError
    with pytest.raises(RemoteValidationError) as caught:
        Remoto.objects.create(sku='F-1', nombre='Grapa', precio=Decimal('1'), stock=-1,
                              alta=datetime.datetime(2024, 5, 2, tzinfo=UTC))

    assert caught.value.status_code == 400
    assert 'less than its minimum of 0' in caught.value.error_dict['stock'][0]
    # A filter is a question, not a write: below the bound it matches nothing.
    assert list(Remoto.objects.filter(stock__gt=-5).values_list('sku', flat=True)) == [
        'A-1', 'B-1', 'B-2', 'C-1']


def test_every_server_answers_a_repeated_write_once(server):
    # ADR-028: a retry under the same Idempotency-Key gets the first answer,
    # whichever door served it, and the record is created once.
    backend = Remoto.objects.get_backend()
    body = {'sku': 'G-1', 'nombre': 'Grapa', 'precio': '0.20', 'stock': 1,
            'alta': '2024-05-02T00:00:00Z'}
    first, again = (backend.request('POST', 'productos/', json=body,
                                    headers={'Idempotency-Key': 'alta-g-1'})
                    for _ in range(2))

    assert first == again
    assert skus(Remoto.objects.filter(sku__startswith='G')) == ['G-1']


def test_every_server_reads_a_repeated_in_member_by_member(server):
    # H-17: how a member with a comma in it travels, unsplit.
    backend = Remoto.objects.get_backend()
    backend.request('POST', 'productos/', json={
        'sku': 'G,1', 'nombre': 'Grapa', 'precio': '0.20', 'alta': '2024-05-02T00:00:00Z'})
    found = backend.request('GET', 'productos/', params={'sku__in': ['G,1', 'A-1']})

    assert sorted(row['sku'] for row in found['results']) == ['A-1', 'G,1']


def test_every_server_stores_and_answers_a_message(server):
    # ADR-030: whole, with the defaults of its own fields filled, back in its
    # wire form from a JSON column, a dict or a Django JSONField.
    created = Remoto.objects.create(sku='M-1', nombre='Grapa', precio=Decimal('1'),
                                    alta=datetime.datetime(2024, 5, 2, tzinfo=UTC),
                                    envio={'calle': 'Sol 2'})
    assert created.envio == {'calle': 'Sol 2', 'cp': None}
    assert Remoto.objects.get(sku='M-1').envio == {'calle': 'Sol 2', 'cp': None}
    assert Remoto.objects.get(sku='A-1').envio == {'calle': 'Mayor 1', 'cp': '28001'}
    assert Remoto.objects.get(sku='A-2').envio is None


def test_every_server_judges_a_message_field_by_field(server):
    from remote_framework.exceptions import RemoteValidationError
    with pytest.raises(RemoteValidationError) as caught:
        Remoto.objects.create(sku='M-2', nombre='Grapa', precio=Decimal('1'),
                              alta=datetime.datetime(2024, 5, 2, tzinfo=UTC),
                              envio={'calle': '', 'cp': '5'})
    problem = caught.value.error_dict['envio'][0]
    assert 'calle: shorter than its min_length of 1' in problem
    assert 'cp: not a match for its pattern' in problem


def test_every_server_answers_an_action_with_a_message(server):
    pk = Remoto.objects.get(sku='A-2').id
    assert Remoto.objects.raw('productos/1/destino/', method='POST', json={}) == {
        'calle': 'Mayor 1', 'cp': '28001'}
    assert Remoto.objects.raw(f'productos/{pk}/destino/', method='POST', json={}) == {
        'calle': 'Recogida en tienda', 'cp': None}


def json_store(name):
    """``(store, write)``: a store whose messages live in a JSON column, and a
    way to put a value in that column behind the store's back."""
    if name == 'django':
        for row in rows():
            Tabla.objects.create(**row)

        def write(sku, envio):
            Tabla.objects.filter(sku=sku).update(envio=envio)
        return DjangoStore(PRODUCTO, Tabla.objects.all()), write
    import sqlalchemy as sa
    store = sqlalchemy_store()

    def write(sku, envio):
        with store.engine.begin() as connection:
            connection.execute(sa.update(store.table).where(
                store.table.c.sku == sku).values(envio=envio))
    return store, write


@pytest.mark.parametrize('name', ['django', 'sqlalchemy'])
def test_a_json_store_reads_a_message_written_before_a_field_existed(db, settings, name):
    # A column keeps the shape it was written in. A field added to the message
    # since (compatible: optional, ADR-007) is read as its null, so that an
    # implementation can read every declared field without a KeyError.
    settings.USE_TZ = True
    store, write = json_store(name)
    write('A-1', {'calle': 'Vieja 3'})
    handler = ResourceHandler(PRODUCTO, store, actions={
        'cerrar': cerrar,
        'destino': lambda record: Direccion(calle=record['envio']['calle'],
                                            cp=record['envio']['cp'] or '00000'),
        'contar': contar})

    assert handler.get('1')['envio'] == {'calle': 'Vieja 3', 'cp': None}
    assert handler.act('1', 'destino', {}) == {'calle': 'Vieja 3', 'cp': '00000'}


@pytest.mark.parametrize('name', ['django', 'sqlalchemy'])
def test_a_json_store_leaves_a_message_out_of_the_expected_condition(db, settings, name):
    # JSON has no portable equality: the same object written with its keys in
    # another order is a different text, and the write would be a false
    # conflict. Only the scalar fields around it are compared.
    settings.USE_TZ = True
    store, write = json_store(name)
    write('A-1', {'cp': '28001', 'calle': 'Mayor 1'})

    store.update(1, {'nombre': 'Otro'},
                 expected={'nombre': 'Tornillo', 'envio': {'calle': 'Mayor 1', 'cp': '28001'}})
    assert store.get(1)['nombre'] == 'Otro'


def test_every_server_stores_a_list_and_the_defaults(server):
    created = Remoto.objects.create(sku='E-1', nombre='Grapa', precio=Decimal('0.01'),
                                    stock=1, etiquetas=['inox', 'caja'],
                                    alta=datetime.datetime(2024, 5, 2, tzinfo=UTC))
    fetched = Remoto.objects.get(sku='E-1')

    assert fetched.etiquetas == ['inox', 'caja']
    assert fetched.estado == 'abierto' and created.estado == 'abierto'


def test_every_server_runs_an_action_alike(server):
    from remote_framework.exceptions import RemoteAPIError
    # A hand-written RemoteModel has no action methods; raw() reaches the URL.
    pk = Remoto.objects.get(sku='A-2').id
    after = Remoto.objects.raw(f'productos/{pk}/cerrar/', method='POST',
                               json={'motivo': 'roto'})

    assert after['estado'] == 'cerrado'
    assert Remoto.objects.get(sku='A-2').estado == 'cerrado'
    with pytest.raises(RemoteAPIError) as caught:      # the implementation refuses
        Remoto.objects.raw(f'productos/{pk}/cerrar/', method='POST', json={'motivo': 'x'})
    assert caught.value.status_code == 400
    with pytest.raises(RemoteAPIError) as caught:      # a parameter is missing
        Remoto.objects.raw(f'productos/{pk}/cerrar/', method='POST', json={})
    assert caught.value.status_code == 400


def test_every_server_runs_an_action_on_the_collection_alike(server):
    from remote_framework.exceptions import RemoteAPIError
    assert Remoto.objects.raw('productos/contar/', method='POST',
                              json={'skus': ['A-1', 'B-2', 'Z-9']}) == {'lineas': 3}
    with pytest.raises(RemoteAPIError) as caught:      # fewer than its min_items
        Remoto.objects.raw('productos/contar/', method='POST', json={'skus': []})
    assert caught.value.status_code == 400
    # Any other method is the item's, with the action's name for a key.
    with pytest.raises(RemoteAPIError) as caught:
        Remoto.objects.raw('productos/contar/')
    assert caught.value.status_code == 404
    # And the record's actions are where they were.
    assert Remoto.objects.raw('productos/1/destino/', method='POST', json={})['calle'] \
        == 'Mayor 1'


class AlwaysRunning:
    """An idempotency store in which every key is held by a request still running."""

    def begin(self, key, fingerprint):
        return 'running', None

    def finish(self, key, fingerprint, result):
        pass

    def abandon(self, key):
        pass


@pytest.mark.parametrize('name', sorted(set(SERVERS) - {FAKE}))
def test_every_server_says_when_to_ask_again_for_a_key_still_in_use(name, db, settings):
    # ADR-037, HALLAZGOS_PRODUCCION P-10: the 409 of a key whose first request
    # is still running carries Retry-After, which is what the client's retry
    # policy reads to tell it from a Conflict, whichever door served it.
    settings.USE_TZ = True
    settings.REMOTE_MODEL_IDEMPOTENCY_STORE = f'{__name__}.AlwaysRunning'
    settings.REMOTE_MODEL_IDEMPOTENCY_WAIT = 0
    reply = SERVERS[name](settings)
    request = types.SimpleNamespace(
        method='POST', url=BASE + '/productos/', body=b'{"sku": "G-1"}',
        headers={'Content-Type': 'application/json', 'Idempotency-Key': 'alta-g-1'})
    status, headers, _ = reply(request)
    assert status == 409
    assert {k.lower(): v for k, v in headers.items()}['retry-after'] == '1'
