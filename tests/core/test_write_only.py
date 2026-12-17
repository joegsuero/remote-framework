"""A password goes in and never comes back out (HALLAZGOS_PRODUCCION P-02, P-03, ADR-039).

The demo's accounts service had no way to take a password with the client
it creates: no field could be written and not answered, so it took two
calls, the second one not atomic with the first. And an idempotent
``autenticar`` would have left, beside its answer, an unsalted SHA-256 of
the body -- a password a dictionary attack away -- in the shared store, so
the app made it not idempotent. ``Field(write_only=True)`` and a keyed
fingerprint are both answers.
"""
import dataclasses
import hashlib
import hmac
import json
import logging
from typing import Optional

import pytest
from django.test import override_settings

from remote_framework import Field, Message, Resource, action, contract_of, service
from remote_framework.binding.protobuf import binding, make_lock
from remote_framework.contract_diff import diff
from remote_framework.exceptions import ContractError
from remote_framework.handler import MemoryStore, ResourceHandler
from remote_framework.idempotency import MemoryIdempotencyStore
from remote_framework.openapi import from_openapi, to_openapi
from remote_framework.wire import record_problems


@service(name='cuentas', version='v1')
class Cuentas:
    class Cliente(Resource, operations=['list', 'get', 'create', 'update']):
        id: int = Field(pk=True)
        email: str = Field(filterable=True)
        clave: str = Field(write_only=True, min_length=8)
        pista: Optional[str] = Field(write_only=True, default=None)

        @action(idempotent=True)
        def autenticar(self, clave: str = Field(write_only=True)) -> None: ...

        @action(idempotent=True)
        def renombrar(self, email: str) -> None: ...


SERVICE = contract_of(Cuentas)
RESOURCE = contract_of(Cuentas.Cliente)
SECRET = 's3cr3t-de-idempotencia-que-no-es-corto'


def hashed(values):
    """The create hook an app writes: what is stored is never the password."""
    stored = dict(values)
    stored['clave'] = 'hash:' + hashlib.sha256(values['clave'].encode()).hexdigest()
    return stored


class Kept(MemoryIdempotencyStore):
    """Remembers every fingerprint it was given, as a shared store would hold them."""

    def __init__(self):
        super().__init__()
        self.fingerprints = []

    def begin(self, key, fingerprint):
        self.fingerprints.append(fingerprint)
        return super().begin(key, fingerprint)


def served(secret=None, kept=None):
    runs = []

    def autenticar(record, clave):
        runs.append(clave)
        return None

    def create(values):
        runs.append('create')
        return (yield hashed(values))

    handler = ResourceHandler(RESOURCE, MemoryStore(RESOURCE),
                              actions={'autenticar': autenticar,
                                       'renombrar': lambda record, email: {'email': email}},
                              hooks={'create': create},
                              idempotency=kept if kept is not None else Kept())
    handler.idempotency_secret = secret
    handler.runs = runs
    return handler


BODY = {'email': 'ana@example.com', 'clave': 'correcto-caballo'}


class TestTheContract:
    def test_the_option_is_on_the_spec(self):
        assert RESOURCE.field('clave').write_only is True
        assert RESOURCE.field('email').write_only is False
        assert RESOURCE.field('clave').required

    def test_an_action_parameter_may_be_write_only(self):
        assert RESOURCE.action('autenticar').params[0].write_only is True

    @pytest.mark.parametrize('options, says', [
        ({'pk': True}, 'primary key'),
        ({'read_only': True}, 'read-only and write-only'),
        ({'filterable': True}, 'filtered'),
        ({'searchable': True}, 'filtered'),
        ({'orderable': True}, 'filtered'),
    ])
    def test_what_a_write_only_field_cannot_also_be(self, options, says):
        with pytest.raises(ContractError) as refused:
            class Malo(Resource):
                id: int = Field(pk=True) if 'pk' not in options else Field()
                clave: str = Field(write_only=True, **options)
        assert says in str(refused.value)

    def test_a_message_is_answered_whole(self):
        with pytest.raises(ContractError) as refused:
            class Credencial(Message):
                clave: str = Field(write_only=True)
        assert 'write-only' in str(refused.value)

    def test_a_field_that_holds_a_message_may_be_write_only(self):
        class Secreto(Message):
            clave: str

        class Bovedas(Resource, operations=['get', 'create']):
            id: int = Field(pk=True)
            secreto: Secreto = Field(write_only=True)
        assert contract_of(Bovedas).field('secreto').write_only


