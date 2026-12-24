"""The client a contract generates, against the contract's fake."""
import asyncio
import datetime
import subprocess
import sys
import textwrap
import typing
import uuid
from decimal import Decimal

import pytest

from remote_framework import Field, Message, Resource, action, contract_of, service
from remote_framework.exceptions import InvalidFilter, RemoteAPIError, RemoteValidationError
from remote_framework.testing import fake

UTC = datetime.timezone.utc


@service(name='catalogo', version='v1')
class Catalogo:
    class Producto(Resource, operations=['list', 'get', 'create', 'update', 'delete'],
                   page_size=2):
        id: int = Field(pk=True, filterable=['in'])
        nombre: str = Field(max_length=50, filterable=['icontains'], orderable=True)
        precio: Decimal = Field(filterable=['lt'], orderable=True)
        alta: datetime.datetime = Field(read_only=True)
        lote: uuid.UUID | None

        @action(idempotent=True)
        def rebajar(self, porcentaje: int) -> 'Producto': ...  # noqa: F821 -- read by name

        @action()
        def avisar(self) -> None: ...

    class Etiqueta(Resource):
        slug: str = Field(pk=True, read_only=False)


MOMENT = datetime.datetime(2024, 1, 1, 9, 30, tzinfo=UTC)
SEED = {'Producto': [
    {'id': 1, 'nombre': 'Tornillo', 'precio': Decimal('9.99'), 'alta': MOMENT,
     'lote': uuid.UUID(int=1)},
    {'id': 2, 'nombre': 'Tuerca', 'precio': Decimal('0.50'), 'alta': MOMENT, 'lote': None},
    {'id': 3, 'nombre': 'Tuerca ciega', 'precio': Decimal('0.75'), 'alta': MOMENT,
     'lote': None},
]}


def rebajar(record, porcentaje):
    return {'precio': record['precio'] * (100 - porcentaje) / 100}


@pytest.fixture
def catalogo():
    return fake(Catalogo, seed=SEED, generate={'Producto': {'alta': lambda: MOMENT}},
                actions={'Producto': {'rebajar': rebajar, 'avisar': lambda record: None}})


@pytest.fixture
def remote(catalogo):
    return catalogo.client()


class TestRecordsAreTheDeclaration:
    def test_a_record_is_an_instance_of_the_resource(self, remote):
        producto = remote.Producto.get(1)

        assert isinstance(producto, Catalogo.Producto)

    def test_values_come_back_as_their_types(self, remote):
        producto = remote.Producto.get(1)

        assert producto.precio == Decimal('9.99')
        assert producto.alta == MOMENT
        assert producto.lote == uuid.UUID(int=1)

    def test_a_query_reads_like_the_orm_across_pages(self, remote):
        found = remote.Producto.objects.filter(nombre__icontains='tuerca').order_by('-precio')

        assert [p.id for p in found] == [3, 2]
        assert remote.Producto.objects.count() == 3


class TestTheContractIsCheckedBeforeTheRequest:
    def test_an_undeclared_filter_never_leaves(self, catalogo, remote):
        with pytest.raises(InvalidFilter, match='nombre__startswith: not a filter'):
            list(remote.Producto.objects.filter(nombre__startswith='T'))

        assert catalogo.calls == []

    def test_an_undeclared_ordering_never_leaves(self, catalogo, remote):
        with pytest.raises(InvalidFilter, match='cannot be ordered by alta'):
            list(remote.Producto.objects.order_by('alta'))

        assert catalogo.calls == []

    def test_an_operation_the_contract_does_not_allow_never_leaves(self, catalogo, remote):
        with pytest.raises(InvalidFilter, match="does not allow 'create'"):
            remote.Etiqueta.create(slug='x')

        assert catalogo.calls == []

    @pytest.mark.parametrize('write', [
        lambda c: c.Producto.create(nombre='Clavo', precio=Decimal(1), prezio=2),
        lambda c: c.Producto.objects.create(nombre='Clavo', precio=Decimal(1), prezio=2),
        lambda c: c.Producto.update(1, prezio=2),
    ])
    def test_a_name_no_field_has_never_leaves(self, catalogo, remote, write):
        with pytest.raises(RemoteValidationError, match='prezio') as caught:
            write(remote)

        assert caught.value.status_code is None
        assert caught.value.error_dict == {'prezio': ['not a field of Producto']}
        assert catalogo.calls == []

    def test_an_empty_in_is_answered_without_a_request(self, catalogo, remote):
        assert list(remote.Producto.objects.filter(id__in=[])) == []
        assert catalogo.calls == []


