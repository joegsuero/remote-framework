"""The client against the library's own servers, over a real table.

Every other test checks one side against a stand-in for the other, and that is
how four filters shipped returning the wrong rows: the client put a shape on
the wire that the stand-in accepted and dj-url-filter read differently. Here
the URL the client builds is handed to a real server over ``auth.User`` --
both of them: the ``RemoteFrameworkMixin`` view, and the server generated
from a contract by ``serve()`` -- and the answer is compared with what the
local ORM gives for the same expression.

The local ORM is the oracle: ``RemoteUser.objects`` has to mean what
``User.objects`` means.
"""
import datetime
import re
import types
from typing import Optional

import pytest
import responses
from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client
from django.urls import include, path
from django.utils import timezone
from rest_framework import serializers, viewsets
from rest_framework.test import APIRequestFactory

from remote_framework import Field, Resource, service
from remote_framework.exceptions import InvalidFilter, RemoteConnectionError
from remote_framework.mixins import RemoteFrameworkMixin
from remote_framework.server import serve
from tests.models import RemoteUser

USERS_URL = f"{settings.REMOTE_MODEL_BASE_URL}/users/"


def moment(days):
    value = datetime.datetime(2024, 1, 1, 10, 0) + datetime.timedelta(days=days)
    # Django 4.2 defaults to USE_TZ=False and 5.x to True, and SQLite refuses
    # an aware datetime under the first.
    if settings.USE_TZ:
        return timezone.make_aware(value, datetime.timezone.utc)
    return value


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ['id', 'username', 'is_staff', 'last_login', 'date_joined']


class UserViewSet(RemoteFrameworkMixin, viewsets.ReadOnlyModelViewSet):
    queryset = User.objects.order_by('id')
    serializer_class = UserSerializer
    remote_fields = ['id', 'username', 'is_staff', 'last_login', 'date_joined']


@service(name='cuentas', version='v1')
class Cuentas:
    """``auth.User`` as a contract, declaring every filter the queries use."""

    class User(Resource):
        id: int = Field(pk=True)
        username: str = Field(max_length=150,
                              filterable=['exact', 'in', 'icontains'])
        is_staff: bool = Field(filterable=True)
        last_login: Optional[datetime.datetime] = Field(filterable=['isnull'])
        date_joined: datetime.datetime = Field(filterable=['gt'],
                                               orderable=True)


def mixin_server():
    view = UserViewSet.as_view({'get': 'list'})
    factory = APIRequestFactory()

    def answer(request):
        response = view(factory.get(request.path_url))
        response.render()
        return response.status_code, response.content

    return answer


def contract_server(settings):
    # Mounted where the client looks: base_url ends in /api/v1, and the
    # binding serves User at v1/users/.
    urls = types.ModuleType('contract_urls')
    urls.urlpatterns = [path('api/', include(
        serve(Cuentas, User=User.objects.all())))]
    settings.ROOT_URLCONF = urls
    client = Client()

    def answer(request):
        response = client.get(request.path_url)
        return response.status_code, response.content

    return answer


@pytest.fixture(params=['mixin', 'contract'])
def wire(request, db, settings):
    """Serve ``auth.User``, behind the mocked HTTP layer, from each server."""
    if request.param == 'contract':
        # The contract sends date-times with their offset, which needs it.
        settings.USE_TZ = True
    User.objects.create(username='ana', is_staff=True, last_login=moment(0),
                        date_joined=moment(0))
    User.objects.create(username='bea', last_login=None, date_joined=moment(1))
    User.objects.create(username='carla', last_login=moment(0),
                        date_joined=moment(2))
    User.objects.create(username='dora', last_login=None, date_joined=moment(3))

    answer = (contract_server(settings) if request.param == 'contract'
              else mixin_server())

    def reply(outgoing):
        status, content = answer(outgoing)
        return status, {'Content-Type': 'application/json'}, content

    RemoteUser.objects.reset_backend()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.add_callback(responses.GET, re.compile(re.escape(USERS_URL)),
                          callback=reply)
        yield mock
    RemoteUser.objects.reset_backend()


