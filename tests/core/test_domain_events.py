"""The events a contract declares: what is refused, what travels and what a change breaks."""
import datetime
import enum
import json
import types
from decimal import Decimal
from typing import Literal, Optional

import pytest

from remote_framework import (
    DomainError,
    DomainEvent,
    Field,
    Message,
    Resource,
    action,
    contract_of,
    request_context,
    service,
)
from remote_framework.concurrency import capture, restore
from remote_framework.context import current_context
from remote_framework.contract import EventSpec, FieldSpec, ResourceSpec, ServiceSpec, event_class
from remote_framework.contract_diff import diff
from remote_framework.contract_map import service_map
from remote_framework.exceptions import ConfigurationError, ContractError
from remote_framework.openapi import dumps, from_openapi, loads, to_openapi
from remote_framework.outbox import Event


class Line(Message):
    sku: str = Field(max_length=10)
    quantity: int = Field(ge=1, default=1)
    note: Optional[str]


class Channel(enum.Enum):
    WEB = 'web'
    SHOP = 'shop'


@service(name='orders', version='v1')
class Orders:
    class Order(Resource, operations=['list', 'get', 'create']):
        id: int = Field(pk=True)

    class OrderPlaced(DomainEvent):
        """An order was accepted."""
        order: int = Field(ref='Order')
        total: Decimal = Field(ge=0)
        placed: datetime.datetime
        lines: list[Line] = Field(min_items=1)
        channel: Channel = Field(default='web')
        coupon: Optional[str] = Field(deprecated='nobody uses it')

    class CatalogRebuilt(DomainEvent, type='com.example.catalog-rebuilt',
                         deprecated='read OrderPlaced'):
        pass


NOON = datetime.datetime(2027, 1, 1, 12, tzinfo=datetime.timezone.utc)


def placed(**values):
    return Orders.OrderPlaced(**{'order': 7, 'total': Decimal('9.50'), 'placed': NOON,
                                 'lines': [Line(sku='A-1')], **values})


def problems_of(declare):
    with pytest.raises(ContractError) as caught:
        declare()
    return '\n'.join(caught.value.problems)


