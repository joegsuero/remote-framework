"""gRPC, a row of the conformance suite: the same answers as HTTP (task 6.3).

The client is the generated one, the same code on both sides. The reference
is the contract's fake, reached over the real HTTP backend; against it, the
same contract and rows served by the gRPC door over memory and over a
SQLAlchemy table, reached by the gRPC backend. The plan's acceptance test is
exactly this: changing the transport changes no result.

The queries are those of ``test_servers.py``, written for the generated
client; every one has to come back identical, value for value.
"""
import datetime
from decimal import Decimal

import pytest

pytest.importorskip('grpc')

from remote_framework.backends.grpc_backend import GrpcBackend  # noqa: E402
from remote_framework.binding.protobuf import make_lock  # noqa: E402
from remote_framework.client import client  # noqa: E402
from remote_framework.exceptions import (  # noqa: E402
    InvalidFilter,
    RemoteNotFound,
    RemoteValidationError,
)
from remote_framework.grpc_server import grpc_server  # noqa: E402
from remote_framework.handler import MemoryStore  # noqa: E402
from remote_framework.resilience import NullCircuitBreaker  # noqa: E402
from remote_framework.testing import fake  # noqa: E402
from tests.conformance.test_servers import (  # noqa: E402
    ACTIONS,
    PRODUCTO,
    UTC,
    Catalogo,
    rows,
    sqlalchemy_store,
)

LOCK = make_lock(Catalogo)


def over_grpc(store):
    server = grpc_server(Catalogo, {'Producto': store}, '127.0.0.1:0', anonymous=True,
                         actions=ACTIONS, lock=LOCK)
    backend = GrpcBackend(Catalogo, base_url=f'grpc://127.0.0.1:{server.port}', lock=LOCK,
                          auth_method='none', max_retries=0,
                          circuit_breaker=NullCircuitBreaker())
    return client(Catalogo, backend=backend), server


ROWS = {'grpc+memory': lambda: MemoryStore(PRODUCTO, rows()),
        'grpc+sqlalchemy': sqlalchemy_store}


@pytest.fixture(params=sorted(ROWS))
def pair(request):
    """``(reference over HTTP, the same over gRPC)``, each on its own rows."""
    with fake(Catalogo, seed={'Producto': rows()}, actions=ACTIONS) as reference:
        remote, server = over_grpc(ROWS[request.param]())
        yield reference.client(), remote
        remote.backend.close()
        server.stop(0)


def skus(queryset):
    return [item.sku for item in queryset]


READS = {
    'all, across pages': lambda c: skus(c.Producto.objects.order_by('id')),
    'a filter': lambda c: skus(c.Producto.objects.filter(sku__startswith='B').order_by('id')),
    'in': lambda c: skus(c.Producto.objects.filter(id__in=[1, 4, 5]).order_by('id')),
    'in, empty, answered without a request': lambda c: skus(
        c.Producto.objects.filter(id__in=[])),
    'a decimal comparison': lambda c: skus(
        c.Producto.objects.filter(precio__lt=Decimal('0.5')).order_by('precio')),
    'a boolean': lambda c: skus(c.Producto.objects.filter(activo=False).order_by('id')),
    'null': lambda c: skus(c.Producto.objects.filter(stock=None)),
    'exclude over a null keeps it': lambda c: skus(
        c.Producto.objects.exclude(stock__gt=5).order_by('id')),
    'a date-time': lambda c: skus(c.Producto.objects.filter(
        alta__gte=datetime.datetime(2024, 1, 4, tzinfo=UTC)).order_by('id')),
    'search': lambda c: skus(c.Producto.objects.search('tuerca').order_by('id')),
    'icontains': lambda c: skus(
        c.Producto.objects.filter(nombre__icontains='tuerca').order_by('id')),
    'ordering, reversed': lambda c: skus(c.Producto.objects.order_by('-precio'))[:3],
    'a slice spanning pages': lambda c: skus(c.Producto.objects.order_by('id')[1:4]),
    'count': lambda c: c.Producto.objects.filter(activo=True).count(),
    'an enumeration, in': lambda c: skus(
        c.Producto.objects.filter(estado__in=['cerrado']).order_by('id')),
    'whole records, every type': lambda c: [p.as_dict() for p in
                                            c.Producto.objects.order_by('id')],
    'get': lambda c: c.Producto.get(1).as_dict(),
}


@pytest.mark.parametrize('name', sorted(READS))
def test_grpc_reads_what_http_reads(pair, name):
    http, grpc_ = pair
    assert READS[name](grpc_) == READS[name](http)


