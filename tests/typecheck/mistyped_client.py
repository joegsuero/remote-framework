"""The typed client used wrong, which mypy has to refuse line by line.

As in ``mistyped_contract.py``: each line that must fail names its error code.
"""

from remote_framework.client import client
from tests.typecheck.orders_client import OrdersClient
from tests.typecheck.typed_contract import Orders

orders = client(OrdersClient)
order = orders.Order.get(7)

print(order.totl)   # error: attr-defined
print(orders.Ordr)   # error: attr-defined
orders.Order.cancle(7)   # error: attr-defined
orders.Order.update(7, note='x')   # error: attr-defined
orders.Order.get('seven')   # error: arg-type
orders.Order.cancel(7, reason=3)   # error: arg-type
orders.Order.cancel(reason='late')   # error: call-arg
orders.Order.cancel(7, 'late')   # error: call-arg
orders.Order.create(channel='web')   # error: call-arg
orders.Order.create(channel='phone', lines=[])   # error: arg-type
orders.Order.create(channel='web', lines=[], total=3)   # error: call-arg
orders.Order.objects.filter(note='x')   # error: call-arg
orders.Order.objects.filter(channel__in='web')   # error: arg-type
orders.Order.objects.order_by('note')   # error: arg-type
orders.Order.objects.bulk_create([7])   # error: list-item
orders.Order.objects.with_related(product=orders.Order)   # error: call-arg
orders.Order.objects.with_related(lines__product=Orders.Order)   # error: arg-type
orders.Order.objects.search('x')   # error: attr-defined
order.delete()   # error: attr-defined
order.status = 'lost'   # error: assignment
for each in orders.Order.objects.filter(channel='web'):
    print(each.placd)   # error: attr-defined