class TestTheDeclaration:
    def test_the_contract_has_it_with_a_type_of_its_own(self):
        made, rebuilt = contract_of(Orders).events
        assert (made.name, made.type) == ('OrderPlaced', 'orders.v1.OrderPlaced')
        assert [field.name for field in made.fields] == [
            'order', 'total', 'placed', 'lines', 'channel', 'coupon']
        assert made.description == 'An order was accepted.'
        assert (rebuilt.type, rebuilt.deprecated, rebuilt.fields) == (
            'com.example.catalog-rebuilt', 'read OrderPlaced', ())
        assert contract_of(Orders.OrderPlaced) == made == contract_of(Orders).event('OrderPlaced')
        assert [message.name for message in contract_of(Orders).messages] == ['Line']
        with pytest.raises(KeyError, match='no event'):
            contract_of(Orders).event('Order')

    def test_it_is_built_by_name_and_whole(self):
        event = placed()
        assert event.channel == 'web' and event.coupon is None
        assert event == placed() and event != placed(order=8)
        assert repr(event) == '<OrderPlaced>'
        with pytest.raises(TypeError, match='unknown: totl; missing: lines, placed, total|'
                                            'unknown: totl; missing: total, placed, lines'):
            Orders.OrderPlaced(order=1, totl=2)
        with pytest.raises(TypeError, match='by name'):
            Orders.OrderPlaced(7)
        with pytest.raises(TypeError, match='declare a subclass'):
            DomainEvent()

    def test_what_has_no_meaning_in_an_event_is_refused(self):
        def declare():
            class Bad(DomainEvent, type='with space', deprecated=''):
                id: int = Field(pk=True)
                name: str = Field(filterable=True)
                secret: str = Field(write_only=True)
                as_dict: int
        said = problems_of(declare)
        for each in ("type 'with space'", 'deprecated takes the reason', 'has no identity',
                     'nothing inside an event is filtered', 'secret', 'as_dict: every event'):
            assert each in said

    @pytest.mark.parametrize('base', [Orders.OrderPlaced, Resource])
    def test_it_inherits_nothing(self, base):
        def declare():
            type('Bad', (base, DomainEvent) if base is Resource else (base,), {})
        with pytest.raises((ContractError, TypeError)):
            declare()

    def test_two_things_are_never_called_alike(self):
        class Placed(Message):
            x: int

        class Refused(DomainError):
            pass

        def declare(attributes, **fields):
            class Order(Resource, operations=['list', 'get']):
                id: int = Field(pk=True)
                inside: Placed

                @action(errors=[Refused])
                def close(self) -> None: ...
            service(name='shop', version='v1')(type('Shop', (), {
                'Order': Order, **attributes}))

        def event(name, given=''):
            return types.new_class(name, (DomainEvent,), {'type': given})
        assert 'named as the message Placed' in problems_of(
            lambda: declare({'Placed': event('Placed')}))
        assert 'named as the error Refused' in problems_of(
            lambda: declare({'Refused': event('Refused')}))
        assert 'named as the resource Order' in problems_of(
            lambda: declare({'ORDER': event('ORDER')}))
        assert 'named as the event Sent' in problems_of(
            lambda: declare({'Sent': event('Sent'), 'SENT': event('SENT')}))
        assert "have the type 'same'" in problems_of(
            lambda: declare({'Sent': event('Sent', 'same'), 'Gone': event('Gone', 'same')}))
        assert 'type of more than 100 characters' in problems_of(
            lambda: declare({'E' * 100: event('E' * 100)}))
        assert 'Call the attribute Sent' in problems_of(lambda: declare({'Other': event('Sent')}))
        assert 'already belongs to Orders' in problems_of(
            lambda: declare({'OrderPlaced': Orders.OrderPlaced}))

    def test_a_reference_leads_to_a_resource_of_the_service(self):
        def declare():
            @service(name='shop', version='v1')
            class Shop:
                class Order(Resource):
                    id: int = Field(pk=True)

                class Sent(DomainEvent):
                    order: int = Field(ref='Ordr')
        assert 'Sent.order refers to Ordr' in problems_of(declare)

    def test_a_service_with_no_name_is_told_that_and_not_of_its_events(self):
        def declare():
            @service(name='The Shop')
            class Shop:
                class Order(Resource):
                    id: int = Field(pk=True)

                class Sent(DomainEvent):
                    order: int
        said = problems_of(declare)
        assert 'The Shop' in said and 'no version' in said and 'Sent' not in said

    def test_a_contract_built_by_hand_gives_it_the_same_type(self):
        order = ResourceSpec(name='Order', fields=[FieldSpec('id', int, pk=True)])
        spec = ServiceSpec('shop', 'v2', [order], events=[EventSpec('Sent')])
        assert spec.events == (EventSpec('Sent', 'shop.v2.Sent'),)
        with pytest.raises(ContractError, match='list of EventSpec'):
            ServiceSpec('shop', 'v2', [order], events=['Sent'])


class TestTheDocument:
    def test_it_reads_back_as_it_was(self):
        spec = contract_of(Orders)
        assert loads(dumps(spec)) == spec
        schema = to_openapi(spec)['components']['schemas']['OrderPlaced']
        assert schema['x-remote-event'] == 'orders.v1.OrderPlaced'
        assert schema['required'] == [field.name for field in spec.events[0].fields]
        assert schema['properties']['channel']['default'] == 'web'
        # Nothing but the schema says it: no path leads to an event.
        assert 'OrderPlaced' not in json.dumps(to_openapi(spec)['paths'])

    def test_what_was_edited_by_hand_is_refused(self):
        document = to_openapi(contract_of(Orders))
        del document['components']['schemas']['OrderPlaced']['required']
        document['components']['schemas']['CatalogRebuilt']['x-remote-event'] = ''
        with pytest.raises(ContractError) as caught:
            from_openapi(document)
        assert 'every property of an event has to be required' in str(caught.value)
        assert 'x-remote-event is the type' in str(caught.value)

    def test_a_consumer_can_read_with_the_document_alone(self):
        spec = loads(dumps(contract_of(Orders)))
        read = Event.now(placed()).read(spec)
        assert type(read) is event_class(spec.event('OrderPlaced')) is not Orders.OrderPlaced
        assert read.total == Decimal('9.50') and read.lines[0].sku == 'A-1'

    def test_the_map_says_what_each_service_sends(self):
        page = service_map([contract_of(Orders)])
        assert '| `OrderPlaced` | `orders.v1.OrderPlaced` | `order` (refers to `Order`)' in page
        assert '| `CatalogRebuilt` (deprecated: read OrderPlaced) |' in page


