"""remote-framework — serve and call Python services from one declared contract.

The public surface is deliberately small. Everything else is an implementation
detail that may move as the contract layer lands.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

__version__ = '0.5.0'

__all__ = [
    '__version__',
    'configure',
    # Not RemoteManager, which is the Django adapter's: `import *` reads every
    # name here, and failed wherever Django is not installed.
    'RemoteModel',
    'RemoteQuerySet',
    'MockBackend',
    # The contract
    'service',
    'Resource',
    'Message',
    'DomainError',
    'DomainEvent',
    'Field',
    'contract_of',
    'action',
    'ContractError',
    # Calling
    'client',
    # Serving
    'attempt_key',
    'request_key',
    'with_the_write',
    # Deadlines
    'compensating',
    'deadline',
    'Deadline',
    'current_deadline',
    'DeadlineExceeded',
    # Per-request context
    'request_context',
    'RequestContext',
    'current_context',
    # Observability
    'Instrumentation',
    'Span',
    'TraceContext',
    'current_trace',
    'set_instrumentation',
    # Transport security
    'TLSConfig',
    'SpiffeVerifier',
    # Service identity
    'ServiceToken',
    'TokenManager',
    'RequestSigner',
    'SignatureVerifier',
    'RemoteModelException',
    'ConfigurationError',
    'ObjectDoesNotExist',
    'MultipleObjectsReturned',
    'SecurityError',
    'InvalidFilter',
    # The service answered with an error
    'RemoteAPIError',
    'RemoteValidationError',
    'RemoteAuthenticationError',
    'RemotePermissionDenied',
    'RemoteNotFound',
    'RemoteConflict',
    'RemoteRateLimited',
    'RemoteServerError',
    'RemoteUnavailable',
    # The service may never have answered
    'RemoteConnectionError',
    'RemoteTimeout',
    'UnresolvableHost',
]

# What a type checker reads: the same names as __getattr__ below, imported
# eagerly only for it. At runtime nothing here runs, and the package stays
# free of import-time side effects.
if TYPE_CHECKING:
    from .client import client as client
    from .config import configure as configure
    from .context import RequestContext as RequestContext
    from .context import current_context as current_context
    from .context import request_context as request_context
    from .contract import DomainError as DomainError
    from .contract import DomainEvent as DomainEvent
    from .contract import Field as Field
    from .contract import Message as Message
    from .contract import Resource as Resource
    from .contract import action as action
    from .contract import contract_of as contract_of
    from .contract import service as service
    from .deadlines import Deadline as Deadline
    from .deadlines import DeadlineExceeded as DeadlineExceeded
    from .deadlines import compensating as compensating
    from .deadlines import current_deadline as current_deadline
    from .deadlines import deadline as deadline
    from .exceptions import ConfigurationError as ConfigurationError
    from .exceptions import ContractError as ContractError
    from .exceptions import InvalidFilter as InvalidFilter
    from .exceptions import MultipleObjectsReturned as MultipleObjectsReturned
    from .exceptions import ObjectDoesNotExist as ObjectDoesNotExist
    from .exceptions import RemoteAPIError as RemoteAPIError
    from .exceptions import RemoteAuthenticationError as RemoteAuthenticationError
    from .exceptions import RemoteConflict as RemoteConflict
    from .exceptions import RemoteConnectionError as RemoteConnectionError
    from .exceptions import RemoteModelException as RemoteModelException
    from .exceptions import RemoteNotFound as RemoteNotFound
    from .exceptions import RemotePermissionDenied as RemotePermissionDenied
    from .exceptions import RemoteRateLimited as RemoteRateLimited
    from .exceptions import RemoteServerError as RemoteServerError
    from .exceptions import RemoteTimeout as RemoteTimeout
    from .exceptions import RemoteUnavailable as RemoteUnavailable
    from .exceptions import RemoteValidationError as RemoteValidationError
    from .exceptions import SecurityError as SecurityError
    from .exceptions import UnresolvableHost as UnresolvableHost
    from .handler import attempt_key as attempt_key
    from .handler import request_key as request_key
    from .handler import with_the_write as with_the_write
    from .manager import RemoteManager as RemoteManager
    from .observability import Instrumentation as Instrumentation
    from .observability import Span as Span
    from .observability import TraceContext as TraceContext
    from .observability import current_trace as current_trace
    from .observability import set_instrumentation as set_instrumentation
    from .query import RemoteQuerySet as RemoteQuerySet
    from .remote_model import RemoteModel as RemoteModel
    from .signing import RequestSigner as RequestSigner
    from .signing import SignatureVerifier as SignatureVerifier
    from .testing import MockBackend as MockBackend
    from .tls import SpiffeVerifier as SpiffeVerifier
    from .tls import TLSConfig as TLSConfig
    from .tokens import ServiceToken as ServiceToken
    from .tokens import TokenManager as TokenManager

_EXCEPTION_NAMES = frozenset(
    name for name in __all__
    if name.startswith('Remote') or name in (
        'ObjectDoesNotExist', 'MultipleObjectsReturned', 'SecurityError',
        'ConfigurationError', 'ContractError', 'InvalidFilter',
        'UnresolvableHost')
) - {'RemoteModel', 'RemoteQuerySet'}


def __getattr__(name: str) -> Any:
    """Import the public names on demand.

    Keeps ``import remote_framework`` free of side effects: importing the
    package must not require Django to be configured yet.
    """
    if name == 'configure':
        from .config import configure
        return configure
    if name in ('RemoteModel',):
        # The model that needs no framework; the Django one is
        # remote_framework.django.RemoteModel.
        from .remote_model import RemoteModel
        return RemoteModel
    if name in ('RemoteManager',):
        from .manager import RemoteManager
        return RemoteManager
    if name in ('RemoteQuerySet',):
        from .query import RemoteQuerySet
        return RemoteQuerySet
    if name == 'MockBackend':
        from . import testing
        return getattr(testing, name)
    if name in ('service', 'Resource', 'Message', 'DomainError', 'DomainEvent', 'Field',
                'contract_of', 'action'):
        from . import contract
        return getattr(contract, name)
    if name == 'client':
        # The submodule, which calls like the function: once it is
        # loaded Python makes it this attribute anyway.
        import importlib
        return importlib.import_module('.client', __name__)
    if name in ('attempt_key', 'request_key', 'with_the_write'):
        from . import handler
        return getattr(handler, name)
    if name in ('deadline', 'Deadline', 'current_deadline', 'DeadlineExceeded',
                'compensating'):
        from . import deadlines
        return getattr(deadlines, name)
    if name in ('request_context', 'RequestContext', 'current_context'):
        from . import context
        return getattr(context, name)
    if name in ('Instrumentation', 'Span', 'TraceContext', 'current_trace',
                'set_instrumentation'):
        from . import observability
        return getattr(observability, name)
    if name in ('TLSConfig', 'SpiffeVerifier'):
        from . import tls
        return getattr(tls, name)
    if name in ('ServiceToken', 'TokenManager'):
        from . import tokens
        return getattr(tokens, name)
    if name in ('RequestSigner', 'SignatureVerifier'):
        from . import signing
        return getattr(signing, name)
    if name in _EXCEPTION_NAMES:
        from . import exceptions
        return getattr(exceptions, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
