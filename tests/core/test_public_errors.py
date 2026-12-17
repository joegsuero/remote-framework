"""Another service's error does not reach the public API in its own words (P-18).

The demo's gateway answered a failed order with the whole chain of hops:
"Error in CREATE Pedido: 409 - ... Error in ReservarExistencia ...". Each
service passed on the message of the one it called, so the shopper read the
topology. Now each service says what happened in its own words, and what
the other one said goes to its log, under the request's correlation id.
"""
import json
import logging

import pytest

from remote_framework import Field, Resource, contract_of, service
from remote_framework.context import request_context
from remote_framework.exceptions import (
    RemoteConflict,
    RemoteServerError,
    RemoteValidationError,
)
from remote_framework.handler import (
    Conflict,
    DependencyFailed,
    InvalidInput,
    MemoryStore,
    ResourceHandler,
)
from remote_framework.serving import Headers, Request
from remote_framework.testing import fake

CHAIN = ('Error in CREATE Reserva: 409 - {"detail": "Error in ReservarExistencia '
         'inventario-db-2: Existencia SKU-9 changed"}')


@service(name='pedidos', version='v1')
class Pedidos:
    class Pedido(Resource, operations=['get', 'create']):
        id: int = Field(pk=True)
        sku: str


RESOURCE = contract_of(Pedidos.Pedido)


def failing(error):
    def create(values):
        raise error
        yield values   # a hook is a generator; never reached
    return create


def handler(error):
    return ResourceHandler(RESOURCE, MemoryStore(RESOURCE), hooks={'create': failing(error)})


@pytest.mark.parametrize('error, raised', [
    (RemoteConflict(CHAIN, 409), Conflict),
    (RemoteValidationError(CHAIN, 400), InvalidInput),
    (RemoteServerError(CHAIN, 500), DependencyFailed),
])
def test_the_answer_says_it_in_this_services_words(error, raised):
    with pytest.raises(raised) as caught:
        handler(error).create({'sku': 'SKU-9'})
    said = str(caught.value) + repr(getattr(caught.value, 'errors', ''))
    for leaked in ('Error in', 'Existencia', 'inventario', 'Reserva', 'SKU-9'):
        assert leaked not in said


def test_a_conflict_still_says_what_to_do():
    with pytest.raises(Conflict) as caught:
        handler(RemoteConflict(CHAIN, 409)).create({'sku': 'SKU-9'})
    assert 'nothing was written' in str(caught.value) and caught.value.downstream


def test_errors_by_field_still_pass_on():
    error = RemoteValidationError(CHAIN, 400, {'cantidad': ['solo hay 2']})
    with pytest.raises(InvalidInput) as caught:
        handler(error).create({'sku': 'SKU-9'})
    assert caught.value.errors == {'cantidad': ['solo hay 2']}


def test_the_other_services_words_go_to_the_log_with_the_correlation_id(caplog):
    caplog.set_level(logging.WARNING, logger='remote_framework')
    with request_context(correlation_id='corr-77'), pytest.raises(Conflict):
        handler(RemoteConflict(CHAIN, 409)).create({'sku': 'SKU-9'})
    assert 'corr-77' in caplog.text and 'ReservarExistencia' in caplog.text


def test_over_the_wire_the_body_has_no_hop_in_it():
    served = fake(Pedidos, hooks={'Pedido': {'create': failing(RemoteConflict(CHAIN, 409))}})
    response = served.app.handle(Request(
        'POST', '/v1/pedidos/', '', Headers([('Content-Type', 'application/json')]),
        json.dumps({'sku': 'SKU-9'}).encode()))

    assert response.status == 409
    assert b'Existencia' not in response.body and b'Error in' not in response.body
