"""The library's logger namespace.

Nothing more than a named logger, wired so a project can turn the library's
output up or down without touching its own. Records are emitted under
``remote_framework`` and its sub-loggers (``remote_framework.http``, ...), which
means Django's ``LOGGING`` setting configures them like any other::

    LOGGING = {
        'version': 1,
        'handlers': {
            'console': {'class': 'logging.StreamHandler'},
        },
        'loggers': {
            'remote_framework': {
                'handlers': ['console'],
                'level': 'DEBUG',
            },
        },
    }

**No redaction happens here.** URLs are logged as given, and a service that
takes a token in the query string will have that token in the log. The library
keeps credentials in headers, which are not logged, but a caller that puts one
elsewhere is responsible for it. Adding a filter is the way to enforce that:

    class RedactTokens(logging.Filter):
        def filter(self, record):
            record.msg = TOKEN_RE.sub('token=***', str(record.msg))
            return True

For tracing rather than logging -- correlating one request across services --
see :mod:`remote_framework.observability`.
"""

import logging


def get_logger(name='remote_framework'):
    """Return a logger inside the ``remote_framework`` namespace.

    Args:
        name: Logger name, typically ``remote_framework`` or a sub-logger such
            as ``remote_framework.http``.
    """
    return logging.getLogger(name)
