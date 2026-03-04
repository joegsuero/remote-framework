"""Tests for RemoteModel."""
import pytest


class TestRemoteModelInit:
    """Tests for RemoteModel initialization."""

    def test_init_with_kwargs(self):
        from tests.models import FakeProduct
        product = FakeProduct(id=1, name='Widget', price=9.99, stock=10, category='tools')
        assert product.name == 'Widget'
        assert product.remote_id == 1

    def test_init_sets_remote_id_from_pk_field(self):
        from tests.models import FakeProduct
        product = FakeProduct(id=42, name='Test')
        assert product.remote_id == 42

    def test_json_returns_raw_data(self):
        from tests.models import FakeProduct
        data = {'id': 1, 'name': 'Widget', 'price': 9.99, 'stock': 5, 'category': 'misc'}
        product = FakeProduct(**data)
        raw = product.json()
        assert raw['name'] == 'Widget'
        assert raw['price'] == 9.99


class TestRemoteModelSave:
    """Tests for save() (create and update paths)."""

    def test_save_new_instance(self, mock_product_model):
        from tests.models import FakeProduct
        product = FakeProduct(name='NewItem', price=5.00, stock=1, category='test')
        product.save()
        # After save, the product should have a remote_id
        assert product.remote_id is not None

    def test_save_existing_instance_updates(self, mock_product_model):
        from tests.models import FakeProduct
        product = FakeProduct.objects.get(id=1)
        product.name = 'UpdatedWidget'
        product.save()

        updated = FakeProduct.objects.get(id=1)
        assert updated.name == 'UpdatedWidget'

    def test_save_force_insert_and_update_raises(self, mock_product_model):
        from tests.models import FakeProduct
        product = FakeProduct(id=1, name='Test')
        with pytest.raises(ValueError):
            product.save(force_insert=True, force_update=True)


class TestRemoteModelDelete:
    """Tests for delete()."""

    def test_delete_instance(self, mock_product_model):
        from tests.models import FakeProduct
        product = FakeProduct.objects.get(id=1)
        product.delete()
        assert product.remote_id is None

    def test_delete_without_pk_raises(self, mock_product_model):
        from tests.models import FakeProduct
        product = FakeProduct(name='NoPK')
        product.remote_id = None
        with pytest.raises(ValueError):
            product.delete()


class TestRemoteModelSerializable:
    """Tests for _get_serializable_data()."""

    def test_returns_all_non_pk_fields(self):
        from tests.models import FakeProduct
        product = FakeProduct(id=1, name='Widget', price=9.99, stock=5, category='tools')
        data = product._get_serializable_data()
        assert 'name' in data
        assert 'price' in data
        # remote_id (pk) should not be in serializable data
        assert 'remote_id' not in data

    def test_returns_specific_update_fields(self):
        from tests.models import FakeProduct
        product = FakeProduct(id=1, name='Widget', price=9.99, stock=5, category='tools')
        data = product._get_serializable_data(update_fields=['name', 'price'])
        assert 'name' in data
        assert 'price' in data
        assert 'stock' not in data