def test_grpc_writes_what_http_writes(pair):
    results = []
    for c in pair:
        created = c.Producto.create(sku='D-1', nombre='Perno', precio=Decimal('1.25'),
                                    stock=None, alta=datetime.datetime(2024, 5, 1, tzinfo=UTC),
                                    etiquetas=[])
        changed = c.Producto.update(created.id, stock=7, etiquetas=['x'])
        # The mask at work: a PATCH naming one field leaves the others -- a
        # list proto3 cannot tell from an empty one, a nullable field it
        # cannot tell from a null -- exactly as they were.
        renamed = c.Producto.update(created.id, nombre='Perno largo')
        emptied = c.Producto.update(created.id, etiquetas=[], stock=None)
        c.Producto.delete(1)
        results.append((created.as_dict(), changed.as_dict(), renamed.as_dict(),
                        emptied.as_dict(), skus(c.Producto.objects.order_by('id'))))
    assert results[0][2]['stock'] == 7 and results[0][2]['etiquetas'] == ['x']
    assert results[0] == results[1]


def test_a_message_travels_the_same_on_both(pair):
    # ADR-030: a nested protobuf message on one side, a JSON object on the
    # other, the same Direccion instance out of both.
    from tests.conformance.test_servers import Direccion
    answers = []
    for c in pair:
        created = c.Producto.create(sku='M-1', nombre='Grapa', precio=Decimal('0.2'),
                                    alta=datetime.datetime(2024, 5, 1, tzinfo=UTC),
                                    envio=Direccion(calle='Sol 2'))
        answers.append((created.envio, c.Producto.get(created.id).envio,
                        c.Producto.get(1).envio, c.Producto.get(2).envio))
    assert answers[0] == answers[1]
    assert answers[0][:3] == (Direccion(calle='Sol 2'), Direccion(calle='Sol 2'),
                              Direccion(calle='Mayor 1', cp='28001'))
    assert answers[0][3] is None


def test_an_action_answers_a_message_the_same_on_both(pair):
    from tests.conformance.test_servers import Direccion
    answers = [(c.Producto.destino(1), c.Producto.destino(2)) for c in pair]
    assert answers[0] == answers[1] == (Direccion(calle='Mayor 1', cp='28001'),
                                        Direccion(calle='Recogida en tienda'))


def test_an_action_on_the_collection_runs_the_same_on_both(pair):
    # P-23: no record, no key in the request, the same answer from both doors.
    from tests.conformance.test_servers import Cuenta
    answers = []
    for c in pair:
        with pytest.raises(RemoteValidationError) as caught:   # fewer than min_items
            c.Producto.contar(skus=[])
        answers.append((c.Producto.contar(skus=['A-1', 'X']),
                        'skus' in caught.value.error_dict))
    assert answers[0] == answers[1] == (Cuenta(lineas=2), True)


def test_a_member_with_a_comma_is_one_member_on_both(pair):
    # H-17: a repeated field over gRPC, repeated parameters over HTTP.
    found = []
    for c in pair:
        c.Producto.create(sku='G,1', nombre='Grapa', precio=Decimal('0.2'), stock=None,
                          alta=datetime.datetime(2024, 5, 1, tzinfo=UTC), etiquetas=[])
        found.append((skus(c.Producto.objects.filter(sku__in=['G,1', 'A-1']).order_by('sku')),
                      skus(c.Producto.objects.filter(sku__in=['G,1']))))
    assert found[0] == found[1] == (['A-1', 'G,1'], ['G,1'])


def test_a_lone_member_from_any_grpc_client_is_not_split():
    # Our client repeats a lone member; another gRPC client sends it once,
    # and the door must still not read 'G,1' as two members.
    from remote_framework.binding.protobuf import binding
    from remote_framework.grpc_server import _query
    b = binding(Catalogo, LOCK)
    message = b.message('ListProductoRequest')(sku__in=['G,1'])
    assert dict(_query(PRODUCTO, message, b))['sku__in'] == ['G,1', 'G,1']


