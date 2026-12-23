"""Business errors: a rule that said no, declared in the contract.

"Out of stock" and "already paid" both reached the caller as a 400 or a 409 with
a sentence in it, so telling them apart meant reading the sentence. And an action
that raised ``Conflict`` to refuse was run again up to twenty times, as if it had
lost a race, and its reason was replaced by another. ``DomainError`` is declared
once, raised by the service and caught by the caller as the same class.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import pickle
from decimal import Decimal

import pytest

from remote_framework import DomainError, Field, Message, Resource, action, contract_of, service
from remote_framework.contract import ErrorSpec, ResourceSpec, ServiceSpec, error_class
from remote_framework.contract_diff import BREAKING, COMPATIBLE, diff
from remote_framework.exceptions import (
    ContractError,
    RemoteAPIError,
    RemoteConflict,
    RemoteServerError,
)
from remote_framework.handler import (
    BusinessError,
    Conflict,
    ContractViolation,
    DependencyFailed,
    MemoryStore,
    ResourceHandler,
)
from remote_framework.inbound import remote_error_answer
from remote_framework.openapi import dumps, from_openapi, loads, to_openapi
from remote_framework.remote_model import RemoteModel
from remote_framework.serving import Headers, Request
from remote_framework.testing import fake


class Line(Message):
    sku: str
    missing: int


class OutOfStock(DomainError, status=409):
    """There are not enough units left.

    Try again after the next delivery.
    """
    available: int = Field(ge=0)
    price: Decimal | None = Field(default=None)
    lines: list[Line] = Field(default=[])


class AlreadyPaid(DomainError, status=422, code='order_paid'):
    pass


class AccountBlocked(DomainError, status=403):
    """This account may not order."""


class Unlisted(DomainError):
    """No operation declares it."""


@service(name='sales', version='v1')
class Sales:
    class Order(Resource, operations=['list', 'get', 'create', 'update', 'delete'],
                errors={'create': [AccountBlocked, OutOfStock], 'update': [AlreadyPaid],
                        'delete': [AlreadyPaid]}):
        id: int = Field(pk=True)
        units: int = Field(default=1)

        @action(errors=[OutOfStock, AlreadyPaid])
        def pay(self, how: str) -> Sales.Order: ...

        @action(on='collection', errors=[OutOfStock])
        def audit(self, units: int) -> None: ...


ORDER = contract_of(Sales.Order)
RAN: list[str] = []


@pytest.fixture(autouse=True)
def forget():
    RAN.clear()


def raising(error):
    def run(*args, **kwargs):
        RAN.append('ran')
        raise error
    return run


def served(error, **hooks):
    return fake(Sales, seed={'Order': [{'id': 1, 'units': 1}]},
                actions={'Order': {'pay': raising(error), 'audit': raising(error)}},
                hooks={'Order': hooks})


def handler(implementation, **hooks):
    return ResourceHandler(ORDER, MemoryStore(ORDER, [{'id': 1, 'units': 1}]),
                           actions={'pay': implementation, 'audit': implementation},
                           hooks=hooks)


SHORT = OutOfStock('only 3 left', available=3, price=Decimal('1.10'),
                   lines=[Line(sku='A', missing=2)])


class TestDeclaring:
    def test_the_code_comes_from_the_name_unless_it_is_given(self):
        class VATNumberMissing(DomainError):
            pass

        assert [contract_of(e).code for e in (OutOfStock, AlreadyPaid, VATNumberMissing)] == [
            'out_of_stock', 'order_paid', 'vat_number_missing']

    def test_the_message_is_the_docstrings_first_line_unless_it_is_given(self):
        assert OutOfStock(available=0).message == 'There are not enough units left.'
        assert str(OutOfStock('none', available=0)) == 'none'
        assert AlreadyPaid().message == 'order paid'

    def test_it_carries_its_values_and_the_defaults_of_the_ones_left_out(self):
        error = OutOfStock(available=2)

        assert (error.available, error.price, error.lines) == (2, None, [])
        assert error.lines is not OutOfStock(available=2).lines

    def test_it_takes_exactly_its_fields(self):
        with pytest.raises(TypeError, match='missing: available'):
            OutOfStock('none')
        with pytest.raises(TypeError, match='no fields; unknown: reason'):
            AlreadyPaid(reason='x')
        with pytest.raises(TypeError, match='declare a subclass'):
            DomainError('x')

    def test_it_survives_a_pickle_and_a_copy(self):
        # A task queue or a process pool sends exceptions this way.
        for other in (pickle.loads(pickle.dumps(SHORT)), copy.copy(SHORT)):
            assert type(other) is OutOfStock
            assert other.message == 'only 3 left' and other.as_dict() == SHORT.as_dict()

    @pytest.mark.parametrize('status', [200, 400, 401, 429, 500, 503, True])
    def test_a_status_clients_act_on_by_themselves_is_refused(self, status):
        with pytest.raises(ContractError, match="the framework's own answers"):
            ErrorSpec('Busy', 'busy', status)

    def test_a_field_cannot_hide_what_every_error_has(self):
        with pytest.raises(ContractError) as caught:
            class Bad(DomainError):
                code: str
                status_code: int
                as_dict: str
        assert len(caught.value.problems) == 3

    def test_only_an_operation_that_runs_the_services_code_lists_errors(self):
        with pytest.raises(ContractError, match="errors names 'list'"):
            class Bad(Resource, errors={'list': [OutOfStock]}):
                id: int = Field(pk=True)
        with pytest.raises(ContractError, match='not one of its operations'):
            class Worse(Resource, errors={'create': [OutOfStock]}):
                id: int = Field(pk=True)
        with pytest.raises(ContractError, match='which operation answers each one'):
            class Worst(Resource, operations=['create'], errors=[OutOfStock]):
                id: int = Field(pk=True)

    def test_an_exception_that_is_no_business_error_is_refused(self):
        with pytest.raises(ContractError, match='ValueError is not a business error'):
            class Bad(Resource):
                id: int = Field(pk=True)

                @action(errors=[ValueError])
                def pay(self) -> None: ...

    def test_one_code_is_one_error_across_the_service(self):
        def resource(name, error):
            return ResourceSpec(name, ORDER.fields, ('create',), errors={'create': [error]})

        with pytest.raises(ContractError, match='two different errors have the code'):
            ServiceSpec('s', 'v1', [resource('A', ErrorSpec('Gone', 'gone', 409)),
                                    resource('B', ErrorSpec('Gone', 'gone', 410))])
        with pytest.raises(ContractError, match='differ only in case'):
            ServiceSpec('s', 'v1', [resource('A', ErrorSpec('Gone', 'gone')),
                                    resource('B', ErrorSpec('GONE', 'went'))])
        with pytest.raises(ContractError, match='named as the resource A'):
            ServiceSpec('s', 'v1', [resource('A', ErrorSpec('A', 'a'))])

    def test_the_order_errors_are_listed_in_changes_nothing(self):
        one, two = ErrorSpec('One', 'one'), ErrorSpec('Two', 'two')

        assert ResourceSpec('A', ORDER.fields, ('create',), errors={'create': [one, two]}) == \
            ResourceSpec('A', ORDER.fields, ('create',), errors={'create': [two, one]})


class TestRaising:
    def test_a_declared_error_is_answered_with_its_status_code_and_values(self):
        with pytest.raises(BusinessError) as caught:
            handler(raising(SHORT)).act('1', 'pay', {'how': 'card'})

        assert caught.value.status == 409
        assert caught.value.body() == {
            'detail': 'only 3 left', 'code': 'out_of_stock',
            'data': {'available': 3, 'price': '1.10', 'lines': [{'sku': 'A', 'missing': 2}]}}

    def test_an_error_the_operation_does_not_list_is_a_500_that_says_how_to_list_it(self, caplog):
        with pytest.raises(ContractViolation) as caught:
            handler(raising(Unlisted('secret reason'))).act('1', 'pay', {'how': 'card'})

        assert 'secret reason' not in str(caught.value)
        assert '@action(errors=[Unlisted])' in caplog.text

    def test_a_hook_that_raises_one_it_does_not_list_is_told_where(self, caplog):
        with pytest.raises(ContractViolation):
            handler(raising(None), create=raising(Unlisted())).create({})
        assert "errors={'create': [Unlisted]} on the resource" in caplog.text

    def test_values_that_break_the_contract_are_not_sent(self, caplog):
        for wrong in (OutOfStock(available=-1), OutOfStock(available='three'),
                      OutOfStock(available=None)):
            with pytest.raises(ContractViolation):
                handler(raising(wrong)).act('1', 'pay', {'how': 'card'})
        assert 'available: less than its minimum' in caplog.text
        assert 'three' not in caplog.text

    @pytest.mark.parametrize('name, call', [
        ('create', lambda h: h.create({})), ('update', lambda h: h.update('1', {'units': 2})),
        ('delete', lambda h: h.delete('1'))])
    def test_a_hook_refuses_its_write_with_one(self, name, call):
        error = {'create': AccountBlocked(), 'update': AlreadyPaid(), 'delete': AlreadyPaid()}[name]
        built = handler(raising(None), **{name: raising(error)})

        with pytest.raises(BusinessError) as caught:
            call(built)

        assert caught.value.code == error.code
        assert built.store.records() == [{'id': 1, 'units': 1}]

    def test_a_hook_that_yielded_undoes_its_work_before_the_answer(self):
        def pay(values):
            RAN.append('reserved')
            try:
                yield values
            except BaseException:
                RAN.append('released')
                raise
        built = handler(raising(None), create=pay)
        built.store.create = raising(OutOfStock(available=0))

        with pytest.raises(BusinessError):
            built.create({})
        assert RAN == ['reserved', 'ran', 'released']

    def test_a_refused_request_lets_its_idempotency_key_go(self):
        from remote_framework.idempotency import MemoryIdempotencyStore
        built = handler(raising(SHORT))
        built.idempotency = MemoryIdempotencyStore()

        for _ in range(2):
            with pytest.raises(BusinessError):
                built.act('1', 'pay', {'how': 'card'}, idempotency_key='k')
        assert RAN == ['ran', 'ran']      # tried again, as the caller asked


class TestAConflictTheServiceRaises:
    """``Conflict`` from an action is its answer; only a lost race runs it again."""

    def test_it_runs_once_and_keeps_its_reason(self):
        with pytest.raises(Conflict, match='already cancelled'):
            handler(raising(Conflict('already cancelled'))).act('1', 'pay', {'how': 'card'})
        assert RAN == ['ran']

    def test_a_hook_that_raises_it_runs_once_too(self):
        built = handler(raising(None), update=raising(Conflict('frozen')))

        with pytest.raises(Conflict, match='frozen'):
            built.update('1', {'units': 2})
        assert RAN == ['ran']

    def test_a_lost_race_still_runs_it_again(self):
        built = handler(None)

        def pay(record, how):
            RAN.append('ran')
            if len(RAN) == 1:
                built.store.update(1, {'units': 7})     # another request, in between
            return {'units': record['units'] + 1}
        built.actions['pay'] = pay

        assert built.act('1', 'pay', {'how': 'card'})['units'] == 8
        assert RAN == ['ran', 'ran']

    def test_a_hook_still_catches_a_lost_race_as_a_conflict(self):
        caught = []

        def change(record, changes):
            if not caught:
                built.store.update(1, {'units': 7})
            try:
                yield changes
            except Conflict as conflict:
                caught.append(conflict)
                raise
        built = handler(raising(None), update=change)

        assert built.update('1', {'units': 9})['units'] == 9
        assert len(caught) == 1


class TestCatching:
    def test_the_caller_gets_the_same_class_with_its_values_in_their_types(self):
        with pytest.raises(OutOfStock) as caught:
            served(SHORT).client().Order.pay(1, how='card')

        error = caught.value
        assert (error.message, error.available, error.price) == ('only 3 left', 3, Decimal('1.10'))
        assert error.lines == [Line(sku='A', missing=2)]
        assert (error.code, error.status_code) == ('out_of_stock', 409)
        assert isinstance(error, RemoteAPIError) and RAN == ['ran']

    def test_from_an_action_on_the_collection(self):
        with pytest.raises(OutOfStock):
            served(SHORT).client().Order.audit(units=5)

    def test_from_every_write(self):
        client = served(None, create=raising(AccountBlocked()), update=raising(AlreadyPaid()),
                        delete=raising(AlreadyPaid())).client()

        with pytest.raises(AccountBlocked) as caught:
            client.Order.create(units=1)
        assert caught.value.status_code == 403
        for write in (lambda: client.Order.update(1, units=2), lambda: client.Order.delete(1)):
            with pytest.raises(AlreadyPaid):
                write()

    def test_from_the_asynchronous_client(self):
        client = served(SHORT, create=raising(AccountBlocked()), update=raising(AlreadyPaid()),
                        delete=raising(AlreadyPaid())).async_client()

        async def run():
            with pytest.raises(OutOfStock):
                await client.Order.apay(1, how='card')
            with pytest.raises(AccountBlocked):
                await client.Order.acreate(units=1)
            with pytest.raises(AlreadyPaid):
                await client.Order.aupdate(1, units=2)
            with pytest.raises(AlreadyPaid):
                await client.Order.adelete(1)
        asyncio.run(run())

    def test_from_a_remote_model(self):
        class Order(RemoteModel, contract=Sales.Order):
            pass

        with served(SHORT, create=raising(AccountBlocked())).attach(Order):
            with pytest.raises(OutOfStock):
                Order.objects.get(id=1).pay(how='card')
            with pytest.raises(AccountBlocked):
                Order.objects.create(units=1)

    def test_from_a_django_model(self):
        from remote_framework.django import RemoteModel as DjangoModel

        class DjangoOrder(DjangoModel, contract=Sales.Order):
            class Meta:
                app_label = 'tests'
                managed = False
                default_manager_name = 'objects'

        running = served(SHORT, create=raising(AccountBlocked()), update=raising(AlreadyPaid()),
                         delete=raising(AlreadyPaid())).attach(DjangoOrder)
        with running:
            with pytest.raises(AccountBlocked):
                DjangoOrder.objects.create(units=1)
            order = DjangoOrder.objects.get(id=1)
            order.units = 2
            for refused in (order.save, order.delete):
                with pytest.raises(AlreadyPaid):
                    refused()
            with pytest.raises(OutOfStock):
                order.pay(how='card')

    def test_two_contracts_declaring_the_same_error_each_raise_their_own(self):
        def declare():
            class Closed(DomainError):
                """Closed."""

            @service(name='shop', version='v1')
            class Shop:
                class Till(Resource):
                    id: int = Field(pk=True)

                    @action(errors=[Closed])
                    def open(self) -> None: ...
            return Shop, Closed
        for shop, closed in (declare(), declare()):
            running = fake(shop, seed={'Till': [{'id': 1}]},
                           actions={'Till': {'open': raising(closed())}})
            with pytest.raises(closed):
                running.client().Till.open(1)

    def test_a_client_with_an_older_contract_still_gets_the_code(self):
        # What an operation answers can grow: a client that does not know the
        # error yet has it by its status, and its code to compare.
        response = answer(served(SHORT), 'POST', '/v1/orders/1/pay/', {'how': 'card'})
        from remote_framework.client import business_error
        assert business_error([contract_of(AlreadyPaid)], 409, response) is None
        assert RemoteConflict('x', 409, response).code == 'out_of_stock'

    def test_values_that_do_not_read_as_declared_leave_the_error_by_status(self):
        from remote_framework.client import business_error
        spec = [contract_of(OutOfStock)]

        assert business_error(spec, 409, {'code': 'out_of_stock', 'detail': 'x', 'data': {
            'available': 1, 'price': 'a lot'}}) is None
        assert business_error(spec, 409, 'not json') is None
        # Values a newer service added are ignored, and one it no longer sends is None.
        kept = business_error(spec, 409, {'code': 'out_of_stock', 'data': {'new': 1}})
        assert kept is not None and kept.available is None

    def test_a_value_under_a_sensitive_name_reaches_the_caller_and_not_the_logs(self):
        class Locked(DomainError):
            token: str

        from remote_framework.client import business_error
        error = business_error([contract_of(Locked)], 409,
                               {'code': 'locked', 'detail': 'x', 'data': {'token': 'abc'}})
        assert error is not None and error.token == 'abc'
        assert 'abc' not in repr(error.response_data)


def answer(running, method, path, body):
    response = running.app.handle(Request(
        method, path, '', Headers([('Content-Type', 'application/json')]),
        json.dumps(body).encode()))
    return json.loads(response.body)


def from_another_service(error):
    """``error`` as the client raises it: with the status it was answered with."""
    error.status_code = contract_of(type(error)).status
    return error


class TestAnotherServices:
    def test_one_this_operation_lists_too_is_passed_on(self):
        with pytest.raises(BusinessError) as caught:
            handler(raising(from_another_service(OutOfStock(available=1)))).act(
                '1', 'pay', {'how': 'card'})
        assert caught.value.code == 'out_of_stock'

    def test_one_it_does_not_list_is_answered_by_its_status_and_logged(self, caplog):
        caplog.set_level(logging.WARNING, logger='remote_framework')
        with pytest.raises(Conflict) as caught:
            handler(raising(from_another_service(Unlisted('row 7 of shard 2')))).act(
                '1', 'pay', {'how': 'card'})
        assert 'shard' not in str(caught.value) and 'row 7 of shard 2' in caplog.text

        with pytest.raises(DependencyFailed) as refused:
            handler(raising(from_another_service(AccountBlocked()))).act(
                '1', 'pay', {'how': 'card'})
        assert refused.value.status == 502

    def test_an_app_route_answers_its_own_error_whole_and_anothers_by_status(self):
        assert remote_error_answer(SHORT) == (409, {
            'detail': 'only 3 left', 'code': 'out_of_stock',
            'data': {'available': 3, 'price': '1.10', 'lines': [{'sku': 'A', 'missing': 2}]}}, [])
        status, body, _ = remote_error_answer(from_another_service(Unlisted('row 7')))
        assert status == 409 and 'row 7' not in repr(body) and 'code' not in body


class TestDocuments:
    def test_the_openapi_document_says_which_errors_each_operation_answers(self):
        document = to_openapi(contract_of(Sales))
        pay = document['paths']['/v1/orders/{id}/pay/']['post']

        assert pay['x-remote-errors'] == ['AlreadyPaid', 'OutOfStock']
        assert pay['responses']['409']['content']['application/json']['schema'] == {
            '$ref': '#/components/schemas/OutOfStock'}
        schema = document['components']['schemas']['OutOfStock']
        assert schema['properties']['code'] == {'const': 'out_of_stock'}
        assert schema['properties']['data']['required'] == ['available', 'price', 'lines']
        assert schema['description'].startswith('There are not enough units left.')

    def test_two_errors_with_one_status_and_what_the_status_already_meant_are_all_there(self):
        class Vanished(DomainError, status=404):
            pass

        class Moved(DomainError, status=404):
            pass
        spec = ServiceSpec('s', 'v1', [ResourceSpec('A', ORDER.fields, ('update',), errors={
            'update': [contract_of(Vanished), contract_of(Moved)]})])

        for method in ('put', 'patch'):
            response = to_openapi(spec)['paths']['/v1/as/{id}/'][method]['responses']['404']
            assert response['content']['application/json']['schema']['anyOf'] == [
                {'$ref': '#/components/schemas/remote.Error'},
                {'$ref': '#/components/schemas/Moved'}, {'$ref': '#/components/schemas/Vanished'}]

    def test_it_is_valid_openapi_and_comes_back_the_same_contract(self):
        from openapi_spec_validator import validate
        validate(to_openapi(contract_of(Sales)))

        assert loads(dumps(contract_of(Sales))) == contract_of(Sales)

    def test_a_contract_read_from_a_document_raises_errors_of_its_own(self):
        spec = loads(dumps(contract_of(Sales)))
        cls = error_class(next(e for e in spec.errors if e.code == 'out_of_stock'))

        assert cls.__name__ == 'OutOfStock' and cls is not OutOfStock
        error = pickle.loads(pickle.dumps(cls('few', available=2)))
        assert (error.message, error.available) == ('few', 2)

    @pytest.mark.parametrize('spoil, said', [
        (lambda d: d['paths']['/v1/orders/{id}/']['put'].pop('x-remote-errors'),
         'name different x-remote-errors'),
        (lambda d: d['paths']['/v1/orders/']['post'].update({'x-remote-errors': ['Nope']}),
         "names 'Nope'"),
        (lambda d: d['components']['schemas']['OutOfStock'].update({'x-remote-error': 500}),
         'status 500'),
        (lambda d: d['components']['schemas']['OutOfStock']['properties']['data'].pop('required'),
         'has to be required')])
    def test_a_document_edited_by_hand_is_refused_where_it_is_wrong(self, spoil, said):
        document = to_openapi(contract_of(Sales))
        spoil(document)
        with pytest.raises(ContractError, match=said):
            from_openapi(document)

    def test_the_protobuf_messages_do_not_hold_what_only_an_error_carries(self):
        pytest.importorskip('google.protobuf')
        from remote_framework.binding.protobuf import make_lock
        assert not {'Line', 'OutOfStock'} & set(make_lock(Sales)['messages'])


class TestChangingOne:
    def change(self, before, after):
        def spec(errors):
            return ServiceSpec('s', 'v1', [ResourceSpec('A', ORDER.fields, ('create',), errors={
                'create': errors} if errors else None)])
        return [(c.kind, c.what) for c in diff(spec(before), spec(after)).changes]

    def test_answering_another_error_or_one_less_is_compatible(self):
        gone = ErrorSpec('Gone', 'gone')

        assert self.change([], [gone]) == [(COMPATIBLE, 'can answer gone now (409)')]
        assert self.change([gone], []) == [(COMPATIBLE, 'no longer answers gone')]

    def test_another_status_breaks_and_so_does_a_value_that_goes(self):
        old = contract_of(OutOfStock)
        assert [kind for kind, _ in self.change([old], [
            ErrorSpec('OutOfStock', 'out_of_stock', 410, old.fields)])] == [BREAKING]
        assert [kind for kind, _ in self.change([old], [
            ErrorSpec('OutOfStock', 'out_of_stock', 409, old.fields[1:])])] == [BREAKING]

    def test_a_new_value_is_compatible_even_without_a_default(self):
        # It is read and never written: no client has to send it.
        old = ErrorSpec('OutOfStock', 'out_of_stock')
        assert [kind for kind, _ in self.change([old], [contract_of(OutOfStock)])] == [
            COMPATIBLE] * 3

    def test_an_actions_errors_are_compared_too(self):
        from dataclasses import replace
        pay = ORDER.action('pay')
        less = replace(ORDER, actions=(replace(pay, errors=()), ORDER.action('audit')))
        found = diff(ServiceSpec('s', 'v1', [less]), ServiceSpec('s', 'v1', [ORDER])).changes
        assert [(c.where, c.kind) for c in found] == [('Order.pay()', COMPATIBLE)] * 2


def test_the_code_is_none_when_a_service_sent_none():
    assert RemoteServerError('x', 500, 'plain text').code is None
    assert RemoteConflict('x', 409, {'detail': 'x'}).code is None
    assert RemoteConflict('x', 409, {'code': 7}).code is None