class TestWriting:
    def test_create_update_delete(self, catalogo, remote):
        created = remote.Producto.create(nombre='Clavo', precio=Decimal('0.05'))
        assert created.id == 4 and created.precio == Decimal('0.05')

        changed = remote.Producto.update(4, precio=Decimal('0.06'))
        assert changed.precio == Decimal('0.06')

        remote.Producto.delete(4)
        with pytest.raises(RemoteAPIError) as caught:
            remote.Producto.get(4)
        assert caught.value.status_code == 404


class TestActions:
    def test_an_action_returns_the_record_after_it(self, remote):
        assert remote.Producto.rebajar(1, porcentaje=10).precio == Decimal('8.991')

    def test_an_idempotent_action_carries_a_key_and_another_does_not(self, catalogo, remote):
        remote.Producto.rebajar(1, porcentaje=10)
        remote.Producto.avisar(1)

        keyed, plain = catalogo.calls[-2:]
        assert keyed.path == '/v1/productos/1/rebajar/' and 'Idempotency-Key' in keyed.headers
        assert 'Idempotency-Key' not in plain.headers

    def test_an_action_called_on_a_record_of_the_client_is_sent(self, catalogo, remote):
        # A record of the client is a RemoteModel bound to its
        # backend, so the declared method acts on it instead of running `...`.
        record = remote.Producto.get(1)

        assert record.rebajar(porcentaje=10) is record
        assert record.precio == Decimal('8.991')
        assert remote.Producto.get(1).precio == Decimal('8.991')

    def test_an_action_called_on_a_plain_record_says_how_instead_of_doing_nothing(
            self, catalogo, remote):
        # A record built from the declaration is not bound to any service.
        # Its body is `...`: run, it returned None and sent nothing, and the
        # write the caller thought it made was lost without a word.
        record = Catalogo.Producto(**remote.Producto.get(1).as_dict())
        before = len(catalogo.calls)

        with pytest.raises(TypeError, match=r'client\.Producto\.rebajar\(<pk>, \.\.\.\)'):
            record.rebajar(porcentaje=10)
        assert len(catalogo.calls) == before
        assert remote.Producto.get(1).precio == Decimal('9.99')

    def test_wrong_parameters_never_leave(self, catalogo, remote):
        with pytest.raises(InvalidFilter, match='missing: porcentaje'):
            remote.Producto.rebajar(1)

        assert catalogo.calls == []


