from django.utils.functional import cached_property
from remote_framework.backends import get_backend
from remote_framework.exceptions import MultipleObjectsReturned, RemoteModelException, ObjectDoesNotExist


class RemoteQuerySet:
    def __init__(self, model, backend=None):
        self.model = model

        self._cached_result = None
        self._cached_count = None

        if backend:
            self._backend = backend
        else:
            BackendClass = get_backend('http')

            auth_method = getattr(self.model, 'remote_auth_method', None)
            auth_config = getattr(self.model, 'remote_auth_config', {})
            timeout = getattr(self.model, 'remote_timeout', None)
            max_retries = getattr(self.model, 'remote_max_retries', None)

            self._backend = BackendClass(
                auth_method=auth_method,
                auth_config=auth_config,
                timeout=timeout,
                max_retries=max_retries
            )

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
        # Esto estaba bien, 'kwargs' se pasa como 'data' al backend
        return self._backend.create(self.model, data=kwargs)

    def update(self, **kwargs):
        """
        [CORREGIDO] Realiza un UPDATE en todos los objetos del queryset.

        ADVERTENCIA DEL MUNDO REAL:
        Esto es inherentemente lento, ya que la mayoría de las APIs REST
        no soportan updates masivos por filtro. Esto ejecutará
        1 petición GET (para listar) + N peticiones PATCH/PUT.
        ¡Usar con extrema precaución en querysets grandes!
        """
        rows_updated = 0
        # self es iterable (usa __iter__), lo que ejecutará _execute()
        # y obtendrá la lista de objetos que coinciden con los filtros.
        for obj in self:
            # Asumimos que el backend tiene un método 'patch' o 'update'
            # que toma (model, remote_id, data)
            # Usamos 'patch' si existe, sino 'update'

            # Necesitamos el ID del objeto
            pk_name = self.model._meta.pk.name
            remote_id = getattr(obj, pk_name)

            # Usamos 'patch' si está disponible en el backend, sino 'update'
            if hasattr(self._backend, 'patch'):
                self._backend.patch(self.model, remote_id, data=kwargs)
            else:
                self._backend.update(self.model, remote_id, data=kwargs)

            rows_updated += 1

        return rows_updated

    def delete(self):
        """
        [CORREGIDO] Realiza un DELETE en todos los objetos del queryset.

        ADVERTENCIA DEL MUNDO REAL:
        Igual que update(), esto es LENTO. Ejecutará
        1 petición GET (para listar) + N peticiones DELETE.
        """
        rows_deleted = 0

        # Obtenemos los objetos a borrar.
        # Usamos list() para forzar la evaluación completa ANTES
        # de empezar a borrar.
        objects_to_delete = list(self)
        pk_name = self.model._meta.pk.name

        for obj in objects_to_delete:
            remote_id = getattr(obj, pk_name)
            self._backend.delete(self.model, remote_id)
            rows_deleted += 1

        return rows_deleted

    def _execute(self):
        """ Ejecuta la consulta y cachea los resultados. """
        if self._cached_result is not None:
            return self._cached_result

        print(f"Exec: {self.model} con filtros {self._filters}")

        data = self._backend.list(
            self.model,
            filters=self._filters,
            limit=self._limit,
            offset=self._offset,
            ordering=self._ordering
        )

        self._cached_count = data['count']
        self._cached_result = data['results']

        return self._cached_result

    def count(self):
        """ Devuelve el count total, eficientemente. """
        if self._cached_count is not None:
            return self._cached_count

        if self._cached_result is None:
            self._execute()

        return self._cached_count

    def __iter__(self):
        """ Itera sobre los resultados (ejecutando la consulta). """
        return iter(self._execute())

    def __getitem__(self, k):
        """ Soporta slicing y acceso por índice. """
        if isinstance(k, slice):
            clone = self._clone()
            if k.start is not None:
                clone._offset = k.start
            if k.stop is not None:
                # El slicing debe devolver la *lista* de resultados
                clone._limit = k.stop - (k.start or 0)

            # El slicing ejecuta la consulta y devuelve la lista
            return clone._execute()
        else:
            # El acceso por índice
            results = list(self[k:k+1])  # Reutiliza el slicing
            if not results:
                raise IndexError("Index out of range")
            return results[0]
