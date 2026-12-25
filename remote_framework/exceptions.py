"""Exception hierarchy.

Two families, split by what the caller can do about the failure.

``RemoteAPIError`` means the service **answered**, and answered with an error.
The request definitely arrived. Its subclasses name the answer, so a caller can
tell "your payload is wrong" from "that resource is gone" from "the service is
down" without reading ``status_code``.

``RemoteConnectionError`` means the request may never have arrived, or the
answer never came back. Nothing can be concluded about server-side state --
which is exactly why non-idempotent requests are not retried.

Everything new subclasses one of the two, so existing ``except RemoteAPIError``
and ``except RemoteConnectionError`` handlers keep catching what they caught.

``BackendError`` and its subclasses are a third, smaller family: the library
was configured or used wrongly, and no request was attempted. They live here
rather than in ``remote_framework.backends.exceptions`` -- which re-exports
them -- because this module imports nothing. A module that only needs to raise
a ``ConfigurationError`` should not have to import the backend registry to do
it, and one that did produced a circular import.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


class RemoteModelException(Exception):
    """Base exception for all remote model operations.

    Its message never carries a credential found in a URL: errors are logged,
    reported and pasted into issues, and many of them name the URL that
    failed -- with its query string, and with the presigned target of a
    redirect. See :mod:`remote_framework.logging`.
    """

    def __init__(self, *args: Any) -> None:
        super().__init__(*(_redacted(arg) for arg in args))


class ObjectDoesNotExist(RemoteModelException):
    """A query matched nothing.

    Raised by ``QuerySet.get()``. Distinct from :class:`RemoteNotFound`, which
    is a 404 on a specific resource URL.
    """


class MultipleObjectsReturned(RemoteModelException):
    """Multiple objects were returned when only one was expected."""


class SecurityError(RemoteModelException):
    """Security policy violation (HTTPS enforcement, disallowed hosts, SSRF)."""


class InvalidFilter(RemoteModelException, ValueError):
    """A filter that cannot be put on the wire as it was written.

    A ``ValueError``, as the ORM's own refusal of ``x__gt=None`` is, and passed
    through every layer untouched: it is a mistake in the query, and reported
    as a connection failure it would send the reader to the network.
    """


class AsyncOnly(RemoteModelException, TypeError):
    """A synchronous call on a backend that is only awaited (``AsyncHttpBackend``).

    A ``TypeError``, and passed through untouched like ``InvalidFilter``: it is
    a mistake in the calling code. Before it existed the inherited synchronous
    method ran -- a blocking request in the event loop, on a session outside
    the async transport.
    """


class ContractError(RemoteModelException):
    """A contract declaration that cannot be honoured.

    Raised when the declaration is imported, never while serving: a contract
    that could not be served, faked or exported has to fail where it is
    written. It carries every problem found in one declaration, because each
    round of fix-and-reimport costs a restart.
    """

    def __init__(self, subject: object, problems: Iterable[object]) -> None:
        self.subject = subject
        self.problems = tuple(problems)
        listing = '\n'.join(f'  - {problem}' for problem in self.problems)
        super().__init__(f'{subject} is not a valid contract:\n{listing}')


# --- THE SERVICE ANSWERED ---------------------------------------------------


class BackendError(Exception):
    """General backend error for remote operations."""


class ConfigurationError(BackendError):
    """The library was configured in a way that cannot work.

    Raised while a backend is being built, never mid-request: a wrong path or
    a missing base URL should fail where it can still be read as a
    configuration problem.
    """


class SerializationError(BackendError):
    """Data serialization/deserialization error."""


class RealServiceCalled(AssertionError):
    """A test has a :func:`~remote_framework.testing.fake` of a service open, and a
    client that does not use it was about to call the real one. Nothing was sent.

    A mistake of the test and not a failure of the service, so it is not a
    :class:`RemoteModelException`: code that has an answer for a service that is
    down would take it for one, and the test would pass.
    """


class RemoteAPIError(RemoteModelException):
    """The remote API returned an error response.

    Attributes:
        status_code: the HTTP status, when there was one.
        response_data: the parsed body when it parsed as JSON, else the text.
            Redacted: values under sensitive-looking keys are masked, because
            this ends up in logs.
        code: which business error it was, when the service said so
            (``'out_of_stock'``), else ``None``. The generated client raises
            the class the contract declares for it instead of this one; a
            client whose contract is older than the service has the code.
    """

    #: Statuses this class is the natural type for. Subclasses narrow it.
    status_codes: tuple[int, ...] = ()

    def __init__(self, message: Any, status_code: int | None = None,
                 response_data: Any = None) -> None:
        self.message = _redacted(message)
        self.status_code = status_code
        self.response_data = response_data
        code = response_data.get('code') if isinstance(response_data, dict) else None
        self.code: str | None = code if isinstance(code, str) else None
        super().__init__(self.message)


class RemoteValidationError(RemoteAPIError):
    """The service rejected the payload (400, 422).

    A Django developer expects something shaped like ``ValidationError``, so
    per-field detail is reachable without unpacking the body by hand::

        try:
            Product.objects.create(price=-1)
        except RemoteValidationError as e:
            print(e.error_dict)   # {'price': ['Must be a positive number.']}
            print(e.messages)     # ['Must be a positive number.']
    """

    status_codes = (400, 422)

    @property
    def error_dict(self) -> dict[Any, list[Any]]:
        """Field name -> list of messages. Empty when the body was not a dict."""
        data = self.response_data
        if not isinstance(data, dict):
            return {}
        by_location = _pydantic_errors(data)
        if by_location is not None:
            return by_location
        return {
            field: value if isinstance(value, list) else [value]
            for field, value in data.items()
        }

    @property
    def messages(self) -> list[str]:
        """Every message, flattened, whatever shape the body arrived in."""
        data = self.response_data
        if isinstance(data, dict):
            return [str(m) for values in self.error_dict.values() for m in values]
        if isinstance(data, list):
            return [str(item) for item in data]
        return [str(data)] if data else []


_LOCATIONS = frozenset({'body', 'query', 'path', 'header', 'cookie'})


def _pydantic_errors(data: dict[Any, Any]) -> dict[Any, list[Any]] | None:
    """FastAPI's 422, ``{"detail": [{"loc": [...], "msg": ...}]}``, by field.

    Read as it came it was one field named ``detail`` holding a list of
    dicts, and an app passing it on answered ``{"detail": {"detail": [...]}}``.
