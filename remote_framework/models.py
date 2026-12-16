"""The Django model's old address, kept until 1.0 (ADR-032).

The Django ``RemoteModel`` lives in :mod:`remote_framework.django`. Importing
a name from here still gives it, with a ``DeprecationWarning`` that says
where it went. The module itself imports silently, so that Django loading an
app's ``models`` module, or a test collecting this one, does not warn for
code that never asked for the old name.
"""

from __future__ import annotations

import warnings
from typing import Any


def __getattr__(name: str) -> Any:
    if name.startswith('__'):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from .django import models
    value = getattr(models, name)
    warnings.warn(
        f'remote_framework.models.{name} moved to remote_framework.django.models; '
        'import the Django model with "from remote_framework.django import RemoteModel". '
        'remote_framework.RemoteModel is now the model that needs no framework. '
        'This alias goes away in 1.0.',
        DeprecationWarning, stacklevel=2)
    return value
