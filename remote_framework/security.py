"""
Security utilities for the remote_framework.

Provides URL validation, credential sanitization, and host whitelisting
to protect against SSRF, credential leaking, and insecure connections.
"""

import re
from urllib.parse import urlparse

from .exceptions import SecurityError


class URLValidator:
    """Validates URLs against security policies (HTTPS enforcement, allowed hosts)."""

    def __init__(self, require_https=True, allowed_hosts=None):
        self.require_https = require_https
        self.allowed_hosts = allowed_hosts  # None means all hosts allowed

    def validate(self, url):
        """
        Validate a URL against security policies.
        Raises SecurityError if validation fails.
        """
        parsed = urlparse(url)

        if not parsed.scheme or not parsed.netloc:
            raise SecurityError(
                f"Invalid URL format: '{url}'. Must include scheme and host."
            )

        # HTTPS enforcement
        if self.require_https and parsed.scheme != 'https':
            raise SecurityError(
                f"HTTPS is required but URL uses '{parsed.scheme}'. "
                f"Set REMOTE_MODEL_REQUIRE_HTTPS=False to allow HTTP connections."
            )

        # Allowed hosts check
        if self.allowed_hosts is not None:
            hostname = parsed.hostname
            if hostname not in self.allowed_hosts:
                raise SecurityError(
                    f"Host '{hostname}' is not in the allowed hosts list. "
                    f"Add it to REMOTE_MODEL_ALLOWED_HOSTS to allow connections."
                )

        # Block private/internal IPs to prevent SSRF
        self._check_for_ssrf(parsed)

        return True

    def _check_for_ssrf(self, parsed_url):
        """Reject URLs pointing to private/internal network addresses."""
        hostname = parsed_url.hostname
        if not hostname:
            return

        # Block common internal hostnames (except localhost in dev)
        private_patterns = [
            r'^10\.',
            r'^172\.(1[6-9]|2[0-9]|3[01])\.',
            r'^192\.168\.',
            r'^0\.',
            r'^169\.254\.',  # Link-local
        ]

        for pattern in private_patterns:
            if re.match(pattern, hostname):
                raise SecurityError(
                    f"Requests to private network addresses are blocked: '{hostname}'. "
                    f"This is a security measure to prevent SSRF attacks."
                )


def sanitize_headers(headers):
    """
    Remove sensitive headers from a headers dict for safe logging.
    Returns a new dict with sensitive values masked.
    """
    if not headers:
        return {}

    sensitive_keys = {
        'authorization', 'cookie', 'set-cookie',
        'x-api-key', 'x-csrf-token', 'proxy-authorization',
    }

    sanitized = {}
    for key, value in headers.items():
        if key.lower() in sensitive_keys:
            sanitized[key] = mask_credential(value)
        else:
            sanitized[key] = value

    return sanitized


def mask_credential(value):
    """
    Mask a credential string for safe logging.

    Examples:
        'Bearer eyJ0eXAi...abc123' -> 'Bearer eyJ0***123'
        'Token abc123def456' -> 'Token abc***456'
        'Basic dXNlcjpwYXNz' -> 'Basic dXN***YXNz'
    """
    if not value or not isinstance(value, str):
        return '***'

    parts = value.split(' ', 1)

    if len(parts) == 2:
        # Format: "Scheme credential"
        scheme, credential = parts
        return f"{scheme} {_mask_string(credential)}"

    return _mask_string(value)


def _mask_string(s):
    """Mask the middle of a string, preserving first 3 and last 3 chars."""
    if len(s) <= 6:
        return '***'
    return f"{s[:3]}***{s[-3:]}"