#: The same expression, applied to the remote manager and to the local one.
QUERIES = {
    'in': lambda qs: qs.filter(username__in=['ana', 'carla']),
    'in over booleans': lambda qs: qs.filter(is_staff__in=[True]),
    'exclude in': lambda qs: qs.exclude(username__in=['ana', 'carla']),
    'empty in': lambda qs: qs.filter(username__in=[]),
    'exclude empty in': lambda qs: qs.exclude(username__in=[]),
    'in with a None member': lambda qs: qs.filter(username__in=['ana', None]),
    'None': lambda qs: qs.filter(last_login=None),
    'exact None': lambda qs: qs.filter(last_login__exact=None),
    'exclude None': lambda qs: qs.exclude(last_login=None),
    'isnull': lambda qs: qs.filter(last_login__isnull=True),
    'exclude isnull': lambda qs: qs.exclude(last_login__isnull=False),
    'boolean': lambda qs: qs.filter(is_staff=True),
    'exclude boolean': lambda qs: qs.exclude(is_staff=True),
    'datetime range': lambda qs: qs.filter(date_joined__gt=moment(1)),
    'exclude datetime range': lambda qs: qs.exclude(date_joined__gt=moment(1)),
    'text': lambda qs: qs.filter(username__icontains='AR'),
    'chained': lambda qs: qs.filter(last_login=None).exclude(
        username__in=['dora']),
    'ordering': lambda qs: qs.order_by('-date_joined'),
    # Each leaves out its own; one exclude(**both) left out neither.
    'chained excludes': lambda qs: qs.exclude(is_staff=True).exclude(
        username__in=['bea']),
    'the same filter twice': lambda qs: qs.filter(is_staff=False).filter(
        is_staff=False),
    'slice': lambda qs: qs[:2],
}


@pytest.mark.parametrize('name', QUERIES)
def test_the_remote_orm_answers_what_the_local_one_does(wire, name):
    query = QUERIES[name]

    remote = [user.username for user in query(RemoteUser.objects.all())]
    local = [user.username for user in query(User.objects.order_by('id'))]

    assert remote == local


@pytest.mark.parametrize('query', [
    lambda qs: qs,
    lambda qs: qs.filter(last_login=None),
    lambda qs: qs.exclude(username__in=['ana']),
], ids=['everything', 'filtered', 'excluded'])
def test_count_asks_for_the_number_and_not_the_rows(wire, query):
    # count() sends limit=0, which DRF on its own reads as "no limit": the
    # count came out right, after downloading the whole table.
    assert query(RemoteUser.objects.all()).count() == (
        query(User.objects.all()).count())

    (call,) = wire.calls
    assert call.response.json()['results'] == []


def test_an_empty_in_is_answered_without_asking(wire):
    # Sent, it would be no parameter at all, and the server would answer with
    # every row.
    assert list(RemoteUser.objects.filter(username__in=[])) == []
    assert RemoteUser.objects.filter(username__in=[]).count() == 0
    assert len(wire.calls) == 0


def test_a_value_containing_the_separator_is_refused_not_split(wire):
    with pytest.raises(InvalidFilter, match="contains ','"):
        list(RemoteUser.objects.filter(username__in=['ana,bea']))

    assert len(wire.calls) == 0


def test_none_with_an_ordering_lookup_is_refused_as_the_orm_refuses_it(wire):
    with pytest.raises(ValueError):
        list(User.objects.filter(date_joined__gt=None))

    with pytest.raises(InvalidFilter, match='date_joined__isnull=True'):
        list(RemoteUser.objects.filter(date_joined__gt=None))


@pytest.mark.parametrize('evaluate', [list, lambda qs: qs.count(),
                                      lambda qs: qs.get()],
                         ids=['iteration', 'count', 'get'])
def test_a_refused_filter_is_not_reported_as_a_connection_failure(wire,
                                                                  evaluate):
    # Every queryset path wraps unexpected errors as RemoteConnectionError; a
    # mistake in the query has to come through as itself.
    queryset = RemoteUser.objects.filter(username__in=['a,b'])

    with pytest.raises(InvalidFilter) as caught:
        evaluate(queryset)

    assert not isinstance(caught.value, RemoteConnectionError)


@service(name='cuentas', version='v1')
class CuentasEnPaginas:
    """``auth.User`` in pages of 50."""

    class User(Resource, page_size=50, max_page_size=50):
        id: int = Field(pk=True, orderable=True)
        username: str = Field(max_length=150)


class TestTheClientFollowsThePages:
    """The plan's acceptance test for task 2.2, against the generated server."""

    def test_twelve_hundred_rows_in_pages_of_fifty_come_back_whole(self, db, settings):
        settings.USE_TZ = True
        User.objects.bulk_create(User(username=f'u{n:04d}') for n in range(1200))
        urls = types.ModuleType('paged_urls')
        urls.urlpatterns = [path('api/', include(
            serve(CuentasEnPaginas, User=User.objects.all())))]
        settings.ROOT_URLCONF = urls
        client = Client()

        def reply(outgoing):
            response = client.get(outgoing.path_url)
            return (response.status_code, {'Content-Type': 'application/json'},
                    response.content)

        with responses.RequestsMock() as wire:
            wire.add_callback(responses.GET, re.compile(re.escape(USERS_URL)),
                              callback=reply)
            RemoteUser.objects.reset_backend()
            names = [user.username for user in RemoteUser.objects.order_by('id')]

            assert len(wire.calls) == 24

        assert names == [f'u{n:04d}' for n in range(1200)]

