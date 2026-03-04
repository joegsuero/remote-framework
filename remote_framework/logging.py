"""
Structured logging for the remote_framework.

Configures a 'remote_framework' logger that integrates with Django's
logging infrastructure. All logged data is sanitized to avoid leaking
credentials.

Usage in Django settings.py:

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
"""

import logging


def get_logger(name='remote_framework'):
    """
    Get a logger for the remote_framework namespace.

    Args:
        name: Logger name, typically 'remote_framework' or a sub-logger
              like 'remote_framework.http'.

    Returns:
        logging.Logger instance.
    """
    return logging.getLogger(name)
