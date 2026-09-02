"""Django middleware that makes a deadline cross the process boundary.

This is the half that turns a local budget into a *propagated* one. The client
side sends what is left of its budget on every request; this reads it back on
the receiving service and installs it, so any call that service makes in turn
inherits the remainder rather than starting a fresh thirty seconds.

Add it high in the stack, above anything that does remote work::

    MIDDLEWARE = [
        'remote_framework.middleware.RemoteDeadlineMiddleware',
        ...
    ]
    REMOTE_MODEL_DEADLINE = 10.0     # local ceiling, in seconds

Without it a chain still works -- each hop just starts its own budget, which is
the behaviour you had before deadlines existed.
"""

import logging

from .config import SETTINGS
from .deadlines import DEADLINE_HEADER, Deadline, deadline, parse_deadline_header

logger = logging.getLogger('remote_framework.deadlines')


def _header_key(header_name):
    """Django's WSGI spelling of a header name."""
    return 'HTTP_' + header_name.upper().replace('-', '_')


class RemoteDeadlineMiddleware:
    """Install a deadline for the duration of each request.

    The budget is the **tighter** of what the caller sent and what this service
    allows itself. That direction matters both ways:

    * An upstream service with 2 seconds left must not be waited on for 10.
    * A caller claiming 900 seconds must not be able to pin a worker here for
      900. On an untrusted edge the inbound header is a client-supplied number,
      and ``REMOTE_MODEL_DEADLINE`` is what keeps it honest.

    With no header and no ``REMOTE_MODEL_DEADLINE``, this does nothing.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    @property
    def header_name(self):
        return SETTINGS.get_value('REMOTE_MODEL_DEADLINE_HEADER',
                                  default=DEADLINE_HEADER)

    @property
    def local_budget(self):
        return SETTINGS.get_value('REMOTE_MODEL_DEADLINE', default=None)

    def deadline_for(self, request):
        """The budget this request runs under, or ``None``."""
        inbound = parse_deadline_header(
            request.META.get(_header_key(self.header_name)))
        local = self.local_budget

        if inbound is None:
            return None if local is None else Deadline.after(float(local))
        if local is None:
            return inbound
        # `set_deadline` keeps the tighter of the two; handing it both is
        # enough, and keeps the rule in one place.
        return min((inbound, Deadline.after(float(local))),
                   key=lambda d: d.remaining())

    def __call__(self, request):
        budget = self.deadline_for(request)
        if budget is None:
            return self.get_response(request)

        logger.debug("Request %s %s under %r",
                     request.method, request.path, budget)
        with deadline(budget):
            return self.get_response(request)
