"""End-to-end tests that start from ``Model.objects``.

These are the tests that would have caught the backend factory bug: nothing is
injected here. The manager has to resolve, build and configure a real
``HttpBackend`` on its own, and that backend talks to a mocked HTTP layer.
"""
import pytest
import responses
from django.test import override_settings

from remote_framework.exceptions import ObjectDoesNotExist
from tests.models import SAMPLE_PRODUCTS, FakeProduct

BASE_URL = 'http://testserver/api/v1'
LIST_URL = f'{BASE_URL}/products/'


def detail_url(pk):
    return f'{LIST_URL}{pk}/'


@pytest.fixture(autouse=True)
def fresh_manager_backend():
    """Drop the manager's cached backend around each test.

    The manager caches its backend for the life of the process, so a test that
    changed settings would otherwise leak into the next one.
    """
    FakeProduct.objects.reset_backend()
    yield
    FakeProduct.objects.reset_backend()


class TestManagerBuildsRealBackend:
    """The manager path must produce a usable backend instance."""

    def test_get_backend_returns_an_instance_not_a_class(self):
        from remote_framework.backends.http import HttpBackend

        backend = FakeProduct.objects.get_backend()

        assert isinstance(backend, HttpBackend)
        assert not isinstance(backend, type)

    def test_backend_is_cached_across_calls(self):
        assert FakeProduct.objects.get_backend() is FakeProduct.objects.get_backend()

    def test_reset_backend_forces_a_rebuild(self):
        first = FakeProduct.objects.get_backend()
        FakeProduct.objects.reset_backend()

        assert FakeProduct.objects.get_backend() is not first

    @override_settings(REMOTE_MODEL_BACKEND='does-not-exist')
    def test_unknown_backend_name_reports_the_name(self):
        from remote_framework.exceptions import RemoteConnectionError

        with pytest.raises(RemoteConnectionError, match='does-not-exist'):
            FakeProduct.objects.get_backend()


class TestReadFlow:
    """``Model.objects`` reads, all the way down to the wire."""

    @responses.activate
    def test_all_returns_model_instances(self):
        responses.add(
            responses.GET, LIST_URL,
            json={'count': len(SAMPLE_PRODUCTS), 'results': SAMPLE_PRODUCTS},
            status=200,
        )

        products = list(FakeProduct.objects.all())

        assert len(products) == len(SAMPLE_PRODUCTS)
        assert all(isinstance(p, FakeProduct) for p in products)
        assert products[0].name == 'Widget'

    @responses.activate
    def test_filter_sends_lookups_as_query_params(self):
        responses.add(
            responses.GET, LIST_URL,
            json={'count': 1, 'results': [SAMPLE_PRODUCTS[0]]},
            status=200,
        )

        list(FakeProduct.objects.filter(price__lt=10, category='tools'))

        params = responses.calls[0].request.params
        assert params['price__lt'] == '10'
        assert params['category'] == 'tools'

    @responses.activate
    def test_exclude_is_sent_with_the_exclude_prefix(self):
        responses.add(
            responses.GET, LIST_URL,
            json={'count': 0, 'results': []}, status=200,
        )

        list(FakeProduct.objects.exclude(category='tools'))

        assert responses.calls[0].request.params['exclude__category'] == 'tools'

    @responses.activate
    def test_order_by_and_slicing_become_ordering_limit_offset(self):
        responses.add(
            responses.GET, LIST_URL,
            json={'count': 2, 'results': SAMPLE_PRODUCTS[:2]}, status=200,
        )

        list(FakeProduct.objects.order_by('-price', 'name')[10:12])

        params = responses.calls[0].request.params
        assert params['ordering'] == '-price,name'
        assert params['limit'] == '2'
        assert params['offset'] == '10'

    @responses.activate
    def test_get_returns_a_single_instance(self):
        responses.add(
            responses.GET, LIST_URL,
            json={'count': 1, 'results': [SAMPLE_PRODUCTS[1]]}, status=200,
        )

        product = FakeProduct.objects.get(id=2)

        assert product.name == 'Gadget'

    @responses.activate
    def test_get_with_no_match_raises_object_does_not_exist(self):
        responses.add(
            responses.GET, LIST_URL,
            json={'count': 0, 'results': []}, status=200,
        )

        with pytest.raises(ObjectDoesNotExist):
            FakeProduct.objects.get(id=999)

    @responses.activate
    def test_count_uses_the_envelope_count_not_the_page_size(self):
        responses.add(
            responses.GET, LIST_URL,
            json={'count': 137, 'results': []}, status=200,
        )

        assert FakeProduct.objects.count() == 137


