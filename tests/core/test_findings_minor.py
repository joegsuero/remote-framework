"""Smaller production findings (HALLAZGOS_PRODUCCION P-16, P-17).

P-16: an app that let another service's error escape a route answered
FastAPI's 422 as a 400 nested twice, ``{"detail": {"detail": [...]}}``.
P-17: ``from remote_framework import client`` gave the module, not the
function, so ``client(Service)`` failed.
"""
from __future__ import annotations

import logging
import subprocess
import sys
import textwrap

import pytest

from remote_framework.exceptions import RemoteConflict, RemoteValidationError
from remote_framework.inbound import remote_error_answer

FASTAPI_422 = {'detail': [
    {'type': 'missing', 'loc': ['body', 'lineas'], 'msg': 'Field required', 'input': None},
    {'type': 'int_parsing', 'loc': ['body', 'lineas', 0, 'cantidad'],
     'msg': 'Input should be a valid integer', 'input': 'x'},
    {'type': 'json_invalid', 'loc': ['body'], 'msg': 'JSON decode error', 'input': None},
    {'type': 'missing', 'loc': ['query', 'limit'], 'msg': 'Field required', 'input': None},
]}


class TestFastapisValidationErrors:
    def test_they_are_read_by_field(self):
        error = RemoteValidationError('refused', 422, response_data=FASTAPI_422)
        assert error.error_dict == {
            'lineas': ['Field required'],
            'cantidad': ['Input should be a valid integer'],
            'non_field_errors': ['JSON decode error'],
            'limit': ['Field required'],
        }

    def test_any_other_detail_is_left_as_it_came(self):
        for body in ({'detail': 'no'}, {'detail': []}, {'detail': [{'msg': 'no loc'}]},
                     {'detail': [{'loc': ['body', 'x'], 'msg': 'm'}], 'other': ['x']}):
            error = RemoteValidationError('refused', 400, response_data=body)
            assert 'detail' in error.error_dict, body

    def test_a_routes_answer_keeps_the_status_and_nests_once(self):
        error = RemoteValidationError('refused', 422, response_data=FASTAPI_422)
        status, body, _ = remote_error_answer(error)
        assert status == 422
        assert body['detail']['lineas'] == ['Field required']

    def test_a_400_stays_a_400(self):
        error = RemoteValidationError('refused', 400, response_data={'nombre': ['vacío']})
        status, body, _ = remote_error_answer(error)
        assert (status, body) == (400, {'detail': {'nombre': ['vacío']}})


class TestWhatAnotherServiceSaid:
    def test_a_conflict_is_answered_in_this_services_words(self, caplog):
        error = RemoteConflict('inventario: la reserva r-17 de pedidos ya existe', 409)
        with caplog.at_level(logging.WARNING, logger='remote_framework'):
            status, body, _ = remote_error_answer(error)
        assert status == 409 and 'inventario' not in body['detail']
        assert 'inventario' in caplog.text

    def test_a_refusal_with_no_fields_does_not_carry_its_text(self):
        error = RemoteValidationError('pagos: tarjeta del cliente 9 bloqueada', 400,
                                      response_data='pagos: tarjeta bloqueada')
        status, body, _ = remote_error_answer(error)
        assert status == 400 and 'pagos' not in str(body)


class TestImportingTheClient:
    @pytest.mark.parametrize('first', ['', 'import remote_framework.client\n',
                                       'from remote_framework.client import client as c\n'])
    def test_the_package_name_calls_like_the_function(self, first):
        script = textwrap.dedent('''
            {first}
            from remote_framework import Field, Resource, client, service
            from remote_framework.client import ServiceClient
            from remote_framework.testing import MockBackend

            @service(name='x', version='v1')
            class X:
                class R(Resource, operations=['get']):
                    id: int = Field(pk=True)

            made = client(X, backend=MockBackend())
            assert isinstance(made, ServiceClient), type(made)
            print('ok')
        ''').replace('{first}', first)
        result = subprocess.run([sys.executable, '-c', script], capture_output=True,
                                text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == 'ok'

    def test_the_module_is_still_the_module(self):
        import remote_framework.client as module
        assert module.client.__name__ == 'client'
        assert hasattr(module, 'ServiceClient')
