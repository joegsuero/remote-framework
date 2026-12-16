"""remote-framework — serve and call Python services from one declared contract.

The public surface is deliberately small. Everything else is an implementation
detail that may move as the contract layer lands.
"""

__version__ = '0.5.0'

__all__ = [
    '__version__',
    'configure',
    'RemoteModel',
    'RemoteManager',
    'RemoteQuerySet',
    'MockBackend',
    'mock_remote_model',
    # The contract
    'service',
    'Resource',
    'Message',
    'Field',
    'contract_of',
    'action',
    'ContractError',
    # Deadlines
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
]

_EXCEPTION_NAMES = frozenset(
    name for name in __all__
    if name.startswith('Remote') or name in (
        'ObjectDoesNotExist', 'MultipleObjectsReturned', 'SecurityError',
        'ConfigurationError', 'ContractError', 'InvalidFilter')
) - {'RemoteModel', 'RemoteManager', 'RemoteQuerySet'}


def __getattr__(name):
    """Import the public names on demand.

    Keeps ``import remote_framework`` free of side effects: importing the
    package must not require Django to be configured yet.
    """
    if name == 'configure':
        from .config import configure
        return configure
    if name in ('RemoteModel',):
        # The model that needs no framework (ADR-032); the Django one is
        # remote_framework.django.RemoteModel.
        from .remote_model import RemoteModel
        return RemoteModel
    if name in ('RemoteManager',):
        from .manager import RemoteManager
        return RemoteManager
    if name in ('RemoteQuerySet',):
        from .query import RemoteQuerySet
        return RemoteQuerySet
    if name in ('MockBackend', 'mock_remote_model'):
        from . import testing
        return getattr(testing, name)
    if name in ('service', 'Resource', 'Message', 'Field', 'contract_of', 'action'):
        from . import contract
        return getattr(contract, name)
    if name in ('deadline', 'Deadline', 'current_deadline', 'DeadlineExceeded'):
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