The field is the last name of ``loc`` that is
    not where it was sent (``body``, ``query``...); an error about the whole
    body goes under ``non_field_errors``. ``None`` for any other shape.
    """
    items = data.get('detail')
    if len(data) != 1 or not isinstance(items, list) or not items:
        return None
    if not all(isinstance(item, dict) and 'msg' in item and 'loc' in item for item in items):
        return None
    errors: dict[Any, list[Any]] = {}
    for item in items:
        location = item['loc'] if isinstance(item['loc'], (list, tuple)) else [item['loc']]
        names = [str(part) for part in location
                 if not isinstance(part, int) and str(part) not in _LOCATIONS]
        field = names[-1] if names else 'non_field_errors'
        errors.setdefault(field, []).append(item['msg'])
    return errors


class RemoteAuthenticationError(RemoteAPIError):
    """Credentials are missing, malformed or expired (401)."""

    status_codes = (401,)


class RemotePermissionDenied(RemoteAPIError):
    """Authenticated, but not allowed (403)."""

    status_codes = (403,)


class RemoteNotFound(RemoteAPIError):
    """The resource does not exist at that URL (404)."""

    status_codes = (404,)


class RemoteConflict(RemoteAPIError):
    """The request conflicts with the current state (409)."""

    status_codes = (409,)


class RemoteRateLimited(RemoteAPIError):
    """Too many requests (429).

    ``retry_after`` carries the server's own advice, in seconds, when it sent a
    ``Retry-After`` header. Honour it: it beats any backoff computed blindly.
    """

    status_codes = (429,)

    def __init__(self, message: Any, status_code: int | None = None,
                 response_data: Any = None, retry_after: float | None = None) -> None:
        self.retry_after = retry_after
        super().__init__(message, status_code=status_code,
                         response_data=response_data)


class RemoteServerError(RemoteAPIError):
    """The service failed while handling the request (5xx).

    Unlike a 4xx, this says nothing about whether the request was valid, and it
    is the category a circuit breaker counts.
    """

    status_codes = (500, 501, 505)


class RemoteUnavailable(RemoteServerError):
    """The service is down, overloaded or unreachable through a gateway.

    502, 503 and 504. Retrying later is reasonable; retrying immediately is not.
    ``retry_after`` is how much later, in seconds, when the server said so with a
    ``Retry-After`` header.
    """

    status_codes = (502, 503, 504)

    def __init__(self, message: Any, status_code: int | None = None,
                 response_data: Any = None, retry_after: float | None = None) -> None:
        self.retry_after = retry_after
        super().__init__(message, status_code=status_code,
                         response_data=response_data)


# --- THE SERVICE MAY NEVER HAVE ANSWERED ------------------------------------


class RemoteConnectionError(RemoteModelException):
    """Unable to reach the remote API, or the response never arrived.

    Whether the server processed the request is unknowable from here.
    """


class RemoteTimeout(RemoteConnectionError):
    """The request took longer than the configured timeout.

    Specifically *not* proof that nothing happened: the server may have
    completed the work and lost the race to answer.
    """


class UnresolvableHost(RemoteConnectionError):
    """The service's name does not resolve, so nothing was sent.

    What a stopped service looks like from the inside of a container network:
    the name leaves DNS with the container. It is a connection failure -- the
    request is retried, counts for the circuit breaker and is a 503 to whoever
    called this service -- not a security decision. A name that resolves to an
    address the profile forbids is still a :class:`SecurityError`.

    Unlike its parent, this one *is* proof that nothing happened: the request
    never left this process.
    """


#: Maps an HTTP status to the exception class that names it.
_STATUS_EXCEPTIONS: dict[int, type[RemoteAPIError]] = {}
for _cls in (RemoteValidationError, RemoteAuthenticationError,
             RemotePermissionDenied, RemoteNotFound, RemoteConflict,
             RemoteRateLimited, RemoteServerError, RemoteUnavailable):
    for _status in _cls.status_codes:
        _STATUS_EXCEPTIONS[_status] = _cls
del _cls, _status


def exception_for_status(status_code: int | None) -> type[RemoteAPIError]:
    """Return the most specific exception class for ``status_code``.

    Falls back by class of status, so an unlisted 5xx is still a
    :class:`RemoteServerError` and an unlisted 4xx is still a
    :class:`RemoteAPIError`.
    """
    if status_code in _STATUS_EXCEPTIONS:
        return _STATUS_EXCEPTIONS[status_code]
    if status_code is not None and 500 <= status_code < 600:
        return RemoteServerError
    return RemoteAPIError


def _redacted(value: Any) -> Any:
    # Imported here: this module imports nothing at import time, so that
    # anything may raise its errors without a circular import.
    from .logging import redact
    return redact(value)