class TestWriteFlow:
    """``Model.objects`` and instance writes, all the way down to the wire."""

    @responses.activate
    def test_create_posts_and_returns_the_created_instance(self):
        created = {'id': 6, 'name': 'Sprocket',
                   'price': 3.5, 'stock': 7, 'category': 'tools'}
        responses.add(responses.POST, LIST_URL, json=created, status=201)

        product = FakeProduct.objects.create(
            name='Sprocket', price=3.5, stock=7, category='tools')

        assert product.id == 6
        assert product.name == 'Sprocket'
        assert responses.calls[0].request.method == 'POST'

    @responses.activate
    def test_saving_a_new_instance_posts_instead_of_putting(self):
        created = {'id': 7, 'name': 'NewItem',
                   'price': 5.0, 'stock': 1, 'category': 'misc'}
        responses.add(responses.POST, LIST_URL, json=created, status=201)

        product = FakeProduct(name='NewItem', price=5.0,
                              stock=1, category='misc')
        product.save()

        assert responses.calls[0].request.method == 'POST'
        assert product.id == 7

    @responses.activate
    def test_saving_an_existing_instance_patches_the_detail_url(self):
        updated = dict(SAMPLE_PRODUCTS[0], name='Renamed')
        responses.add(responses.PATCH, detail_url(1), json=updated, status=200)

        product = FakeProduct(**SAMPLE_PRODUCTS[0])
        product.name = 'Renamed'
        product.save(update_fields=['name'])

        assert responses.calls[0].request.method == 'PATCH'
        assert product.name == 'Renamed'

    @responses.activate
    def test_delete_hits_the_detail_url(self):
        responses.add(responses.DELETE, detail_url(1), status=204)

        product = FakeProduct(**SAMPLE_PRODUCTS[0])
        product.delete()

        assert responses.calls[0].request.method == 'DELETE'
        assert responses.calls[0].request.url.startswith(detail_url(1))


class TestDeadlinesFromTheOrm:
    """A budget set around ORM calls has to reach the socket.

    This is the layer a user actually touches: nothing here knows a backend
    exists.
    """

    @responses.activate
    def test_one_budget_covers_several_queries(self):
        from remote_framework.deadlines import DEADLINE_HEADER, deadline

        responses.add(responses.GET, LIST_URL,
                      json={'count': 0, 'results': []})
        responses.add(responses.GET, LIST_URL,
                      json={'count': 0, 'results': []})

        with deadline(5.0):
            list(FakeProduct.objects.all())
            list(FakeProduct.objects.filter(active=True))

        budgets = [int(call.request.headers[DEADLINE_HEADER])
                   for call in responses.calls]
        # The second query gets what the first one left, not a fresh five
        # seconds. That difference is the whole point of a deadline.
        assert budgets[1] <= budgets[0] <= 5000

    @responses.activate
    def test_a_spent_budget_stops_the_query_before_it_is_sent(self):
        from remote_framework.deadlines import (
            Deadline,
            DeadlineExceeded,
            deadline,
        )

        responses.add(responses.GET, LIST_URL,
                      json={'count': 0, 'results': []})

        with deadline(Deadline(expires_at=0.0)):
            with pytest.raises(DeadlineExceeded):
                list(FakeProduct.objects.all())

        assert len(responses.calls) == 0

    @responses.activate
    def test_without_a_deadline_nothing_changes(self):
        from remote_framework.deadlines import DEADLINE_HEADER

        responses.add(responses.GET, LIST_URL,
                      json={'count': 0, 'results': []})

        list(FakeProduct.objects.all())

        assert DEADLINE_HEADER not in responses.calls[0].request.headers


class TestObservabilityFromTheOrm:
    """A query nobody instrumented by hand still shows up in the trace."""

    @responses.activate
    def test_a_query_carries_a_traceparent(self):
        from remote_framework.observability import (
            TRACEPARENT_HEADER,
            TraceContext,
        )

        responses.add(responses.GET, LIST_URL,
                      json={'count': 0, 'results': []})

        list(FakeProduct.objects.all())

        header = responses.calls[0].request.headers[TRACEPARENT_HEADER]
        assert TraceContext.from_header(header) is not None

    @responses.activate
    def test_two_queries_under_one_trace_stay_together(self):
        from remote_framework.observability import (
            TRACEPARENT_HEADER,
            TraceContext,
            get_instrumentation,
        )

        responses.add(responses.GET, LIST_URL,
                      json={'count': 0, 'results': []})
        responses.add(responses.GET, LIST_URL,
                      json={'count': 0, 'results': []})

        with get_instrumentation().start_span('handling a request'):
            list(FakeProduct.objects.all())
            list(FakeProduct.objects.filter(active=True))

        traces = {TraceContext.from_header(
            call.request.headers[TRACEPARENT_HEADER]).trace_id
            for call in responses.calls}
        assert len(traces) == 1

    @responses.activate
    def test_a_query_is_measured(self):
        from remote_framework.observability import (
            DURATION_METRIC,
            set_instrumentation,
        )
        from tests.instrumentation import SpyInstrumentation

        responses.add(responses.GET, LIST_URL,
                      json={'count': 0, 'results': []})
        spy = SpyInstrumentation()
        previous = set_instrumentation(spy)
        try:
            list(FakeProduct.objects.all())
        finally:
            set_instrumentation(previous)

        assert len(spy.histogram_values(DURATION_METRIC)) == 1
