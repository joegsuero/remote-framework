import pytest

from remote_framework.exceptions import InvalidFilter


class TestQuerySetFilter:
    """Tests for filter() and chaining."""

    def test_filter_returns_clone(self, queryset):
        filtered = queryset.filter(category='tools')
        assert filtered is not queryset

    def test_filter_by_exact(self, queryset):
        results = list(queryset.filter(category='tools'))
        assert len(results) == 2
        for r in results:
            assert r.category == 'tools'

    def test_filter_by_gt(self, queryset):
        results = list(queryset.filter(price__gt=20))
        assert len(results) == 2
        for r in results:
            assert float(r.price) > 20

    def test_filter_by_lt(self, queryset):
        results = list(queryset.filter(price__lt=10))
        assert len(results) == 2

    def test_filter_by_contains(self, queryset):
        results = list(queryset.filter(name__contains='get'))
        assert len(results) == 2  # Widget + Gadget
        names = [r.name for r in results]
        assert 'Widget' in names
        assert 'Gadget' in names

    def test_filter_by_icontains(self, queryset):
        results = list(queryset.filter(name__icontains='WIDGET'))
        assert len(results) == 1
        assert results[0].name == 'Widget'

    def test_filter_chaining(self, queryset):
        results = list(queryset.filter(category='tools').filter(stock__gt=0))
        assert len(results) == 1
        assert results[0].name == 'Widget'


class TestQuerySetExclude:
    """Tests for exclude()."""

    def test_exclude_returns_clone(self, queryset):
        excluded = queryset.exclude(category='tools')
        assert excluded is not queryset

    def test_exclude_by_exact(self, queryset):
        results = list(queryset.exclude(category='tools'))
        assert len(results) == 3
        for r in results:
            assert r.category != 'tools'

    def test_filter_and_exclude_combined(self, queryset):
        results = list(
            queryset.filter(category='electronics').exclude(price__gt=50)
        )
        assert len(results) == 1
        assert results[0].name == 'Gadget'


class TestConditionsAreNeverLost:
    """What the wire cannot carry is refused, not quietly dropped."""

    def test_a_second_value_for_the_same_filter_is_refused(self, queryset):
        # The ORM applies both; the second used to replace the first, and
        # the answer ignored a condition that had been asked for.
        with pytest.raises(InvalidFilter, match='silently replace the first'):
            queryset.filter(price__gt=5).filter(price__gt=20)

    def test_the_same_value_twice_is_the_same_condition(self, queryset):
        once = list(queryset.filter(category='tools'))

        assert list(queryset.filter(category='tools').filter(
            category='tools')) == once

    def test_chained_excludes_each_leave_out_their_own(self, queryset):
        results = list(queryset.exclude(category='tools').exclude(stock=0))

        assert [r.category for r in results] and all(
            r.category != 'tools' and r.stock != 0 for r in results)

    def test_one_exclude_with_several_conditions_is_refused(self, queryset):
        # In the ORM it leaves out records matching all of them at once;
        # the wire can only exclude each condition on its own.
        with pytest.raises(InvalidFilter, match='chain'):
            queryset.exclude(category='tools', stock=0)

    def test_a_second_value_for_the_same_exclusion_is_refused(self, queryset):
        with pytest.raises(InvalidFilter):
            queryset.exclude(category='tools').exclude(category='misc')


class TestQuerySetRetrieval:
    """Tests for get(), first(), last(), count(), exists()."""

    def test_all(self, queryset):
        results = list(queryset.all())
        assert len(results) == 5

    def test_get_single(self, queryset):
        result = queryset.get(id=1)
        assert result.name == 'Widget'

    def test_get_not_found(self, queryset):
        from remote_framework.exceptions import ObjectDoesNotExist
        with pytest.raises(ObjectDoesNotExist):
            queryset.get(id=999)

    def test_first(self, queryset):
        result = queryset.first()
        assert result is not None
        assert result.name == 'Widget'

    def test_first_empty(self, queryset):
        result = queryset.filter(id=999).first()
        assert result is None

    def test_last(self, queryset):
        result = queryset.last()
        assert result is not None
        assert result.name == 'Whatchamacallit'

    def test_count(self, queryset):
        assert queryset.count() == 5

    def test_count_with_filter(self, queryset):
        assert queryset.filter(category='tools').count() == 2

    def test_exists_true(self, queryset):
        assert queryset.exists() is True

    def test_exists_false(self, queryset):
        assert queryset.filter(id=999).exists() is False


class TestQuerySetOrdering:
    """Tests for order_by()."""

    def test_order_by_ascending(self, queryset):
        results = list(queryset.order_by('price'))
        prices = [float(r.price) for r in results]
        assert prices == sorted(prices)

    def test_order_by_descending(self, queryset):
        results = list(queryset.order_by('-price'))
        prices = [float(r.price) for r in results]
        assert prices == sorted(prices, reverse=True)


class TestQuerySetSlicing:
    """Tests for slicing and indexing."""

    def test_slice(self, queryset):
        results = list(queryset[0:2])
        assert len(results) == 2

    def test_single_index(self, queryset):
        result = queryset[0]
        assert result.name == 'Widget'

    def test_index_out_of_range(self, queryset):
        with pytest.raises(IndexError):
            queryset[100]


class TestQuerySetValues:
    """Tests for values() and values_list()."""

    def test_values_all_fields(self, queryset):
        results = list(queryset.values())
        assert len(results) == 5
        # With no args, values() returns all raw data as dicts
        assert isinstance(results[0], dict)

    def test_values_specific_fields(self, queryset):
        results = list(queryset.values('name', 'price'))
        assert all(set(r.keys()) == {'name', 'price'} for r in results)

    def test_values_list(self, queryset):
        results = list(queryset.values_list('name', 'price'))
        assert all(isinstance(r, tuple) for r in results)
        assert results[0] == ('Widget', 9.99)

    def test_values_list_flat(self, queryset):
        results = list(queryset.values_list('name', flat=True))
        assert results == ['Widget', 'Gadget', 'Doohickey', 'Thingamajig', 'Whatchamacallit']

    def test_values_list_flat_multiple_fields_raises(self, queryset):
        with pytest.raises(TypeError):
            queryset.values_list('name', 'price', flat=True)


class TestQuerySetWrite:
    """Tests for create(), update(), delete()."""

    def test_create(self, queryset):
        result = queryset.create(name='NewProduct', price=5.00, stock=10, category='new')
        assert result.name == 'NewProduct'
        assert queryset.count() == 6

    def test_delete_queryset(self, queryset):
        count = queryset.filter(category='tools').delete()
        assert count == 2
        assert queryset.count() == 3
