import pytest
from tests.models import FakeProduct

def test_manager_raw_direct_call(mock_product_model):
    """Verify that objects.raw() can make direct API calls."""
    # Since we are using mock_product_model, the backend is seeded with SAMPLE_PRODUCTS.
    # We can simulate a direct call to the products endpoint.
    results = FakeProduct.objects.raw('products/')
    
    assert isinstance(results, dict)
    assert 'results' in results
    assert len(results['results']) == 5
    assert results['results'][0]['name'] == 'Widget'

def test_queryset_raw_chainable(mock_product_model):
    """Verify that filter(...).raw() returns list of dicts instead of models."""
    # Filter for products with stock > 50 and get raw data
    results = list(FakeProduct.objects.filter(stock__gt=50).raw())
    
    assert len(results) == 2 # Widget (100) and Whatchamacallit (75)
    assert all(isinstance(r, dict) for r in results)
    names = [r['name'] for r in results]
    assert 'Widget' in names
    assert 'Whatchamacallit' in names

def test_raw_with_other_modifiers(mock_product_model):
    """Verify that raw() works with limit and offset."""
    results = list(FakeProduct.objects.all().order_by('id').raw()[0:2])
    
    assert len(results) == 2
    assert results[0]['id'] == 1
    assert results[1]['id'] == 2
    assert isinstance(results[0], dict)
