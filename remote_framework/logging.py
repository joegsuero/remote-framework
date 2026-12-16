"""The library's logger namespace, and the redaction of credentials in URLs.

Records are emitted under ``remote_framework`` and its sub-loggers
(``remote_framework.http``, ...), which means Django's ``LOGGING`` setting
configures them like any other::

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

**Credentials in a URL are redacted** wherever the library puts a URL into a
log record or an exception: the password of ``scheme://user:password@host``,
and the value of every query parameter whose name says it is a credential
(``token``, ``access_token``, ``api_key``, ``signature``, ``X-Amz-Credential``,
``sig``, ``code`` ...). The library keeps its own credentials in headers, which
are never logged; this is for the service that takes one in the query string,
and for a presigned URL followed through a redirect. Further names go in
``REMOTE_MODEL_REDACTED_QUERY_PARAMS``.

Only query strings and the userinfo of a URL are touched, never prose: an
error that says "pass token= to the reference" reads the same after.

:class:`RedactingFilter` applies the same rule to any handler, for the
application's own records::

    'filters': {'redact': {'()': 'remote_framework.logging.RedactingFilter'}},
    'handlers': {'console': {'class': 'logging.StreamHandler', 'filters': ['redact']}},

For tracing rather than logging -- correlating one request across services --
see :mod:`remote_framework.observability`. Spans carry ``url.path`` only, never
the query string.
"""

from __future__ import annotations

import logging
import re
from typing import Any, TypeVar, overload

#: Shown in place of a redacted value.
MASK = '***'

_T = TypeVar('_T')

#: A name equal to one of these, after lowercasing and dropping ``-`` and
#: ``_``, is a credential. Short names only match whole: "key" is a credential,
#: "monkey" is not.
_EXACT = frozenset({'key', 'sig', 'code', 'pwd', 'jwt', 'auth', 'session',
                    'sessionid', 'sid', 'sas', 'pass'})
#: A name containing one of these is a credential: ``access_token``,
#: ``client_secret``, ``x-amz-signature``, ``db_password``.
_PARTS = ('token', 'secret', 'password', 'passwd', 'signature', 'apikey',
          'credential', 'privatekey', 'authorization')

# A query parameter: after ?, & or ; (never after a space, so prose is safe),
# its name, and its value up to the next separator, quote or space -- or up to
# the punctuation that ends a sentence, so "?token=x: refused" keeps its colon.
_PARAM = re.compile(r'(?P<lead>[?&;])(?P<name>[^=&;#?\s\'"]+)='
                    r'(?P<value>[^&;#\s\'"]*?)(?=$|[&;#\s\'"]|[:,.)\]](?:\s|$))')
# The password of scheme://user:password@host.
_USERINFO = re.compile(r'(?P<lead>[a-zA-Z][a-zA-Z0-9+.-]*://[^/:@\s\'"]*:)[^/@\s\'"]+@')


def _extra_names() -> frozenset[str]:
    try:
        from .config import SETTINGS
        names = SETTINGS.get_value('REMOTE_MODEL_REDACTED_QUERY_PARAMS') or ()
    except Exception:
        # Settings that cannot be read are reported where they are used;
        # redacting an error message must never be what raises.
        return frozenset()
    return frozenset(_normal(name) for name in names)


def _normal(name: str) -> str:
    return name.lower().replace('-', '').replace('_', '')


def _sensitive(normal: str, extra: frozenset[str]) -> bool:
    return normal in _EXACT or normal in extra or any(part in normal for part in _PARTS)


def is_credential(name: str) -> bool:
    """Whether a query parameter called ``name`` carries a credential."""
    return _sensitive(_normal(name), _extra_names())


@overload
def redact(text: str) -> str: ...
@overload
def redact(text: _T) -> _T: ...
def redact(text: Any) -> Any:
    """``text`` with every credential in a URL inside it masked.

    Anything that is not a string is returned as it is.
    """
    if not isinstance(text, str) or ('=' not in text and '@' not in text):
        return text
    extra = _extra_names()

    def param(match: re.Match[str]) -> str:
        if match['value'] and _sensitive(_normal(match['name']), extra):
            return f"{match['lead']}{match['name']}={MASK}"
        return match[0]
    return _USERINFO.sub(lambda m: f"{m['lead']}{MASK}@", _PARAM.sub(param, text))


#: A URL is redacted as any other text: by what it holds, not by its shape.
redact_url = redact


class RedactingFilter(logging.Filter):
    """Masks credentials in URLs in a record's message and arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: redact(value) for key, value in record.args.items()}
        return True


def get_logger(name: str = 'remote_framework') -> logging.Logger:
    """Return a logger inside the ``remote_framework`` namespace.

    Args:
        name: Logger name, typically ``remote_framework`` or a sub-logger such
            as ``remote_framework.http``.
    """
    return logging.getLogger(name)