class TestTheEnvelope:
    def test_it_travels_as_a_cloud_event(self):
        with request_context(user_id='7', tenant='acme', correlation_id='abc'):
            event = Event.now(placed())
        found = json.loads(event.to_json())
        assert found == {
            'specversion': '1.0', 'id': event.id, 'source': '/orders',
            'type': 'orders.v1.OrderPlaced', 'time': event.created.isoformat(),
            'datacontenttype': 'application/json', 'authtype': 'app_user', 'authid': '7',
            'tenantid': 'acme', 'correlationid': 'abc',
            'data': {'order': 7, 'total': '9.50', 'placed': '2027-01-01T12:00:00Z',
                     'lines': [{'sku': 'A-1', 'quantity': 1, 'note': None}],
                     'channel': 'web', 'coupon': None}}
        # What the specification allows the name of an attribute to be.
        assert all(name.isalnum() and name.islower() and len(name) <= 20 for name in found)
        received = Event.from_json(event.to_json())
        assert received == event
        with restore(received.context):
            assert (current_context().user_id, current_context().tenant) == ('7', 'acme')

    def test_every_part_of_the_context_arrives(self):
        context = {'tenant': 'a', 'user_id': 'b', 'correlation_id': 'c', 'deadline_ms': 5,
                   'traceparent': 'd', 'tracestate': 'e'}
        assert Event.from_json(
            Event.now(placed(), context=context).to_json()).context == context
        with pytest.raises(ValueError, match='plan: the context'):
            Event.now(placed(), context={'plan': 'gold'})

    def test_what_capture_gives_has_a_place(self):
        # A key added to it would be dropped from every declared event.
        from remote_framework.deadlines import deadline
        from remote_framework.observability import TraceContext, reset_trace, set_trace
        trace = TraceContext.from_header('00-' + 'a' * 32 + '-' + 'b' * 16 + '-01', state='x=1')
        token = set_trace(trace)
        try:
            with request_context(user_id='7', tenant='acme', correlation_id='abc'), deadline(5):
                context = capture()
        finally:
            reset_trace(token)
        assert len(context) == 6
        assert Event.from_json(Event.now(placed(), context=context).to_json()).context == context

    def test_an_event_of_no_contract_travels_as_it_did(self):
        event = Event.now('order-placed', {'total': Decimal('1.5')}, {'user_id': '7', 'x': 1})
        assert json.loads(event.to_json()) == {
            'id': event.id, 'type': 'order-placed', 'created': event.created.isoformat(),
            'data': {'total': '1.5'}, 'context': {'user_id': '7', 'x': 1}}
        assert Event.from_json(event.to_json()) == event

    def test_a_cloud_event_of_anybody_is_read(self):
        # The example of the specification, with its data in JSON.
        event = Event.from_json('''{
            "specversion" : "1.0", "type" : "com.github.pull_request.opened",
            "source" : "https://github.com/cloudevents/spec/pull", "subject" : null,
            "id" : "A234-1234-1234", "time" : "2018-04-05T17:31:00Z",
            "comexampleextension1" : "value", "comexampleothervalue" : 5,
            "authtype": "service_account", "authid": "deployer", "tenantid": null,
            "data" : {"much": "wow"}}''')
        assert event.created == datetime.datetime(2018, 4, 5, 17, 31, tzinfo=datetime.timezone.utc)
        # Its principal is no user of ours, so nothing is done in its name.
        assert event.context == {} and event.data == {'much': 'wow'}
        assert event.source == 'https://github.com/cloudevents/spec/pull'
        least = Event.from_json('{"specversion": "1.0", "type": "a", "source": "b", "id": "c"}')
        assert least.data == {} and least.created.tzinfo is not None

    @pytest.mark.parametrize('changes, said', [
        ({'specversion': '2.0'}, 'version other than 1.0'),
        ({'id': ''}, 'without id'), ({'source': None}, 'without source'),
        ({'data_base64': 'AA=='}, 'not JSON')])
    def test_one_that_cannot_be_read_says_why(self, changes, said):
        found = {**json.loads(Event.now(placed()).to_json()), **changes}
        with pytest.raises(ValueError, match=said):
            Event.from_json(json.dumps(found))


