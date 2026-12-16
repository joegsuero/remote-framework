"""Server-side support: expose a Django model as an endpoint this library can consume.

Field exposure is an explicit whitelist. Auto-discovering every model field --
what this mixin used to do -- turns each field into both a data leak (filtering
on a value lets you infer it, one lookup at a time) and a denial-of-service
vector (ordering by an unindexed column). ``User.password`` was exposed as a
filterable, orderable field.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

try:
    from django.core.exceptions import ImproperlyConfigured
    from django.utils.functional import cached_property
    from rest_framework import filters
    from rest_framework.pagination import LimitOffsetPagination
except ImportError as error:  # pragma: no cover - depends on the extras
    raise ImportError(
        "remote_framework.mixins exposes a model with Django REST framework, "
        "which needs Django and DRF. Install the server extra: "
        "pip install 'remote-framework[server]'") from error

from .querystring import SEQUENCE_LOOKUPS, SEQUENCE_SEPARATOR

try:
    from url_filter.integrations.drf import DjangoFilterBackend
except ImportError:  # pragma: no cover - depends on optional extras
    # dj-url-filter is what gives the client its `field__lookup` syntax, but a
    # missing (or broken) install must not make this module unimportable.
    DjangoFilterBackend = None

#: Field-name fragments never exposed automatically, even with
#: ``remote_expose_all_fields``. Defence in depth, not a substitute for a
#: whitelist.
SENSITIVE_FIELD_FRAGMENTS = (
    'password', 'passwd', 'secret', 'token', 'api_key', 'apikey',
    'private_key', 'salt', 'hash', 'signature', 'credential', 'otp',
)

#: Never exposed: identity plumbing the client addresses by URL, not by filter.
ALWAYS_EXCLUDED_FIELDS = ('id', 'pk')

if TYPE_CHECKING:
    # The DRF viewset this is mixed into, which has no types of its own.
    _ViewSet = Any
else:
    _ViewSet = object


class RemoteLimitOffsetPagination(LimitOffsetPagination):
    """``LimitOffsetPagination`` in which ``limit=0`` asks for the count alone.

    ``RemoteQuerySet.count()`` sends ``limit=0``. DRF reads a limit that is not
    positive as no limit at all and answers every row, unpaginated, so counting
    a table meant downloading it. The count came out right, which is why
    nobody noticed.

    Without a ``limit`` the answer is still every row, unpaginated: the
    client follows ``next`` now (ADR-012), but paging by default would change
    what an existing mixin server answers. The generated server pages always.
    """

    def get_limit(self, request: Any) -> int | None:
        if self._asks_for_the_count(request):
            return 0
        return super().get_limit(request)

    def get_next_link(self) -> str | None:
        # An empty page has nothing after it. The parent's link would point
        # back at this very request, and a client following it would loop.
        if self.limit == 0:
            return None
        return super().get_next_link()

    def get_previous_link(self) -> str | None:
        if self.limit == 0:
            return None
        return super().get_previous_link()

    def _asks_for_the_count(self, request: Any) -> bool:
        value = request.query_params.get(self.limit_query_param)
        try:
            return value is not None and int(value) == 0
        except ValueError:
            return False


def _is_sensitive(field_name: str) -> bool:
    lowered = field_name.lower()
    return any(fragment in lowered for fragment in SENSITIVE_FIELD_FRAGMENTS)


class RemoteFrameworkMixin(_ViewSet):
    """Mixin for ViewSets consumed by ``remote_framework`` clients.

    Declare what the endpoint exposes::

        class ProductViewSet(RemoteFrameworkMixin, ModelViewSet):
            queryset = Product.objects.all()
            serializer_class = ProductSerializer
            remote_fields = ['name', 'price', 'stock', 'category']

    Narrow a single capability when the shared list is too broad::

            remote_ordering_fields = ['price']   # sort only by an indexed column

    Features:
    - Explicit whitelist for filtering, searching and ordering.
    - Exclusion filters via the ``exclude__`` prefix in query parameters.
    - LimitOffset pagination, where ``limit=0`` answers the count alone.
    """

    pagination_class = RemoteLimitOffsetPagination

    #: The whitelist. Every capability below falls back to it.
    remote_fields: Sequence[str] | None = None
    #: Per-capability overrides; each defaults to ``remote_fields``.
    remote_filter_fields: Sequence[str] | None = None
    remote_search_fields: Sequence[str] | None = None
    remote_ordering_fields: Sequence[str] | None = None
    #: Opt in to the old auto-discovery. Sensitive names stay excluded.
    remote_expose_all_fields: bool = False

    @property
    def filter_backends(self) -> list[Any]:
        backends = [filters.SearchFilter, filters.OrderingFilter]
        if DjangoFilterBackend is not None:
            backends.insert(0, DjangoFilterBackend)
        return backends

    # --- FIELD RESOLUTION ---

    def _declared_on_subclass(self, name: str) -> Any:
        """Return ``name`` as declared by a subclass, or ``None``.

        Resolved against the class hierarchy rather than ``self`` on purpose:
        the properties below are *named* ``ordering_fields`` and
        ``search_fields``, so ``getattr(self, 'ordering_fields')`` inside one
        of them calls the property again. That was an unconditional
        ``RecursionError`` for anything that did not override the attribute --
        that is, for every class the property existed to serve.
        """
        for klass in type(self).__mro__:
            if klass is RemoteFrameworkMixin:
                continue
            if name in klass.__dict__:
                return klass.__dict__[name]
        return None

    @cached_property
    def _model_field_names(self) -> list[str]:
        """Concrete field names on the viewset's model."""
        if not hasattr(self, 'get_queryset'):
            return []
        model = self.get_queryset().model
        return [
            f.name for f in model._meta.get_fields()
            if hasattr(f, 'name') and f.name not in ALWAYS_EXCLUDED_FIELDS
        ]

    @cached_property
    def _auto_discovered_fields(self) -> list[str]:
        """Every model field minus the obviously sensitive ones.

        Only reachable with ``remote_expose_all_fields = True``.
        """
        return [name for name in self._model_field_names if not _is_sensitive(name)]

    def _resolve_exposed_fields(self, capability: str) -> list[str]:
        """Resolve the whitelist for ``'filter'``, ``'search'`` or ``'ordering'``."""
        specific = getattr(self, f'remote_{capability}_fields', None)
        if specific is not None:
            return list(specific)

        if self.remote_fields is not None:
            return list(self.remote_fields)

        if self.remote_expose_all_fields:
            return self._auto_discovered_fields

        raise ImproperlyConfigured(
            f"{type(self).__name__} uses RemoteFrameworkMixin but declares no "
            f"exposed fields. Set `remote_fields` to the list of fields clients "
            f"may filter, search and order by (or `remote_{capability}_fields` "
            f"for this capability alone). To restore the old behaviour of "
            f"exposing every model field, set `remote_expose_all_fields = True` "
            f"-- but note that opens internal columns to filtering and sorting."
        )

    def get_filter_fields(self) -> Any:
        declared = self._declared_on_subclass('filterset_fields')
        if declared is not None:
            return declared
        return self._resolve_exposed_fields('filter')

    @property
    def filterset_fields(self) -> Any:
        return self.get_filter_fields()

    @property
    def filter_fields(self) -> Any:
        # Compatibility with older DRF/url-filter versions.
        return self.get_filter_fields()

    @property
    def ordering_fields(self) -> Any:
        declared = self._declared_on_subclass('ordering_fields')
        if declared is not None:
            return declared
        return self._resolve_exposed_fields('ordering')

    @property
    def search_fields(self) -> Any:
        declared = self._declared_on_subclass('search_fields')
        if declared is not None:
            return declared
        return self._resolve_exposed_fields('search')

    # --- FILTERING ---

    def filter_queryset(self, queryset: Any) -> Any:
        """Standard filtering plus ``exclude__`` support.

        Exclusions honour the same whitelist as inclusions; otherwise
        ``exclude__password__startswith=`` would reintroduce exactly the leak
        the whitelist closes.
        """
        queryset = super().filter_queryset(queryset)

        allowed = set(self.get_filter_fields())
        exclude_params: dict[str, Any] = {}

        for param, value in self.request.query_params.items():
            if not param.startswith('exclude__'):
                continue

            lookup = param[len('exclude__'):]
            field_name = lookup.split('__', 1)[0]
            if field_name not in allowed:
                # Ignored rather than rejected: that is already how DRF treats
                # an unrecognised query parameter.
                continue

            exclude_params[lookup] = self._exclusion_value(lookup, value)

        # One exclude() per parameter: each leaves out the records matching it,
        # which is what chained .exclude() calls mean on the client. A single
        # exclude(**all) would leave out only the records matching all of them
        # at once, and `.exclude(a).exclude(b)` came back with neither removed.
        for lookup, value in exclude_params.items():
            queryset = queryset.exclude(**{lookup: value})

        return queryset

    @classmethod
    def _exclusion_value(cls, lookup: str, value: str) -> Any:
        """The value of one ``exclude__`` parameter, read as the ORM needs it.

        dj-url-filter splits ``in`` and ``range`` on commas on the inclusion
        path, and this path has to do the same. Handed ``'1,2'`` as it came,
        ``exclude(id__in='1,2')`` iterates the string character by character
        and excludes nothing.
        """
        if lookup.rsplit('__', 1)[-1] in SEQUENCE_LOOKUPS:
            return [cls._normalize_value(part)
                    for part in value.split(SEQUENCE_SEPARATOR)]
        return cls._normalize_value(value)

    @staticmethod
    def _normalize_value(value: str) -> str | bool | None:
        """Turn DRF's query-string strings back into Python values."""
        lowered = value.lower()
        if lowered == 'true':
            return True
        if lowered == 'false':
            return False
        if lowered == 'null':
            return None
        return value
