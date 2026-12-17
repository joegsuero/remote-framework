"""The Django adapter: a remote resource as a Django model (ADR-031, ADR-032).

``from remote_framework.django import RemoteModel`` is the model for forms,
the admin and querysets; :class:`remote_framework.RemoteModel` is the one that
needs no framework. Importing this package needs no Django and no settings:
each name is imported when first asked for, as ``remote_framework`` does.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, MutableMapping
from typing import TYPE_CHECKING, Any, Union

if TYPE_CHECKING:
    from ..manager import RemoteManager as RemoteManager
    from .models import RemoteModel as RemoteModel

__all__ = ['RemoteModel', 'RemoteManager', 'load_settings']


def __getattr__(name: str) -> Any:
    if name == 'RemoteModel':
        from .models import RemoteModel
        return RemoteModel
    if name == 'RemoteManager':
        from ..manager import RemoteManager
        return RemoteManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_Path = Union[str, 'os.PathLike[str]']


def load_settings(paths: _Path | Iterable[_Path], namespace: MutableMapping[str, Any], *,
                  from_env: bool = False, environ: Mapping[str, str] | None = None
                  ) -> dict[str, Any]:
    """Put the library's settings from TOML files, and the environment, into ``settings.py``.

    :func:`~remote_framework.configure` refuses in a Django process, because
    Django's settings are read first; this is its counterpart there
    (HALLAZGOS_PRODUCCION P-04)::

        # settings.py
        from remote_framework.django import load_settings

        load_settings('remote.toml', globals(), from_env=True)

    The files are read in order, later ones winning, then -- with
    ``from_env=True`` -- the environment, as :func:`configure` reads them:
    ``REMOTE_SERVICES__<NAME>__<KEY>`` changes one key of a destination, a
    secret is written ``{ env = "NAME" }``. Names and sections are checked
    before anything is set, so a misspelt one stops ``settings.py`` from
    loading. What is set wins over the lines above the call, and lines below
    it win over it. Returns ``{setting name: value}`` as set. Needs no Django
    and no settings configured: ``settings.py`` is still being read.
    """
    from ..config import EnvironmentSource, FileSource, read_sources
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    chain: list[Any] = [FileSource(path) for path in paths]
    if from_env:
        chain.append(EnvironmentSource(environ))
    values, _ = read_sources(chain, base_services=namespace.get('REMOTE_SERVICES'))
    namespace.update(values)
    return values