class TestTheAnswer:
    def test_a_create_takes_it_and_never_answers_it(self):
        handler = served()
        created = handler.create(dict(BODY))

        assert 'clave' not in created and 'pista' not in created
        assert created['email'] == 'ana@example.com'
        stored = handler.store.get(created['id'])
        assert stored['clave'].startswith('hash:')

    def test_no_read_answers_it(self):
        handler = served()
        created = handler.create(dict(BODY))

        assert 'clave' not in handler.get(created['id'])
        from remote_framework.binding.rest import Query
        assert all('clave' not in record for record in handler.list(Query()).records)

    def test_an_update_takes_it_too(self):
        handler = served()
        created = handler.create(dict(BODY))
        updated = handler.update(created['id'], {'email': 'b@example.com',
                                                 'clave': 'otra-clave-larga'})

        assert 'clave' not in updated
        assert handler.store.get(created['id'])['clave'] == 'otra-clave-larga'

    def test_its_constraints_still_apply_on_a_write(self):
        from remote_framework.handler import InvalidInput
        with pytest.raises(InvalidInput) as refused:
            served().create({'email': 'a@example.com', 'clave': 'corta'})
        assert 'clave' in refused.value.errors

    def test_an_answer_that_carries_it_breaks_the_contract(self):
        answer = {'id': 1, 'email': 'a@example.com', 'clave': 'x'}
        assert record_problems(RESOURCE, answer) == [
            'clave: write-only, and no answer carries it']
        del answer['clave']
        assert record_problems(RESOURCE, answer) == []


class TestTheFingerprint:
    def test_without_a_secret_a_password_is_not_remembered(self, caplog):
        handler = served()
        caplog.set_level(logging.WARNING, logger='remote_framework')
        created = handler.create(dict(BODY))
        handler.act(created['id'], 'autenticar', {'clave': 'correcto-caballo'},
                    idempotency_key='k')
        handler.act(created['id'], 'autenticar', {'clave': 'correcto-caballo'},
                    idempotency_key='k')

        # Run twice, and nothing derived from the password was kept.
        assert handler.runs.count('correcto-caballo') == 2
        assert handler.idempotency.fingerprints == []
        assert 'REMOTE_MODEL_IDEMPOTENCY_SECRET' in caplog.text
        assert 'correcto-caballo' not in caplog.text

    def test_a_create_with_a_password_and_no_secret_is_not_remembered(self):
        handler = served()
        handler.create(dict(BODY), idempotency_key='k')
        handler.create(dict(BODY), idempotency_key='k')

        assert handler.runs.count('create') == 2
        assert handler.idempotency.fingerprints == []

    def test_a_body_without_the_secret_value_is_remembered_as_before(self):
        handler = served()
        created = handler.create(dict(BODY))
        body = {'email': 'nuevo@example.com'}
        handler.act(created['id'], 'renombrar', body, idempotency_key='k')
        handler.act(created['id'], 'renombrar', body, idempotency_key='k')

        canonical = json.dumps(body, sort_keys=True, separators=(',', ':')).encode()
        assert handler.idempotency.fingerprints == [hashlib.sha256(canonical).hexdigest()] * 2

    def test_with_a_secret_it_is_remembered_and_keyed(self):
        handler = served(secret=SECRET)
        created = handler.create(dict(BODY))
        body = {'clave': 'correcto-caballo'}
        handler.act(created['id'], 'autenticar', body, idempotency_key='k')
        handler.act(created['id'], 'autenticar', body, idempotency_key='k')

        assert handler.runs.count('correcto-caballo') == 1
        canonical = json.dumps(body, sort_keys=True, separators=(',', ':')).encode()
        keyed = hmac.new(SECRET.encode(), canonical, hashlib.sha256).hexdigest()
        assert handler.idempotency.fingerprints == [keyed] * 2
        assert keyed != hashlib.sha256(canonical).hexdigest()

    def test_with_a_secret_a_repeated_create_creates_once_and_keeps_no_password(self):
        kept = Kept()
        handler = served(secret=SECRET, kept=kept)
        first = handler.create(dict(BODY), idempotency_key='k')
        again = handler.create(dict(BODY), idempotency_key='k')

        assert first == again and handler.runs.count('create') == 1
        assert 'correcto-caballo' not in repr(kept._entries)

    def test_a_different_password_under_the_same_key_is_refused(self):
        from remote_framework.handler import KeyReused
        handler = served(secret=SECRET)
        created = handler.create(dict(BODY))
        handler.act(created['id'], 'autenticar', {'clave': 'correcto-caballo'},
                    idempotency_key='k')
        with pytest.raises(KeyReused):
            handler.act(created['id'], 'autenticar', {'clave': 'otra-cosa-larga'},
                        idempotency_key='k')

    def test_the_secret_comes_from_the_setting(self):
        handler = served()
        with override_settings(REMOTE_MODEL_IDEMPOTENCY_SECRET=SECRET):
            created = handler.create(dict(BODY))
            handler.act(created['id'], 'autenticar', {'clave': 'correcto-caballo'},
                        idempotency_key='k')
            handler.act(created['id'], 'autenticar', {'clave': 'correcto-caballo'},
                        idempotency_key='k')
        assert handler.runs.count('correcto-caballo') == 1

    def test_a_null_write_only_value_carries_no_secret(self):
        handler = served()
        body = dict(BODY, pista=None)
        del body['clave']
        # 'clave' is required, so refused: what matters is that a null is
        # not a secret value, and the request reaches the rules.
        from remote_framework.handler import InvalidInput
        with pytest.raises(InvalidInput):
            handler.create(body, idempotency_key='k')
        assert len(handler.idempotency.fingerprints) == 1