class TestTheCheck:
    def test_it_is_read_as_its_class(self):
        sent = placed(channel=Channel.SHOP, lines=[Line(sku='A-1', quantity=3, note='x')])
        read = Event.from_json(Event.now(sent).to_json()).read(Orders)
        assert type(read) is Orders.OrderPlaced
        assert (read.total, read.placed, read.channel) == (Decimal('9.50'), NOON, 'shop')
        assert type(read.lines[0]) is Line and read.lines[0].quantity == 3
        assert Event.now(Orders.CatalogRebuilt()).read(Orders) == Orders.CatalogRebuilt()

    def test_what_is_no_event_of_the_contract_is_none(self):
        assert Event.now('something-else', {}).read(Orders) is None
        with pytest.raises(TypeError, match='@service'):
            Event.now(placed()).read(Orders.Order)

    def test_a_field_it_was_written_without_is_read_with_its_default_at_any_depth(self):
        event = Event.now('orders.v1.OrderPlaced', {
            'order': 7, 'total': '1', 'placed': '2027-01-01T12:00:00Z', 'lines': [{'sku': 'A-1'}]})
        read = event.read(Orders)
        assert (read.channel, read.coupon) == ('web', None)
        assert read.lines == [Line(sku='A-1', quantity=1, note=None)]
        document = loads(dumps(contract_of(Orders)))      # with no class that fills them in
        assert event.read(document).lines[0].quantity == 1

    def test_one_written_before_the_contract_had_it_is_read(self):
        # Sent by outbox.add('com.example.catalog-rebuilt', {}) and still in a queue.
        old = Event.from_json(Event.now('com.example.catalog-rebuilt', {}).to_json())
        assert old.read(Orders) == Orders.CatalogRebuilt()

    @pytest.mark.parametrize('wrong, said', [
        ({'order': 'hunter2'}, 'order not an integer'),
        ({'total': Decimal(-1)}, 'total less than its minimum'),
        ({'total': None}, 'total null'),
        ({'placed': datetime.datetime(2027, 1, 1)}, 'placed a date-time with no offset'),
        ({'placed': 'hunter2'}, 'placed not an RFC 3339'),
        ({'lines': []}, 'lines a list of 0 items'),
        ({'lines': 7}, 'lines not a list'),
        ({'lines': [{'sku': 'hunter2-hunter2'}]}, 'sku longer'),
        ({'channel': 'hunter2'}, 'channel not one of the choices')])
    def test_one_that_breaks_the_contract_is_not_written(self, wrong, said):
        with pytest.raises(ValueError, match=said) as caught:
            Event.now(placed(**wrong))
        assert 'OrderPlaced was not written' in str(caught.value)
        assert 'hunter2' not in str(caught.value)

    def test_a_date_that_is_text_already_is_taken(self):
        # As the record a hook is given has it, in some stores.
        assert Event.now(placed(placed='2027-01-01T12:00:00Z', total='9.50')).read(
            Orders) == placed()

    def test_one_of_no_service_has_no_type(self):
        class Loose(DomainEvent):
            pass
        with pytest.raises(ConfigurationError, match='in no service'):
            Event.now(Loose())
        with pytest.raises(TypeError, match='says its own data'):
            Event.now(placed(), {})
        with pytest.raises(TypeError, match='takes its data too'):
            Event.now('order-placed')

    def test_what_is_read_names_the_fields_and_not_the_values(self):
        event = Event.now('orders.v1.OrderPlaced', {
            'order': 'hunter2', 'placed': None, 'total': '1', 'lines': [{'quantity': 'x'}]})
        with pytest.raises(ValueError) as caught:
            event.read(Orders)
        assert str(caught.value) == (
            f'the event {event.id} is not the OrderPlaced that orders v1 declares: order not an '
            f'integer; placed null, and it never is; lines an element is a Line with sku '
            f'missing; quantity not an integer')
        with pytest.raises(ValueError, match='not a JSON object'):
            Event('x', 'orders.v1.OrderPlaced', NOON, ['x']).read(Orders)


