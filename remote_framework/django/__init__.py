"""The Django adapter: a remote resource as a Django model (ADR-031, ADR-032).

``from remote_framework.django import RemoteModel`` is the model for forms,
the admin and querysets; :class:`remote_framework.RemoteModel` is the one that
needs no framework. Importing this package needs no Django and no settings:
each name is imported when first asked for, as ``remote_framework`` does.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..manager import RemoteManager as RemoteManager
    from .models import RemoteModel as RemoteModel

__all__ = ['RemoteModel', 'RemoteManager']


def __getattr__(name: str) -> Any:
    if name == 'RemoteModel':
        from .models import RemoteModel
        return RemoteModel
    if name == 'RemoteManager':
        from ..manager import RemoteManager
        return RemoteManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