def test_grpc_refuses_what_http_refuses(pair):
    for c in pair:
        with pytest.raises(InvalidFilter):           # before the request, both
            list(c.Producto.objects.filter(nombre='Clavo'))
        with pytest.raises(RemoteValidationError) as caught:   # by the server
            list(c.Producto.objects.filter(estado='perdido'))
        assert 'estado' in caught.value.error_dict
        with pytest.raises(RemoteValidationError) as caught:
            c.Producto.create(sku='X', nombre='sin precio',
                              alta=datetime.datetime(2024, 5, 1, tzinfo=UTC))
        assert 'precio' in caught.value.error_dict
        with pytest.raises(RemoteNotFound):
            c.Producto.get(999)
        # A bound (ADR-027): refused before the request by the client, and
        # by the server when something past the client sends it anyway.
        bounded = {'sku': 'X', 'nombre': 'negativo', 'precio': Decimal('1'), 'stock': -1,
                   'alta': datetime.datetime(2024, 5, 1, tzinfo=UTC)}
        with pytest.raises(RemoteValidationError) as caught:
            c.Producto.create(**bounded)
        assert caught.value.status_code is None
        with pytest.raises(RemoteValidationError) as caught:
            c.Producto._backend.create(c.Producto._model, bounded)
        assert 'less than its minimum of 0' in caught.value.error_dict['stock'][0]


def test_grpc_runs_an_action_as_http_does(pair):
    answers = []
    for c in pair:
        after = c.Producto.cerrar(2, motivo='roto')
        with pytest.raises(RemoteValidationError) as caught:     # it refuses
            c.Producto.cerrar(2, motivo='otra vez')
        answers.append((after.estado, caught.value.error_dict))
    assert answers[0] == answers[1] == ('cerrado', {'estado': ['ya está cerrado']})


def test_grpc_awaits_what_http_awaits(pair):
    import asyncio
    pytest.importorskip('httpcore')
    _, grpc_ = pair

    async def scenario():
        found = [p.sku async for p in grpc_.Producto.objects.filter(activo=True)
                 .order_by('id')]
        return (found, await grpc_.Producto.objects.acount(),
                (await grpc_.Producto.aget(5)).nombre,
                (await grpc_.Producto.acerrar(4, motivo='x')).estado,
                (await grpc_.Producto.aupdate(4, stock=9)).stock,
                (await grpc_.aping())['status'])

    assert asyncio.run(scenario()) == (['A-1', 'B-1', 'B-2'], 5, 'Clavo', 'cerrado', 9, 'ok')


# --- a RemoteModel declared from the contract (ADR-031) -------------------------

from remote_framework.django import RemoteModel  # noqa: E402


class Declarado(RemoteModel, contract=Catalogo.Producto):
    """Its transport is its service's: gRPC when REMOTE_SERVICES says so."""

    class Meta:
        app_label = 'tests'


@pytest.fixture(params=sorted(ROWS))
def declared_over_grpc(request, settings):
    store = ROWS[request.param]()
    server = grpc_server(Catalogo, {'Producto': store}, '127.0.0.1:0', anonymous=True,
                         actions=ACTIONS, lock=LOCK)
    settings.REMOTE_SERVICES = {'catalogo': {
        'url': f'grpc://127.0.0.1:{server.port}', 'protobuf_lock': LOCK,
        'auth_method': 'none', 'max_retries': 0}}
    Declarado.objects.reset_backend()
    yield
    Declarado.objects.reset_backend()
    server.stop(0)


def read_and_act():
    from tests.conformance.test_servers import Direccion
    one = Declarado.objects.get(pk=1)
    created = Declarado.objects.create(
        sku='M-1', nombre='Grapa', precio=Decimal('0.2'),
        alta=datetime.datetime(2024, 5, 1, tzinfo=UTC), envio=Direccion(calle='Sol 2'))
    closed = Declarado.objects.get(pk=2)
    closed.cerrar(motivo='roto')
    return (one.sku, one.precio, one.envio, one.destino(),
            [r.sku for r in Declarado.objects.filter(sku__in=['B-2', 'A-1']).order_by('sku')],
            created.envio, closed.estado, Declarado.objects.get(pk=2).estado)


def test_a_model_from_the_contract_answers_the_same_over_grpc(declared_over_grpc):
    from remote_framework.backends.grpc_backend import GrpcBackend as Chosen
    assert type(Declarado.objects.get_backend()) is Chosen
    over_grpc_answers = read_and_act()
    with fake(Catalogo, seed={'Producto': rows()}, actions=ACTIONS):   # attaches it
        over_http_answers = read_and_act()

    assert over_grpc_answers == over_http_answers
    assert over_grpc_answers[:2] == ('A-1', Decimal('9.99'))
    assert over_grpc_answers[4:] == (['A-1', 'B-2'], {'calle': 'Sol 2', 'cp': None},
                                     'cerrado', 'cerrado')
