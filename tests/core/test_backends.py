"""Tests for MockBackend and backend utilities."""
import pytest

from remote_framework.backends.base import BaseBackend
from remote_framework.testing import MockBackend


class TestMockBackend:
    """Tests for the MockBackend in-memory store."""

    def setup_method(self):
        from tests.conftest import SAMPLE_PRODUCTS, FakeProduct
        self.backend = MockBackend()
        self.backend.seed('FakeProduct', SAMPLE_PRODUCTS)
        self.model = FakeProduct

    def test_list_all(self):
        result = self.backend.list(self.model)
        assert result['count'] == 5
        assert len(result['results']) == 5

    def test_list_with_filter(self):
        result = self.backend.list(self.model, filters={'category': 'tools'})
        assert result['count'] == 2

    def test_list_with_limit(self):
        result = self.backend.list(self.model, limit=2)
        assert len(result['results']) == 2
        assert result['count'] == 5  # total count unaffected

    def test_list_with_offset(self):
        result = self.backend.list(self.model, offset=3)
        assert len(result['results']) == 2

    def test_list_with_ordering(self):
        result = self.backend.list(self.model, ordering=['-price'])
        prices = [item['price'] for item in result['results']]
        assert prices == sorted(prices, reverse=True)

    def test_get_existing(self):
        product = self.backend.get(self.model, 1)
        assert product.name == 'Widget'

    def test_get_not_found(self):
        from remote_framework.exceptions import RemoteAPIError
        with pytest.raises(RemoteAPIError):
            self.backend.get(self.model, 999)

    def test_create(self):
        product = self.backend.create(
            self.model, {'name': 'NewItem', 'price': 1.00, 'stock': 5}
        )
        assert product.name == 'NewItem'
        result = self.backend.list(self.model)
        assert result['count'] == 6

    def test_create_auto_id(self):
        product = self.backend.create(
            self.model, {'name': 'AutoID', 'price': 1.00}
        )
        assert product.id == 6  # next after max(5)

    def test_update(self):
        product = self.backend.update(
            self.model, 1, {'name': 'UpdatedWidget'}
        )
        assert product.name == 'UpdatedWidget'

    def test_update_not_found(self):
        from remote_framework.exceptions import RemoteAPIError
        with pytest.raises(RemoteAPIError):
            self.backend.update(self.model, 999, {'name': 'Ghost'})

    def test_patch(self):
        product = self.backend.patch(
            self.model, 2, {'price': 29.99}
        )
        assert float(product.price) == 29.99

    def test_delete(self):
        result = self.backend.delete(self.model, 1)
        assert result is True
        listing = self.backend.list(self.model)
        assert listing['count'] == 4

    def test_delete_not_found(self):
        from remote_framework.exceptions import RemoteAPIError
        with pytest.raises(RemoteAPIError):
            self.backend.delete(self.model, 999)

    def test_delete_get_instance(self):
        product = self.backend.delete(self.model, 1, get_instance=True)
        assert product.name == 'Widget'

    def test_call_log(self):
        self.backend.list(self.model)
        self.backend.get(self.model, 1)
        log = self.backend.get_call_log()
        assert len(log) == 2
        assert log[0]['operation'] == 'list'
        assert log[1]['operation'] == 'get'

    def test_reset(self):
        self.backend.reset()
        result = self.backend.list(self.model)
        assert result['count'] == 0

    def test_exclude_filter(self):
        result = self.backend.list(
            self.model,
            filters={'exclude__category': 'tools'}
        )
        assert result['count'] == 3
        for item in result['results']:
            assert item['category'] != 'tools'


class TestMockBackendFilters:
    """Tests for filter lookups in MockBackend."""

    def setup_method(self):
        from tests.conftest import SAMPLE_PRODUCTS, FakeProduct
        self.backend = MockBackend()
        self.backend.seed('FakeProduct', SAMPLE_PRODUCTS)
        self.model = FakeProduct

    def test_gt_filter(self):
        result = self.backend.list(self.model, filters={'price__gt': 20})
        assert all(item['price'] > 20 for item in result['results'])

    def test_gte_filter(self):
        result = self.backend.list(self.model, filters={'price__gte': 24.99})
        assert all(item['price'] >= 24.99 for item in result['results'])

    def test_lt_filter(self):
        result = self.backend.list(self.model, filters={'price__lt': 10})
        assert all(item['price'] < 10 for item in result['results'])

    def test_lte_filter(self):
        result = self.backend.list(self.model, filters={'stock__lte': 10})
        assert all(item['stock'] <= 10 for item in result['results'])

    def test_in_filter(self):
        result = self.backend.list(
            self.model, filters={'category__in': ['tools', 'misc']}
        )
        assert result['count'] == 3

    def test_isnull_filter(self):
        result = self.backend.list(
            self.model, filters={'name__isnull': False}
        )
        assert result['count'] == 5

    def test_contains_filter(self):
        result = self.backend.list(
            self.model, filters={'name__contains': 'get'}
        )
        assert result['count'] == 2  # Widget + Gadget

    def test_startswith_filter(self):
        result = self.backend.list(
            self.model, filters={'name__startswith': 'W'}
        )
        assert result['count'] == 2  # Widget, Whatchamacallit


class Listing(BaseBackend):
    """The smallest backend: list() answers what it is given, the rest is unused."""

    def __init__(self, answer):
        super().__init__(config=None, timeout=1, max_retries=0)
        self.answer = answer
        self.asked = []

    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        self.asked.append(filters)
        return self.answer

    def get(self, model, remote_id):
        raise NotImplementedError

    def create(self, model, data):
        raise NotImplementedError

    def update(self, model, remote_id, data):
        raise NotImplementedError

    def delete(self, model, remote_id, get_instance=False):
        raise NotImplementedError


class TestBaseBackendCount:
    """BaseBackend.count(), the default every backend without its own inherits."""

    def test_it_is_the_services_total_not_the_number_of_keys(self):
        # len() of {'results', 'count'} is 2, whatever the service holds (ADR-034).
        backend = Listing({'results': [{'id': 1}], 'count': 7})
        assert backend.count(object, filters={'activo': True}) == 7
        assert backend.asked == [{'activo': True}]

    @pytest.mark.parametrize('rows', [0, 1, 2, 5])
    def test_without_a_total_the_rows_are_counted(self, rows):
        answer = {'results': [{'id': n} for n in range(rows)], 'count': None}
        assert Listing(answer).count(object) == rows

    def test_a_list_of_rows_is_counted(self):
        assert Listing([{'id': 1}, {'id': 2}, {'id': 3}]).count(object) == 3