class TestValueConstraints:
    """What the contract rules out never leaves, and fails as the service would."""

    @service(name='almacen', version='v1')
    class Almacen:
        class Existencia(Resource, operations=['get', 'create', 'update']):
            sku: str = Field(pk=True, read_only=False, pattern=r'^[A-Z]{3}-[0-9]+$')
            cantidad: int = Field(ge=0)
            estado: typing.Literal['activa', 'baja'] = Field(default='activa')
            reservada: int = Field(read_only=True, initial=0)

            @action()
            def reservar(self, cantidad: typing.Annotated[int, Field(ge=1)]) -> None: ...

    @pytest.fixture
    def almacen(self):
        return fake(self.Almacen, seed={'Existencia': [
            {'sku': 'TRN-1', 'cantidad': 3, 'estado': 'activa', 'reservada': 0}]},
            actions={'Existencia': {'reservar': lambda record, cantidad: None}})

    @pytest.mark.parametrize('call, field', [
        (lambda c: c.Existencia.create(sku='TRN-2', cantidad=-1), 'cantidad'),
        (lambda c: c.Existencia.create(sku='trn-2', cantidad=1), 'sku'),
        (lambda c: c.Existencia.create(sku='TRN-2', cantidad=1, estado='rota'), 'estado'),
        (lambda c: c.Existencia.update('TRN-1', cantidad=-1), 'cantidad'),
        (lambda c: c.Existencia.reservar('TRN-1', cantidad=0), 'cantidad'),
    ])
    def test_a_value_the_contract_rules_out_never_leaves(self, almacen, call, field):
        with pytest.raises(RemoteValidationError) as caught:
            call(almacen.client())

        assert list(caught.value.error_dict) == [field]
        assert caught.value.status_code is None     # nothing was sent
        assert almacen.calls == []

    def test_the_service_refuses_it_in_the_same_shape(self, almacen):
        # Caught here or there, the caller handles one exception and one dict.
        backend = almacen.client().Existencia._backend
        with pytest.raises(RemoteValidationError) as caught:
            backend.request('POST', 'v1/existencias/', json={'sku': 'TRN-2', 'cantidad': -1})
        assert list(caught.value.error_dict) == ['cantidad']

    def test_a_read_only_value_is_not_judged_since_the_service_ignores_it(self, almacen):
        created = almacen.client().Existencia.create(sku='TRN-2', cantidad=1, reservada=-9)
        assert created.reservada == 0

    def test_a_value_of_another_type_is_left_for_the_service(self, almacen):
        # The client judges what the contract can judge on its own types;
        # the service refuses the rest, in its own words.
        with pytest.raises(RemoteValidationError) as caught:
            almacen.client().Existencia.create(sku='TRN-2', cantidad='muchas')
        assert caught.value.status_code == 400 and len(almacen.calls) == 1


class Renglon(Message):
    producto: int
    cantidad: int = Field(ge=1)
    precio: Decimal = Field(default=Decimal('0'))


class Recibo(Message):
    total: Decimal
    renglones: list[Renglon]


class TestMessages:
    """Answered as instances of the declared Message, judged before leaving."""

    @service(name='ventas', version='v1')
    class Ventas:
        class Pedido(Resource, operations=['get', 'create']):
            id: int = Field(pk=True)
            renglones: list[Renglon]

            @action()
            def cobrar(self, propina: Renglon | None = None) -> Recibo: ...

    @pytest.fixture
    def ventas(self):
        def cobrar(record, propina):
            lines = record['renglones'] + ([propina] if propina else [])
            return {'total': sum(r['precio'] * r['cantidad'] for r in lines),
                    'renglones': lines}
        return fake(self.Ventas, actions={'Pedido': {'cobrar': cobrar}})

    def test_a_record_holds_instances_of_the_declared_message(self, ventas):
        pedidos = ventas.client().Pedido
        created = pedidos.create(renglones=[Renglon(producto=1, cantidad=2,
                                                    precio=Decimal('1.25'))])
        line = pedidos.get(created.id).renglones[0]
        assert type(line) is Renglon
        assert (line.cantidad, line.precio) == (2, Decimal('1.25'))

    def test_a_dict_is_sent_as_well_as_an_instance(self, ventas):
        created = ventas.client().Pedido.create(renglones=[{'producto': 1, 'cantidad': 1}])
        assert created.renglones == [Renglon(producto=1, cantidad=1)]

    def test_an_action_answers_an_instance_of_its_message(self, ventas):
        pedidos = ventas.client().Pedido
        pk = pedidos.create(renglones=[Renglon(producto=1, cantidad=2, precio=Decimal(3))]).id
        recibo = pedidos.cobrar(pk, propina=Renglon(producto=9, cantidad=1, precio=Decimal(1)))

        assert type(recibo) is Recibo
        assert recibo.total == Decimal(7) and [r.producto for r in recibo.renglones] == [1, 9]

    def test_what_a_message_rules_out_never_leaves(self, ventas):
        with pytest.raises(RemoteValidationError) as caught:
            ventas.client().Pedido.create(renglones=[Renglon(producto=1, cantidad=1),
                                                     {'producto': 1, 'cantidad': 0}])
        assert caught.value.status_code is None and ventas.calls == []
        assert caught.value.error_dict == {
            'renglones': ['element 1: cantidad: less than its minimum of 1 (ge)']}

    def test_a_contract_read_from_openapi_answers_the_class_that_says_the_same(self, ventas):
        from remote_framework.client import client
        from remote_framework.openapi import from_openapi, to_openapi
        read = from_openapi(to_openapi(contract_of(self.Ventas)))
        pedidos = client(read, backend=ventas.client().backend).Pedido
        line = pedidos.create(renglones=[{'producto': 1, 'cantidad': 3}]).renglones[0]
        assert type(line) is Renglon

    def test_a_message_nobody_declared_is_a_plain_value(self):
        # Read from a document with no class behind it.
        from remote_framework.client import _from_wire
        from remote_framework.contract import FieldSpec, MessageSpec
        suelto = MessageSpec(name='Suelto', fields=[FieldSpec(name='n', type=int)])
        value = _from_wire(FieldSpec(name='x', type=suelto), {'n': 3})
        assert (type(value).__name__, value.n, value.as_dict()) == ('Suelto', 3, {'n': 3})
        assert repr(value) == '<Suelto>' and value == _from_wire(
            FieldSpec(name='x', type=suelto), {'n': 3})


