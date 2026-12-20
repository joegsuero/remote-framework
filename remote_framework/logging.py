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


# --- WHICH REQUEST A LINE BELONGS TO ----------------------------------------------

#: The attributes :class:`ContextFilter` sets on every record, and the JSON
#: key :class:`JsonFormatter` writes each under.
CONTEXT_FIELDS = ('correlation_id', 'trace_id', 'span_id', 'caller', 'user_id')


def _trace_ids() -> tuple[str | None, str | None]:
    """``(trace_id, span_id)`` of the code running now: OpenTelemetry's, else ours."""
    try:
        from opentelemetry import trace
    except ImportError:
        pass
    else:
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            return format(span.trace_id, '032x'), format(span.span_id, '016x')
    from .observability import current_trace
    current = current_trace()
    return (current.trace_id, current.span_id) if current is not None else (None, None)


class ContextFilter(logging.Filter):
    """Puts on every record which request it was written for.

    ``record.correlation_id`` (``X-Correlation-Id``, the same in every
    service a request crossed), ``trace_id`` and ``span_id`` (the trace's, as
    a collector shows it), ``caller`` (the service whose key signed the
    request) and ``user_id`` (the end user it carries), each ``None`` outside
    a request. With them, a log aggregator joins the lines of one purchase
    across four services. Put it on a handler, as ``RedactingFilter``::

        'filters': {'context': {'()': 'remote_framework.logging.ContextFilter'}},
        'handlers': {'console': {'class': 'logging.StreamHandler',
                                 'filters': ['context']}},

    Use the fields in any format (``%(correlation_id)s``), or write JSON with
    :class:`JsonFormatter`. Never fails a record: a filter that raises loses
    the line it was meant to explain.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            from .context import current_caller, current_context
            context = current_context()
            trace_id, span_id = _trace_ids()
            values = {'correlation_id': context.correlation_id, 'trace_id': trace_id,
                      'span_id': span_id, 'caller': current_caller(),
                      'user_id': context.user_id}
        except Exception:       # pragma: no cover - a broken context must not lose a line
            values = dict.fromkeys(CONTEXT_FIELDS)
        for name, value in values.items():
            if not hasattr(record, name):
                setattr(record, name, value)
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line: what an aggregator (Loki, CloudWatch, Datadog) reads.

    ``ts`` (UTC, milliseconds), ``level``, ``logger``, ``message``, the fields
    :class:`ContextFilter` set that are not ``None``, ``service`` when given,
    anything passed as ``extra={'data': {...}}``, and ``exception`` with the
    traceback. Credentials are not redacted here: add
    :class:`RedactingFilter` to the handler, which runs before the format::

        'formatters': {'json': {'()': 'remote_framework.logging.JsonFormatter',
                                'service': 'orders'}},
    """

    def __init__(self, service: str | None = None) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        import datetime
        import json
        line: dict[str, object] = {
            'ts': datetime.datetime.fromtimestamp(record.created, datetime.timezone.utc)
            .isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
            'level': record.levelname,
            'logger': record.name,
            'message': record.getMessage(),
        }
        if self.service:
            line['service'] = self.service
        for name in CONTEXT_FIELDS:
            value = getattr(record, name, None)
            if value is not None:
                line[name] = value
        data = getattr(record, 'data', None)
        if isinstance(data, dict):
            for key, value in data.items():
                line.setdefault(str(key), value)
        if record.exc_info:
            line['exception'] = self.formatException(record.exc_info)
        return json.dumps(line, ensure_ascii=False, default=str)


def get_logger(name: str = 'remote_framework') -> logging.Logger:
    """Return a logger inside the ``remote_framework`` namespace.

    Args:
        name: Logger name, typically ``remote_framework`` or a sub-logger such
            as ``remote_framework.http``.
    """
    return logging.getLogger(name)