# --- two versions of one contract -----------------------------------------------------


def contract(version='v1', *, given='', events=True, deprecated=None, **fields):
    """A contract with the event Sent, whose fields are ``name=(annotation, Field(...))``."""
    def body(namespace):
        namespace['__annotations__'] = {name: each[0] for name, each in fields.items()}
        namespace.update({name: each[1] for name, each in fields.items()})
    made = types.new_class(
        'Sent', (DomainEvent,), {'type': given, 'deprecated': deprecated}, body)

    class Order(Resource):
        id: int = Field(pk=True)
    shop = type('Shop', (), {'Order': Order, **({'Sent': made} if events else {})})
    return service(name='shop', version=version)(shop)


def message(name, **fields):
    def body(namespace):
        namespace['__annotations__'] = {each: value[0] for each, value in fields.items()}
        namespace.update({each: value[1] for each, value in fields.items()})
    return types.new_class(name, (Message,), {}, body)


#: A field before and after, and the values it may be sent with: every one its contract
#: takes that the other might not.
CHANGES = {
    'the same': ((int, Field()), (int, Field()), [1], [1]),
    'a field more, with a default': (None, (int, Field(default=3)), [None], [1, 3]),
    'a field more, that can be null': (None, (Optional[int], Field()), [None], [1, None]),
    'a field more': (None, (int, Field()), [None], [1]),
    'a field less': ((int, Field(deprecated='x')), None, [1], [None]),
    'another type': ((int, Field()), (str, Field()), [1], ['a']),
    'a list': ((int, Field()), (list[int], Field()), [1], [[1]]),
    'null now': ((int, Field()), (Optional[int], Field()), [1], [1, None]),
    'never null now': ((Optional[int], Field()), (int, Field()), [1, None], [1]),
    'a choice more': ((Literal['a'], Field()), (Literal['a', 'b'], Field()), ['a'], ['a', 'b']),
    'a choice less': ((Literal['a', 'b'], Field()), (Literal['a'], Field()), ['a', 'b'], ['a']),
    'choices now': ((str, Field()), (Literal['a'], Field()), ['a', 'z'], ['a']),
    'longer': ((str, Field(max_length=2)), (str, Field(max_length=4)), ['ab'], ['abcd']),
    'shorter': ((str, Field(max_length=4)), (str, Field(max_length=2)), ['abcd'], ['ab']),
    'a higher minimum': ((int, Field(ge=1)), (int, Field(ge=5)), [1], [5]),
    'a lower minimum': ((int, Field(ge=5)), (int, Field(ge=1)), [5], [1]),
    'fewer items': ((list[int], Field(max_items=3)), (list[int], Field(max_items=1)),
                    [[1, 2, 3]], [[1]]),
    'more items': ((list[int], Field(max_items=1)), (list[int], Field(max_items=3)),
                   [[1]], [[1, 2, 3]]),
    'another pattern': ((str, Field(pattern='^a')), (str, Field(pattern='^b')), ['a'], ['b']),
    'another default': ((int, Field(default=1)), (int, Field(default=2)), [1], [2]),
    'a message with a field more': (
        (message('Part', x=(int, Field())), Field()),
        (message('Part', x=(int, Field()), y=(int, Field())), Field()),
        [{'x': 1}], [{'x': 1, 'y': 2}]),
    'a message with a field more and its default': (
        (list[message('Part', x=(int, Field()))], Field()),
        (list[message('Part', x=(int, Field()), y=(int, Field(default=2)))], Field()),
        [[{'x': 1}]], [[{'x': 1, 'y': 5}]]),
    'a message of another name': (
        (message('Part', x=(int, Field())), Field()),
        (message('Piece', x=(int, Field())), Field()), [{'x': 1}], [{'x': 1}]),
    'a message with another type inside': (
        (message('Part', x=(int, Field())), Field()),
        (message('Part', x=(str, Field())), Field()), [{'x': 1}], [{'x': 'a'}]),
}


