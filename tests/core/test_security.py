"""Tests for security module."""
import pytest
from remote_framework.security import URLValidator, sanitize_headers, mask_credential
from remote_framework.exceptions import SecurityError


class TestURLValidator:
    """Tests for URL validation policies."""

    def test_valid_https_url(self):
        validator = URLValidator(require_https=True)
        assert validator.validate('https://api.example.com/v1') is True

    def test_http_rejected_when_https_required(self):
        validator = URLValidator(require_https=True)
        with pytest.raises(SecurityError, match="HTTPS is required"):
            validator.validate('http://api.example.com/v1')

    def test_http_allowed_when_https_not_required(self):
        validator = URLValidator(require_https=False)
        assert validator.validate('http://api.example.com/v1') is True

    def test_allowed_hosts_passes(self):
        validator = URLValidator(
            require_https=False,
            allowed_hosts=['api.example.com']
        )
        assert validator.validate('http://api.example.com/v1') is True

    def test_disallowed_host_rejected(self):
        validator = URLValidator(
            require_https=False,
            allowed_hosts=['api.example.com']
        )
        with pytest.raises(SecurityError, match="not in the allowed hosts"):
            validator.validate('http://evil.com/v1')

    def test_none_allowed_hosts_allows_all(self):
        validator = URLValidator(require_https=False, allowed_hosts=None)
        assert validator.validate('http://any-host.com/v1') is True

    def test_invalid_url_format(self):
        validator = URLValidator(require_https=False)
        with pytest.raises(SecurityError, match="Invalid URL format"):
            validator.validate('not-a-url')

    def test_private_ip_blocked(self):
        validator = URLValidator(require_https=False)
        with pytest.raises(SecurityError, match="private network"):
            validator.validate('http://192.168.1.1/api')

    def test_10_prefix_blocked(self):
        validator = URLValidator(require_https=False)
        with pytest.raises(SecurityError, match="private network"):
            validator.validate('http://10.0.0.1/api')

    def test_link_local_blocked(self):
        validator = URLValidator(require_https=False)
        with pytest.raises(SecurityError, match="private network"):
            validator.validate('http://169.254.1.1/api')


class TestSanitizeHeaders:
    """Tests for header sanitization."""

    def test_masks_authorization(self):
        headers = {'Authorization': 'Bearer eyJhbGciOiJIUzI1NiJ9.abc123'}
        sanitized = sanitize_headers(headers)
        assert 'eyJhbGciOiJIUzI1NiJ9.abc123' not in sanitized['Authorization']
        assert 'Bearer' in sanitized['Authorization']

    def test_masks_cookie(self):
        headers = {'Cookie': 'sessionid=abc123def456'}
        sanitized = sanitize_headers(headers)
        assert 'abc123def456' not in sanitized['Cookie']

    def test_preserves_non_sensitive(self):
        headers = {'Content-Type': 'application/json', 'Accept': 'text/html'}
        sanitized = sanitize_headers(headers)
        assert sanitized == headers

    def test_empty_headers(self):
        assert sanitize_headers({}) == {}
        assert sanitize_headers(None) == {}


class TestMaskCredential:
    """Tests for credential masking."""

    def test_mask_bearer_token(self):
        masked = mask_credential('Bearer eyJhbGciOiJIUzI1NiJ9')
        assert masked.startswith('Bearer ')
        assert '***' in masked

    def test_mask_simple_token(self):
        masked = mask_credential('Token abc123def456')
        assert 'Token' in masked
        assert '***' in masked

    def test_mask_short_value(self):
        masked = mask_credential('short')
        assert masked == '***'

    def test_mask_none(self):
        assert mask_credential(None) == '***'

    def test_mask_empty(self):
        assert mask_credential('') == '***'