class TestTheSchemas:
    def test_openapi_says_write_only_and_leaves_it_out_of_required(self):
        schemas = to_openapi(SERVICE)['components']['schemas']
        record = schemas['Cliente']

        assert record['properties']['clave']['writeOnly'] is True
        assert 'clave' not in record['required'] and 'email' in record['required']
        assert schemas['Cliente.Create']['properties']['clave']['writeOnly'] is True
        assert 'clave' in schemas['Cliente.Create']['required']
        assert schemas['Cliente.autenticar']['properties']['clave']['writeOnly'] is True

    def test_openapi_round_trips_it(self):
        assert from_openapi(to_openapi(SERVICE)) == SERVICE

    def test_an_import_still_requires_every_readable_property(self):
        document = to_openapi(SERVICE)
        document['components']['schemas']['Cliente']['required'].remove('email')
        with pytest.raises(ContractError) as refused:
            from_openapi(document)
        assert 'every property has to be required' in str(refused.value)

    def test_the_proto_record_has_no_such_field_and_the_input_does(self):
        bound = binding(Cuentas, lock=make_lock(Cuentas))
        record = bound.message('Cliente').DESCRIPTOR.fields_by_name
        written = bound.message('ClienteInput').DESCRIPTOR.fields_by_name

        assert 'clave' not in record and 'email' in record
        assert 'clave' in written

    def test_pydantic_reads_without_it_and_writes_with_it(self):
        from remote_framework.pydantic import model_of
        assert 'clave' not in model_of(RESOURCE, 'read').model_fields
        assert 'clave' in model_of(RESOURCE, 'create').model_fields


class TestTheDiff:
    def made(self, write_only):
        clave = dataclasses.replace(RESOURCE.field('clave'), write_only=write_only)
        fields = tuple(clave if f.name == 'clave' else f for f in RESOURCE.fields)
        resource = dataclasses.replace(RESOURCE, fields=fields)
        return dataclasses.replace(SERVICE, resources=(resource,))

    def test_a_field_that_stops_being_answered_is_breaking(self):
        changes = [c for c in diff(self.made(False), self.made(True)).changes
                   if c.where == 'Cliente.clave']
        assert [c.kind for c in changes] == ['breaking']
        assert 'write-only now' in changes[0].what

    def test_a_field_answered_again_is_compatible(self):
        changes = [c for c in diff(self.made(True), self.made(False)).changes
                   if c.where == 'Cliente.clave']
        assert [c.kind for c in changes] == ['compatible']


class TestOverTheWire:
    """Through a door and the generated client, as the accounts service runs it."""

    def fake(self, **options):
        from remote_framework.testing import fake

        def create(values):
            return (yield hashed(values))
        return fake(Cuentas, hooks={'Cliente': {'create': create}},
                    actions={'Cliente': {'autenticar': lambda record, clave: None,
                                         'renombrar': lambda record, email: None}},
                    **options)

    def test_one_call_creates_a_client_with_its_password(self):
        served = self.fake()
        created = served.client().Cliente.objects.create(**BODY)

        assert created.email == 'ana@example.com'
        assert created.clave is None            # never answered
        stored = served.Cliente.store.get(created.id)
        assert stored['clave'] == hashed(BODY)['clave']

    def test_the_answer_on_the_wire_has_no_such_key(self):
        import json as _json

        from remote_framework.serving import Headers, Request
        served = self.fake()
        response = served.app.handle(Request(
            'POST', '/v1/clientes/', '', Headers([('Content-Type', 'application/json')]),
            _json.dumps(BODY).encode()))
        answer = _json.loads(response.body)

        assert response.status == 201, answer
        assert 'clave' not in answer and 'pista' not in answer
        assert b'correcto-caballo' not in response.body

    def test_a_seed_may_leave_the_stored_password_out(self):
        served = self.fake(seed={'Cliente': [{'id': 1, 'email': 'a@example.com'}]})
        assert served.client().Cliente.objects.get(id=1).email == 'a@example.com'