class TestAMemberWithAComma:
    """The generated client sends it repeated, and the server reads it so."""

    def test_it_is_found(self):
        @service(name='almacen', version='v1')
        class Almacen:
            class Existencia(Resource, operations=['list']):
                sku: str = Field(pk=True, read_only=False, filterable=True)

        almacen = fake(Almacen, seed={'Existencia': [{'sku': 'A,1'}, {'sku': 'B'},
                                                     {'sku': 'C'}]})
        existencias = almacen.client().Existencia
        assert sorted(e.sku for e in existencias.objects.filter(sku__in=['A,1', 'B'])) == ['A,1', 'B']
        assert [e.sku for e in existencias.objects.filter(sku__in=['A,1'])] == ['A,1']
        assert almacen.calls[0].query.count('sku__in=') == 2

        import asyncio
        pytest.importorskip('httpcore')
        awaited = almacen.async_client().Existencia

        async def scenario():
            return [e.sku async for e in awaited.objects.filter(sku__in=['A,1'])]

        assert asyncio.run(scenario()) == ['A,1']


class TestACallersIdempotencyKey:
    """A key of the caller's makes any write safe to send again."""

    @service(name='almacen', version='v1')
    class Almacen:
        class Existencia(Resource, operations=['get', 'create']):
            sku: str = Field(pk=True, read_only=False)
            cantidad: int = Field(ge=0)
            reservada: int = Field(read_only=True, initial=0)

            @action()
            def reservar(self, cantidad: int) -> 'Existencia': ...  # noqa: F821

    @pytest.fixture
    def almacen(self):
        return fake(self.Almacen, seed={'Existencia': [
            {'sku': 'TRN-1', 'cantidad': 9, 'reservada': 0}]},
            actions={'Existencia': {'reservar': lambda record, cantidad: {
                'reservada': record['reservada'] + cantidad}}})

    def test_it_travels_as_the_header(self, almacen):
        existencias = almacen.client().Existencia
        existencias.reservar('TRN-1', cantidad=2, idempotency_key='pedido-7')
        existencias.create(sku='TRN-2', cantidad=1, idempotency_key='alta-2')

        assert [call.headers.get('Idempotency-Key') for call in almacen.calls] == [
            'pedido-7', 'alta-2']

    def test_an_action_that_is_not_idempotent_sends_none_of_its_own(self, almacen):
        almacen.client().Existencia.reservar('TRN-1', cantidad=2)
        assert 'Idempotency-Key' not in almacen.calls[0].headers

    def test_a_repeat_from_the_callers_own_code_reserves_once(self, almacen):
        existencias = almacen.client().Existencia
        for _ in range(2):
            existencias.reservar('TRN-1', cantidad=2, idempotency_key='pedido-7')
        assert existencias.get('TRN-1').reservada == 2

    def test_a_lost_answer_is_retried_and_reserves_once(self, almacen):
        # The answer to the first request never arrives; the policy retries
        # the POST because it carries a key, and the service answers the
        # repeat with the reservation it already made.
        from remote_framework.pipeline import TransportTimeout
        existencias = almacen.client().Existencia
        backend = existencias._backend
        real, lost = backend.transport, []

        class LosesTheFirstAnswer:
            def send(self, effect):
                response = real.send(effect)
                if not lost:
                    lost.append(effect)
                    raise TransportTimeout('read timed out')
                return response

            def __getattr__(self, name):
                return getattr(real, name)

        backend.transport = LosesTheFirstAnswer()
        backend.max_retries, backend.retry_backoff = 1, 0     # the fake retries nothing
        answer = existencias.reservar('TRN-1', cantidad=2, idempotency_key='pedido-7')

        assert answer.reservada == 2 and len(almacen.calls) == 2
        assert existencias.get('TRN-1').reservada == 2

    def test_no_field_or_parameter_can_take_its_name(self):
        from remote_framework.exceptions import ContractError
        with pytest.raises(ContractError, match="the write's Idempotency-Key"):
            class Existencia(Resource):
                sku: str = Field(pk=True, read_only=False)
                idempotency_key: str