class TestAChange:
    @pytest.mark.parametrize('name', CHANGES)
    def test_it_is_breaking_when_one_contract_cannot_read_what_the_other_wrote(self, name):
        """The rule itself, and not a list of what it should answer: written with each
        contract, read with the other."""
        before, after, sent_before, sent_after = CHANGES[name]
        old = contract(**({} if before is None else {'x': before}))
        new = contract(**({} if after is None else {'x': after}))

        def refused(writer, reader, values):
            for value in values:
                says = {'x': value} if contract_of(writer.Sent).fields else {}
                event = Event.from_json(Event.now(writer.Sent(**says)).to_json())
                try:
                    read = event.read(reader)
                except ValueError:
                    return True
                for field in contract_of(reader.Sent).fields:
                    if not says:       # written before the field existed
                        assert read.x == (field.default if field.has_default else None)
            return False
        # A field that is gone is not refused when it could be missing, and the value is
        # lost all the same.
        broken = (refused(old, new, sent_before) or refused(new, old, sent_after)
                  or after is None)
        assert bool(diff(contract_of(old), contract_of(new)).breaking) is broken

    def test_each_says_what_it_does(self):
        old = contract(a=(int, Field()), b=(int, Field(ref='Order')), c=(int, Field(default=1)),
                       d=(Literal['x', 'y'], Field()), e=(int, Field(deprecated='no')),
                       f=(int, Field(ref='stock.Item')), g=(Optional[int], Field()))
        new = contract(b=(int, Field()), c=(int, Field()), d=(Literal['x', 'z'], Field()),
                       e=(int, Field(ref='Order')), f=(int, Field(ref='stock.Box')),
                       g=(Optional[int], Field(default=3, deprecated='no')),
                       h=(int, Field()))
        found = diff(contract_of(old), contract_of(new))
        assert found.fails
        said = {(change.where, change.kind): change for change in found.changes}
        assert 'never deprecated' in said['Sent.a', 'breaking'].what
        assert said['Sent.a', 'breaking'].unannounced
        assert 'no longer declared a reference' in said['Sent.b', 'compatible'].what
        assert 'has no default now' in said['Sent.c', 'breaking'].what
        assert 'one of x, z now' in said['Sent.d', 'compatible'].what
        assert 'instead of stock.Item' in said['Sent.f', 'breaking'].what
        assert 'is deprecated now' in said['Sent.g', 'compatible'].what
        assert 'with no default' in said['Sent.h', 'breaking'].what
        assert [change.what for change in found.changes if change.where == 'Sent.e'] == [
            'is declared a reference to Order', 'is no longer deprecated']

    def test_an_event_less_breaks_and_one_more_does_not(self):
        with_it, without = contract_of(contract()), contract_of(contract(events=False))
        assert diff(without, with_it).changes[0].what == 'was added'
        assert not diff(without, with_it).breaking
        [change] = diff(with_it, without).changes
        assert change.breaking and change.unannounced
        # Told first, a new version may leave it out.
        told = contract_of(contract(deprecated='read Other'))
        assert 'is deprecated now' in diff(with_it, told).changes[0].what
        assert 'no longer deprecated' in diff(told, with_it).changes[0].what
        assert diff(told, without).fails
        assert not diff(told, contract_of(contract('v2', events=False))).fails

    def test_another_type_is_another_event(self):
        ours, other = contract_of(contract()), contract_of(contract(given='sent'))
        assert 'has the type sent instead of shop.v1.Sent' in diff(ours, other).breaking[0].what
        # A new version gives each its own, and that is no news.
        assert diff(ours, contract_of(contract('v2'))).changes == ()
        assert diff(other, contract_of(contract('v2'))).breaking

    def test_a_new_version_that_keeps_the_type_sends_it_to_the_consumers_of_the_old(self):
        old = contract_of(contract(given='sent', x=(int, Field())))
        found = diff(old, contract_of(contract('v2', given='sent', x=(str, Field()))))
        assert found.fails and 'give it another' in found.breaking[0].what
        same = diff(old, contract_of(contract(given='sent', x=(str, Field()))))
        assert same.fails and 'give it another' not in same.breaking[0].what
        assert not diff(old, contract_of(contract('v2', given='sent', x=(int, Field())))).fails
        assert not diff(contract_of(contract(x=(int, Field()))),
                        contract_of(contract('v2', x=(str, Field())))).fails

    def test_a_contract_exported_before_it_had_events_compares(self):
        before = loads(dumps(contract_of(contract(events=False))))
        assert not diff(before, contract_of(contract())).breaking

