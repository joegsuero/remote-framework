"""Backend errors.

They are defined in :mod:`remote_framework.exceptions`, which imports nothing,
and re-exported here so ``from remote_framework.backends.exceptions import
ConfigurationError`` keeps working. Importing them from *this* module drags in
the backend registry, which is a cycle for any top-level module that only
wants to raise one.
"""

from __future__ import annotations

from ..exceptions import BackendError, ConfigurationError, SerializationError

__all__ = ['BackendError', 'ConfigurationError', 'SerializationError']
