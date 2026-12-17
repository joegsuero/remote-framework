"""The hand-written Django ``RemoteModel``, a row of the client axis.

The public suite asks its questions with the generated client. The plan's
third axis is the client (§3.5), and the rule is pairs, not the product: the
generated client against every server, and this one -- a ``RemoteModel``
somebody writes by hand today, over its own manager and queryset -- against
the fake and the DRF server, with the suite's own questions and answers.
"""
import datetime
import re
import types
from decimal import Decimal

import pytest
import responses
from django.conf import settings as django_settings
from django.db import models
from django.test import Client
from django.urls import include, path

from remote_framework.conformance import ACTIONS, READS, Catalogo, rows
from remote_framework.conformance._catalog import UTC
from remote_framework.django import RemoteModel
from remote_framework.server import serve
from remote_framework.testing import fake
from tests.conformance.test_servers import MOUNT, django_store
from tests.serverapp.models import Producto as Tabla

BASE = django_settings.REMOTE_MODEL_BASE_URL          # http://testserver/api/v1


class Remoto(RemoteModel):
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


def drf(settings):
    urls = types.ModuleType('conformance_urls')
    urls.urlpatterns = [path(MOUNT.lstrip('/') + '/', include(
        serve(Catalogo, actions=ACTIONS, Producto=Tabla.objects.all())))]
    settings.ROOT_URLCONF = urls
    client = Client()

    def reply(request):
        url = request.url.split('://', 1)[1].split('/', 1)[1]
        call = getattr(client, request.method.lower())
        headers = {name: value for name, value in request.headers.items()
                   if name.lower() not in ('content-type', 'content-length', 'host')}
        response = (call('/' + url, headers=headers) if request.method in ('GET', 'DELETE')
                    else call('/' + url, request.body or b'',
                              content_type='application/json', headers=headers))
        return response.status_code, dict(response.headers), response.content
    return reply


@pytest.fixture(params=['fake', 'drf+django'])
def server(request, db, settings):
    settings.USE_TZ = True
    Remoto.objects.reset_backend()
    if request.param == 'fake':
        catalogo = fake(Catalogo, seed={'Producto': rows()}, actions=ACTIONS).attach(Remoto)
        yield catalogo
        catalogo.detach()
        return
    django_store(rows())
    reply = drf(settings)
    # Through requests and its real transport, unlike the suite's in-process one.
    with responses.RequestsMock(assert_all_requests_are_fired=False) as wire:
        for method in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE'):
            wire.add_callback(getattr(responses, method), re.compile(re.escape(BASE)),
                              callback=reply)
        yield wire
    Remoto.objects.reset_backend()


@pytest.mark.parametrize('name', sorted(READS))
def test_it_reads_what_the_generated_client_reads(server, name):
    query, expected = READS[name]

    assert query(Remoto.objects) == expected


def test_it_writes_and_saves_only_what_changed(server):
    created = Remoto.objects.create(sku='D-1', nombre='Perno', precio=Decimal('1.25'),
                                    stock=None, alta=datetime.datetime(2024, 5, 1, tzinfo=UTC))
    assert created.id == 6

    created.stock = 7
    created.save(update_fields=['stock'])
    assert Remoto.objects.get(sku='D-1').stock == 7

    Remoto.objects.get(sku='A-1').delete()
    assert [r.sku for r in Remoto.objects.order_by('id')] == ['A-2', 'B-1', 'B-2', 'C-1', 'D-1']


def test_a_message_comes_back_in_its_wire_form(server):
    created = Remoto.objects.create(sku='M-1', nombre='Grapa', precio=Decimal('1'),
                                    alta=datetime.datetime(2024, 5, 2, tzinfo=UTC),
                                    envio={'calle': 'Sol 2'})
    assert created.envio == {'calle': 'Sol 2', 'cp': None}
    assert Remoto.objects.get(sku='A-1').envio == {'calle': 'Mayor 1', 'cp': '28001'}


def test_raw_reaches_an_action(server):
    # A hand-written RemoteModel has no action methods; raw() reaches the URL.
    pk = Remoto.objects.get(sku='A-2').id
    after = Remoto.objects.raw(f'productos/{pk}/cerrar/', method='POST',
                               json={'motivo': 'roto'})

    assert after['estado'] == 'cerrado'
    assert Remoto.objects.get(sku='A-2').estado == 'cerrado'