def test_a_script_with_no_django_installed_queries_a_real_server():
    # A WSGI server on a real
    # socket, a generated client over the real HTTP backend, and Django made
    # unimportable in the whole process.
    script = textwrap.dedent('''
        import sys, threading
        sys.modules['django'] = None
        from decimal import Decimal
        from wsgiref.simple_server import WSGIRequestHandler, make_server

        from remote_framework import Field, Resource, contract_of, service
        from remote_framework.backends.http import HttpBackend
        from remote_framework.client import client
        from remote_framework.config import RemoteSettings
        from remote_framework.handler import MemoryStore
        from remote_framework.wsgi import wsgi_app

        @service(name='taller', version='v1')
        class Taller:
            class Pieza(Resource, operations=['list', 'get', 'create']):
                id: int = Field(pk=True)
                nombre: str = Field(filterable=['icontains'])
                precio: Decimal

        store = MemoryStore(contract_of(Taller).resource('Pieza'),
                            [{'id': 1, 'nombre': 'eje', 'precio': Decimal('2.50')}])

        class Quiet(WSGIRequestHandler):
            def log_message(self, *args):
                pass

        httpd = make_server('127.0.0.1', 0, wsgi_app(Taller, {'Pieza': store},
                                                     anonymous=True),
                            handler_class=Quiet)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        backend = HttpBackend(
            base_url=f'http://127.0.0.1:{httpd.server_port}', max_retries=0,
            config=RemoteSettings(REMOTE_MODEL_SECURITY_PROFILE='dev'))
        taller = client(Taller, backend=backend)

        taller.Pieza.create(nombre='tuerca', precio=Decimal('0.10'))
        found = list(taller.Pieza.objects.filter(nombre__icontains='e'))
        assert [p.nombre for p in found] == ['eje', 'tuerca'], found
        assert found[0].precio == Decimal('2.50')
        assert 'django' not in [m.split('.')[0] for m in sys.modules if sys.modules[m]]
        httpd.shutdown()
        print('ok')
    ''')
    result = subprocess.run([sys.executable, '-c', script], capture_output=True,
                            text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'ok'


class TestDeprecation:
    def test_using_a_deprecated_field_warns_once(self):
        import warnings

        from remote_framework.client import _WARNED

        @service(name='tienda', version='v1')
        class Tienda:
            class Producto(Resource, operations=['list', 'create']):
                id: int = Field(pk=True)
                coste: int = Field(filterable=True, deprecated='use precio_neto')

        _WARNED.clear()
        remote = fake(Tienda).client()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            list(remote.Producto.objects.filter(coste=1))
            list(remote.Producto.objects.filter(coste=2))

        messages = [str(w.message) for w in caught if w.category is DeprecationWarning]
        assert messages == ['Producto.coste is deprecated: use precio_neto']


def test_a_deprecated_server_is_reported_once_per_host(monkeypatch, caplog):
    import ipaddress
    import warnings

    import responses as responses_lib

    from remote_framework.backends import http
    from remote_framework.backends.http import HttpBackend
    from tests.models import FakeProduct

    monkeypatch.setattr('remote_framework.security.resolve_hostname',
                        lambda hostname, use_cache=True: [ipaddress.ip_address('93.184.216.34')])
    http._DEPRECATIONS_SEEN.clear()
    with responses_lib.RequestsMock() as wire, warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        wire.add(responses_lib.GET, 'https://viejo.test/api/products/',
                 json={'count': 0, 'results': []},
                 headers={'Deprecation': 'true', 'Sunset': 'Wed, 30 Jun 2027 00:00:00 GMT'})
        backend = HttpBackend(base_url='https://viejo.test/api', max_retries=0)
        backend.list(FakeProduct)
        backend.list(FakeProduct)

    found = [w for w in caught if w.category is DeprecationWarning]
    assert len(found) == 1 and '2027' in str(found[0].message)


class TestAsync:
    """The same queries, awaited, over the same fake."""

    def test_async_for_and_the_django_async_names(self, catalogo):
        import asyncio
        pytest.importorskip('httpcore')
        remote = catalogo.async_client()

        async def scenario():
            found = [p.id async for p in
                     remote.Producto.objects.filter(nombre__icontains='tuerca').order_by('-precio')]
            return (found, await remote.Producto.objects.acount(),
                    (await remote.Producto.objects.filter(id__in=[2]).aget()).nombre,
                    await remote.Producto.objects.filter(id__in=[]).aexists(),
                    (await remote.Producto.aget(1)).precio,
                    (await remote.Producto.acreate(nombre='Clavo', precio=Decimal('1'))).id)

        assert asyncio.run(scenario()) == ([3, 2], 3, 'Tuerca', False, Decimal('9.99'), 4)

    def test_the_contract_is_checked_before_an_awaited_request_too(self, catalogo):
        import asyncio
        pytest.importorskip('httpcore')
        remote = catalogo.async_client()

        async def scenario():
            return [p async for p in remote.Producto.objects.filter(nombre__startswith='T')]

        with pytest.raises(InvalidFilter):
            asyncio.run(scenario())
        assert catalogo.calls == []

    def test_a_synchronous_backend_says_so(self, remote):
        import asyncio

        async def scenario():
            return await remote.Producto.objects.acount()

        with pytest.raises(TypeError, match='is synchronous'):
            asyncio.run(scenario())

    def test_writes_and_actions_are_awaited_through_the_async_transport(self, catalogo):
        # Before, update(), delete() and every action of an async client ran
        # the synchronous methods inherited from HttpBackend: a blocking
        # `requests` call in the event loop, and from a fake's async client a
        # request to the real network instead of to the fake.
        import asyncio
        pytest.importorskip('httpcore')
        remote = catalogo.async_client()

        async def scenario():
            rebajado = await remote.Producto.arebajar(1, porcentaje=10)
            por_nombre = await remote.Producto.aact('rebajar', 2, porcentaje=50)
            nada = await remote.Producto.aavisar(3)
            cambiado = await remote.Producto.aupdate(3, nombre='Arandela')
            await remote.Producto.adelete(3)
            return (rebajado.precio, por_nombre.precio, nada, cambiado.nombre,
                    await remote.Producto.objects.acount())

        assert asyncio.run(scenario()) == (Decimal('8.991'), Decimal('0.25'), None,
                                           'Arandela', 2)
        assert [call.path for call in catalogo.calls][:3] == [
            '/v1/productos/1/rebajar/', '/v1/productos/2/rebajar/', '/v1/productos/3/avisar/']
        assert 'Idempotency-Key' in catalogo.calls[0].headers

    @pytest.mark.parametrize('call', [
        lambda r: r.Producto.update(1, nombre='x'),
        lambda r: r.Producto.delete(1),
        lambda r: r.Producto.rebajar(1, porcentaje=1),
        lambda r: r.Producto.get(1),
        lambda r: list(r.Producto.objects.all()),
    ])
    def test_an_async_backend_refuses_the_synchronous_calls(self, catalogo, call):
        pytest.importorskip('httpcore')
        with pytest.raises(TypeError, match=r'Await a\w+\(\) instead|async for'):
            call(catalogo.async_client())
        assert catalogo.calls == []


class TestTheBackendCarriesTheAction:
    def test_a_backend_only_has_to_implement_act_to_serve_actions(self, catalogo):
        # The client no longer builds a URL for an action: a backend on another
        # transport implements act() instead of pretending to have URLs.
        from remote_framework.client import client
        seen = []

        class Grabadora:
            def act(self, model, pk, action, params):
                seen.append((model.resource.name, pk, action.name, params))
                return None

        remoto = client(Catalogo, backend=Grabadora())
        assert remoto.Producto.avisar(5) is None
        assert seen == [('Producto', 5, 'avisar', {})]


class TestAParameterCalledName:
    def test_an_action_may_have_one(self):
        # It clashed with the client's own argument: a TypeError, with a valid contract.
        @service(name='files', version='v1')
        class Files:
            class File(Resource, operations=['list', 'get']):
                id: int = Field(pk=True)
                title: str

                @action()
                def rename(self, name: str) -> 'Files.File': ...

                @action(on='collection')
                def reserve(self, name: str) -> None: ...

        with fake(Files, seed={'File': [{'id': 1, 'title': 'a'}]}, actions={'File': {
                'rename': lambda record, name: {'title': name},
                'reserve': lambda name: None}}) as files:
            remote = files.client()
            assert remote.File.rename(1, name='b').title == 'b'
            assert remote.File.rename(pk=1, name='c').title == 'c'
            assert remote.File.get(1).rename(name='d').title == 'd'
            assert remote.File.reserve(name='e') is None
            assert asyncio.run(files.async_client().File.arename(1, name='f')).title == 'f'


class TestSearch:
    """The server took `?search=`; the generated client could not send it."""

    @pytest.fixture
    def buscable(self):
        @service(name='libros', version='v1')
        class Libros:
            class Libro(Resource):
                id: int = Field(pk=True)
                titulo: str = Field(max_length=80, searchable=True)
                autor: str = Field(max_length=80, searchable=True)
                anio: int

        return fake(Libros, seed={'Libro': [
            {'id': 1, 'titulo': 'Rayuela', 'autor': 'Cortázar', 'anio': 1963},
            {'id': 2, 'titulo': 'Bestiario', 'autor': 'Cortázar', 'anio': 1951},
            {'id': 3, 'titulo': 'Ficciones', 'autor': 'Borges', 'anio': 1944}]})

    def test_every_word_has_to_appear_in_some_searchable_field(self, buscable):
        remoto = buscable.client()
        assert [b.id for b in remoto.Libro.objects.search('cortázar')] == [1, 2]
        assert [b.id for b in remoto.Libro.objects.search('cortázar').search('rayu')] == [1]
        assert 'search=cort%C3%A1zar+rayu' in buscable.calls[-1].query

    def test_a_resource_with_no_searchable_field_refuses_it_before_the_request(
            self, remote, catalogo):
        with pytest.raises(InvalidFilter, match='no searchable field'):
            remote.Producto.objects.search('x')

    def test_search_written_as_a_filter_is_still_a_filter_that_does_not_exist(
            self, buscable):
        with pytest.raises(InvalidFilter, match='search: not a filter'):
            list(buscable.client().Libro.objects.filter(search='x'))
        assert buscable.calls == []


class TestPing:
    def test_ping_reaches_the_service_through_the_backend(self, remote):
        assert remote.ping() == {'status': 'ok', 'service': 'catalogo', 'version': 'v1'}

    def test_aping_is_awaited(self, catalogo):
        import asyncio
        pytest.importorskip('httpcore')
        assert asyncio.run(catalogo.async_client().aping())['status'] == 'ok'
