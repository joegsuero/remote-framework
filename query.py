from django.utils.functional import cached_property
from remote_framework.backends import get_backend
from remote_framework.exceptions import MultipleObjectsReturned, RemoteModelException, ObjectDoesNotExist

class RemoteQuerySet:
    def __init__(self, model, backend=None):
        self.model = model
        self._backend = backend or get_backend('http')
        self._filters = {}
        self._limit = None
        self._offset = None
        self._ordering = []
    
    def _clone(self):
        clone = self.__class__(self.model, self._backend)
        clone._filters = self._filters.copy()
        clone._limit = self._limit
        clone._offset = self._offset
        clone._ordering = self._ordering.copy()
        return clone
    
    def all(self):
        return self._clone()
    
    def filter(self, **kwargs):
        clone = self._clone()
        clone._filters.update(kwargs)
        return clone
    
    def exclude(self, **kwargs):
        clone = self._clone()
        # Implementar lógica de exclusión
        return clone
    
    def order_by(self, *fields):
        clone = self._clone()
        clone._ordering = list(fields)
        return clone
    
    def limit(self, count):
        clone = self._clone()
        clone._limit = count
        return clone
    
    def offset(self, count):
        clone = self._clone()
        clone._offset = count
        return clone
    
    def get(self, **kwargs):
        clone = self.filter(**kwargs)
        results = list(clone[:2])
        
        if not results:
            raise ObjectDoesNotExist(
                f"{self.model._meta.object_name} matching query does not exist."
            )
        if len(results) > 1:
            raise MultipleObjectsReturned(
                f"get() returned more than one {self.model._meta.object_name} "
                f"-- it returned {len(results)}!"
            )
        return results[0]
    
    def first(self):
        results = list(self[:1])
        return results[0] if results else None
    
    def last(self):
        # Implementar lógica para último elemento
        pass
    
    def count(self):
        # Podría necesitar un endpoint especial para count
        return len(self._execute())
    
    def exists(self):
        return self.count() > 0
    
    def create(self, **kwargs):
        return self._backend.create(self.model, **kwargs)
    
    def update(self, **kwargs):
        return self._backend.update(self.model, self._filters, **kwargs)
    
    def delete(self):
        return self._backend.delete(self.model, self._filters)
    
    def _execute(self):
        return self._backend.list(
            self.model, 
            filters=self._filters,
            limit=self._limit,
            offset=self._offset,
            ordering=self._ordering
        )
    
    def __iter__(self):
        return iter(self._execute())
    
    def __getitem__(self, k):
        if isinstance(k, slice):
            clone = self._clone()
            if k.start is not None:
                clone._offset = k.start
            if k.stop is not None:
                clone._limit = k.stop - (k.start or 0)
            return clone._execute()
        else:
            results = list(self[k:k+1])
            if not results:
                raise IndexError("Index out of range")
            return results[0]