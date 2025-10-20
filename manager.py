from .query import RemoteQuerySet
from .exceptions import RemoteModelException


class RemoteManager:
    def __init__(self, model=None):
        self.model = model
        self._queryset = RemoteQuerySet(model)

    def __getattr__(self, name):
        # Delega al queryset
        return getattr(self._queryset, name)

    def all(self):
        return self._queryset.all()

    def filter(self, **kwargs):
        return self._queryset.filter(**kwargs)

    def get(self, **kwargs):
        return self._queryset.get(**kwargs)

    def create(self, **kwargs):
        return self._queryset.create(**kwargs)

    def update(self, **kwargs):
        return self._queryset.update(**kwargs)

    def delete(self):
        return self._queryset.delete()
