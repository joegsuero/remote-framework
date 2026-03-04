"""
Testing utilities for the remote_framework.

Provides MockBackend and mock_remote_model context manager for writing
unit tests without making actual network requests.
"""

from contextlib import contextmanager
from copy import deepcopy

from .backends.base import BaseBackend
from .exceptions import RemoteAPIError, ObjectDoesNotExist


class MockResponse:
    """Simulates an HTTP response for unit testing."""

    def __init__(self, json_data=None, status_code=200, text=''):
        self._json_data = json_data or {}
        self.status_code = status_code
        self.text = text or str(json_data)

    def json(self):
        return self._json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")


class MockBackend(BaseBackend):
    """
    In-memory backend for unit testing.

    Stores data in a dict keyed by model name. Supports all CRUD operations
    without any network calls.

    Usage:
        backend = MockBackend()
        backend.seed('Product', [
            {'id': 1, 'name': 'Widget', 'price': 9.99},
            {'id': 2, 'name': 'Gadget', 'price': 19.99},
        ])

        # Now queries against Product model will use seeded data
    """

    def __init__(self, **kwargs):
        # Don't call super().__init__() to avoid config/Django dependencies
        self.timeout = kwargs.get('timeout', 30)
        self.max_retries = kwargs.get('max_retries', 0)
        self._store = {}  # {model_name: [dict, ...]}
        self._next_id = {}  # {model_name: int}
        self._call_log = []  # Track all calls for assertions

    def seed(self, model_name, data):
        """Pre-populate the store with test data."""
        self._store[model_name] = deepcopy(data)
        # Set next_id based on max existing id
        max_id = max((item.get('id', 0) for item in data), default=0)
        self._next_id[model_name] = max_id + 1

    def get_call_log(self):
        """Return the list of all operations performed."""
        return self._call_log

    def reset(self):
        """Clear all stored data and call logs."""
        self._store.clear()
        self._next_id.clear()
        self._call_log.clear()

    def _get_model_name(self, model):
        """Extract model name safely."""
        if hasattr(model, '__name__'):
            return model.__name__
        return str(model)

    def _get_store(self, model):
        """Get or create store for a model."""
        name = self._get_model_name(model)
        if name not in self._store:
            self._store[name] = []
            self._next_id[name] = 1
        return self._store[name]

    # --- CRUD Operations ---

    def list(self, model, filters=None, limit=None, offset=None, ordering=None):
        """List resources with filtering, pagination, and ordering."""
        self._call_log.append({
            'operation': 'list',
            'model': self._get_model_name(model),
            'filters': filters,
            'limit': limit,
            'offset': offset,
            'ordering': ordering,
        })

        items = deepcopy(self._get_store(model))

        # Apply filters
        if filters:
            items = self._apply_filters(items, filters)

        # Apply ordering
        if ordering:
            items = self._apply_ordering(items, ordering)

        total_count = len(items)

        # Apply pagination
        if offset:
            items = items[offset:]
        if limit is not None and limit > 0:
            items = items[:limit]

        return {'results': items, 'count': total_count}

    def request(self, method, url, **kwargs):
        """Simulates a raw request to a specific URL."""
        self._call_log.append({
            'operation': 'raw_request',
            'method': method,
            'url': url,
            'kwargs': kwargs
        })

        # Simple endpoint matching to return seeded data
        url_clean = url.lower().strip('/')
        for model_name, data in self._store.items():
            m_name = model_name.lower()
            # Match if model name is in URL or vice versa
            if m_name in url_clean or url_clean in m_name or "product" in url_clean and "product" in m_name:
                return {'results': deepcopy(data), 'count': len(data)}
        
        return {'results': [], 'count': 0}

    def get(self, model, remote_id):
        """Retrieve a single resource by ID."""
        self._call_log.append({
            'operation': 'get',
            'model': self._get_model_name(model),
            'remote_id': remote_id,
        })

        store = self._get_store(model)
        for item in store:
            pk_field = getattr(model, 'pk_field', 'id')
            if str(item.get(pk_field)) == str(remote_id) or str(item.get('id')) == str(remote_id):
                return model(**deepcopy(item))

        raise RemoteAPIError(
            message=f"{self._get_model_name(model)} with id {remote_id} not found",
            status_code=404
        )

    def create(self, model, data):
        """Create a new resource."""
        self._call_log.append({
            'operation': 'create',
            'model': self._get_model_name(model),
            'data': data,
        })

        store = self._get_store(model)
        name = self._get_model_name(model)

        new_item = deepcopy(data)
        if 'id' not in new_item:
            new_item['id'] = self._next_id[name]
            self._next_id[name] += 1

        store.append(new_item)
        return model(**new_item)

    def update(self, model, remote_id, data):
        """Full update (PUT)."""
        self._call_log.append({
            'operation': 'update',
            'model': self._get_model_name(model),
            'remote_id': remote_id,
            'data': data,
        })

        store = self._get_store(model)
        for i, item in enumerate(store):
            pk_field = getattr(model, 'pk_field', 'id')
            if str(item.get(pk_field)) == str(remote_id) or str(item.get('id')) == str(remote_id):
                store[i].update(data)
                return model(**deepcopy(store[i]))

        raise RemoteAPIError(
            message=f"{self._get_model_name(model)} with id {remote_id} not found",
            status_code=404
        )

    def patch(self, model, remote_id, data):
        """Partial update (PATCH)."""
        self._call_log.append({
            'operation': 'patch',
            'model': self._get_model_name(model),
            'remote_id': remote_id,
            'data': data,
        })
        # patch behavior is same as update for the mock
        return self.update(model, remote_id, data)

    def delete(self, model, remote_id, get_instance=False):
        """Delete a resource."""
        self._call_log.append({
            'operation': 'delete',
            'model': self._get_model_name(model),
            'remote_id': remote_id,
        })

        store = self._get_store(model)
        for i, item in enumerate(store):
            pk_field = getattr(model, 'pk_field', 'id')
            if str(item.get(pk_field)) == str(remote_id) or str(item.get('id')) == str(remote_id):
                deleted = store.pop(i)
                if get_instance:
                    return model(**deleted)
                return True

        raise RemoteAPIError(
            message=f"{self._get_model_name(model)} with id {remote_id} not found",
            status_code=404
        )

    # --- Internal helpers ---

    def _apply_filters(self, items, filters):
        """Apply Django-style filters to a list of dicts."""
        result = items
        for key, value in filters.items():
            # Handle exclude__ prefix
            if key.startswith('exclude__'):
                actual_key = key[len('exclude__'):]
                result = [
                    item for item in result
                    if self._match_filter(item, actual_key, value) is False
                ]
            else:
                result = [
                    item for item in result
                    if self._match_filter(item, key, value)
                ]
        return result

    def _match_filter(self, item, key, value):
        """Check if an item matches a single filter."""
        # Handle lookups like field__gt, field__contains, etc.
        parts = key.split('__')
        field_name = parts[0]
        lookup = parts[1] if len(parts) > 1 else 'exact'

        item_value = item.get(field_name)

        if lookup == 'exact':
            return item_value == value
        elif lookup == 'gt':
            return item_value is not None and item_value > value
        elif lookup == 'gte':
            return item_value is not None and item_value >= value
        elif lookup == 'lt':
            return item_value is not None and item_value < value
        elif lookup == 'lte':
            return item_value is not None and item_value <= value
        elif lookup == 'contains':
            return value in str(item_value) if item_value else False
        elif lookup == 'icontains':
            return value.lower() in str(item_value).lower() if item_value else False
        elif lookup == 'in':
            return item_value in value
        elif lookup == 'isnull':
            return (item_value is None) == value
        elif lookup == 'startswith':
            return str(item_value).startswith(value) if item_value else False
        elif lookup == 'endswith':
            return str(item_value).endswith(value) if item_value else False

        # Unknown lookup: default to exact match
        return item_value == value

    def _apply_ordering(self, items, ordering):
        """Apply ordering to a list of dicts."""
        for field in reversed(ordering):
            reverse = False
            if field.startswith('-'):
                reverse = True
                field = field[1:]
            items.sort(
                key=lambda x: (x.get(field) is None, x.get(field)),
                reverse=reverse
            )
        return items


@contextmanager
def mock_remote_model(model_class, seed_data=None):
    """
    Context manager to temporarily swap a model's backend to MockBackend.

    Usage:
        with mock_remote_model(ProductoRemoto, seed_data=[...]) as backend:
            products = ProductoRemoto.objects.all()
            assert len(products) == len(seed_data)
    """
    backend = MockBackend()
    if seed_data:
        backend.seed(model_class.__name__, seed_data)

    # Save original backend
    original_backend = None
    if hasattr(model_class.objects, '_cached_backend'):
        original_backend = model_class.objects._cached_backend

    # Inject mock backend
    model_class.objects._cached_backend = backend

    try:
        yield backend
    finally:
        # Restore original
        if original_backend is not None:
            model_class.objects._cached_backend = original_backend
        elif hasattr(model_class.objects, '_cached_backend'):
            del model_class.objects._cached_backend
