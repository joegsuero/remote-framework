"""Tests for the security module.

The SSRF section is written as a table of destinations, because the previous
implementation matched a regex against the hostname *text* and eight of eleven
probes walked straight through it -- including every obfuscated notation of
127.0.0.1 and any DNS name pointing at a private host.
"""
import ipaddress

import pytest

from remote_framework.exceptions import SecurityError
from remote_framework.security import (
    PROFILES,
    URLValidator,
    classify_address,
    clear_dns_cache,
    get_profile,
    mask_credential,
    parse_ip_literal,
    redact_structure,
    sanitize_headers,
)


@pytest.fixture(autouse=True)
def no_dns_cache():
    clear_dns_cache()
    yield
    clear_dns_cache()


def validator(profile='dev', **kwargs):
    """A validator that does not touch DNS, so tests stay hermetic."""
    kwargs.setdefault('resolve_dns', False)
    return URLValidator(profile=profile, **kwargs)


class TestProfiles:
    def test_the_three_documented_profiles_exist(self):
        assert set(PROFILES) == {'public', 'internal', 'dev'}

    def test_unknown_profile_lists_the_valid_ones(self):
        with pytest.raises(SecurityError, match='dev, internal, public'):
            get_profile('paranoid')

    def test_a_profile_instance_passes_through(self):
        assert get_profile(PROFILES['dev']) is PROFILES['dev']

    def test_public_requires_https_and_forbids_private(self):
        profile = PROFILES['public']

        assert profile.require_https is True
        assert profile.allow_private is False
        assert profile.allow_loopback is False

    def test_internal_allows_private_but_demands_an_identity(self):
        profile = PROFILES['internal']

        assert profile.allow_private is True
        assert profile.require_https is False
        assert profile.require_identity is True
        # Still not loopback: that is not "another service on the mesh".
        assert profile.allow_loopback is False

    def test_dev_is_permissive(self):
        profile = PROFILES['dev']

        assert profile.allow_private is True
        assert profile.allow_loopback is True
        assert profile.block_unresolvable is False


class TestHttpsEnforcement:
    def test_https_passes_under_public(self):
        assert validator('public').validate('https://api.example.com/v1') is True

    def test_http_is_rejected_under_public(self):
        with pytest.raises(SecurityError, match='HTTPS is required'):
            validator('public').validate('http://api.example.com/v1')

    def test_the_rejection_points_at_the_internal_profile_not_at_an_off_switch(self):
        # The old message said "set REMOTE_MODEL_REQUIRE_HTTPS=False", which is
        # the worst possible advice: it disables the check everywhere. A
        # defence everybody switches off is worse than no defence.
        with pytest.raises(SecurityError, match="'internal'"):
            validator('public').validate('http://api.example.com/v1')

    def test_http_passes_under_internal(self):
        assert validator('internal').validate('http://svc.cluster.local/v1') is True

    def test_an_explicit_setting_still_overrides_the_profile(self):
        strict = validator('dev', require_https=True)

        with pytest.raises(SecurityError, match='HTTPS is required'):
            strict.validate('http://anything.example.com/v1')

    def test_a_url_without_a_scheme_is_rejected(self):
        with pytest.raises(SecurityError, match='Invalid URL format'):
            validator().validate('not-a-url')


class TestAllowedHosts:
    def test_a_listed_host_passes(self):
        v = validator(allowed_hosts=['api.example.com'])

        assert v.validate('http://api.example.com/v1') is True

    def test_an_unlisted_host_is_rejected(self):
        v = validator(allowed_hosts=['api.example.com'])

        with pytest.raises(SecurityError, match='not in the allowed hosts'):
            v.validate('http://evil.com/v1')

    def test_none_allows_every_host(self):
        assert validator(allowed_hosts=None).validate(
            'http://any-host.com/v1') is True


#: (url, blocked under public, blocked under internal, blocked under dev)
SSRF_MATRIX = [
    ('http://10.0.0.5/x',             True,  False, False),
    ('http://192.168.1.1/x',          True,  False, False),
    ('http://172.16.0.1/x',           True,  False, False),
    ('http://169.254.169.254/latest', True,  True,  True),   # cloud metadata
    ('http://127.0.0.1/x',            True,  True,  False),
    ('http://[::1]/x',                True,  True,  False),
    ('http://[fd00::1]/x',            True,  False, False),
    ('http://[fe80::1]/x',            True,  True,  True),   # IPv6 link-local
    ('http://0.0.0.0/x',              True,  True,  True),
    # Every one of these is 127.0.0.1 written differently. All four used to
    # pass, because the check compared strings.
    ('http://2130706433/x',           True,  True,  False),
    ('http://0177.0.0.1/x',           True,  True,  False),
    ('http://0x7f000001/x',           True,  True,  False),
    ('http://127.1/x',                True,  True,  False),
    ('http://93.184.216.34/x',        False, False, False),  # a public address
]


class TestSsrfProtection:
    @pytest.mark.parametrize('url,blocked_public,blocked_internal,blocked_dev',
                             SSRF_MATRIX)
    def test_destination_matrix(self, url, blocked_public, blocked_internal,
                                blocked_dev):
        expectations = [
            ('public', blocked_public),
            ('internal', blocked_internal),
            ('dev', blocked_dev),
        ]
        for profile, should_block in expectations:
            v = validator(profile, require_https=False)
            if should_block:
                with pytest.raises(SecurityError):
                    v.validate(url)
            else:
                assert v.validate(url) is True

    def test_metadata_hostname_is_blocked_in_every_profile(self):
        for profile in PROFILES:
            v = validator(profile, require_https=False)
            with pytest.raises(SecurityError, match='metadata'):
                v.validate('http://metadata.google.internal/computeMetadata/v1/')

    def test_a_dns_name_resolving_to_loopback_is_blocked(self):
        # This is the DNS hole: the name says nothing, the address says
        # everything. Requires real resolution, so resolve_dns stays on.
        v = URLValidator(profile='public', require_https=False,
                         resolve_dns=True)

        with pytest.raises(SecurityError, match='loopback'):
            v.validate('http://localhost/x')

    def test_a_blocked_private_address_suggests_the_internal_profile(self):
        with pytest.raises(SecurityError, match="'internal'"):
            validator('public', require_https=False).validate('http://10.0.0.5/x')

    def test_link_local_is_never_negotiable(self):
        # No profile suggestion here: there is no profile that would allow it.
        with pytest.raises(SecurityError, match='metadata services'):
            validator('dev').validate('http://169.254.169.254/x')


class TestApprovedAddresses:
    """`approve()` returns what it cleared, so the connection can use it.

    Validating a name and then handing that name to the socket layer is a race
    an attacker who controls the name gets to win: the second lookup need not
    agree with the first. `remote_framework.transport` closes it by connecting
    to these addresses, which only works if the check hands them back.
    """

    def test_it_returns_the_resolved_addresses(self):
        v = URLValidator(profile='dev', resolve_dns=True)

        assert ipaddress.ip_address('127.0.0.1') in v.approve('http://localhost/x')

    def test_an_ip_literal_is_returned_as_itself(self):
        v = URLValidator(profile='dev', resolve_dns=True)

        assert v.approve('http://127.0.0.1:8000/x') == (
            ipaddress.ip_address('127.0.0.1'),)

    def test_it_refuses_what_validate_refuses(self):
        v = URLValidator(profile='dev', resolve_dns=True)

        with pytest.raises(SecurityError, match='metadata services'):
            v.approve('http://169.254.169.254/x')

    def test_nothing_to_pin_is_an_empty_tuple_not_a_failure(self):
        # `dev` tolerates a name that does not resolve, because it is usually
        # served by a test double. There is simply nothing to pin.
        v = URLValidator(profile='dev', resolve_dns=True)

        assert v.approve('http://nothing.invalid/x') == ()

    def test_validate_still_answers_true(self):
        # The public entry point keeps its signature; `approve` is the one
        # that hands back the resolution.
        assert validator('dev').validate('http://api.example.com/x') is True

    def test_approve_redirect_names_the_hop_it_refused(self):
        v = validator('public')

        with pytest.raises(SecurityError, match='Blocked redirect'):
            v.approve_redirect('http://169.254.169.254/',
                               from_url='https://api.example.com/thing')

    def test_approve_redirect_returns_addresses_for_a_safe_hop(self):
        v = URLValidator(profile='dev', resolve_dns=True)

        assert v.approve_redirect('http://127.0.0.1/x') == (
            ipaddress.ip_address('127.0.0.1'),)


class TestRedirectValidation:
    def test_a_safe_redirect_passes(self):
        v = validator('public')

        assert v.validate_redirect('https://api.example.com/v2') is True

    def test_a_redirect_to_the_metadata_service_is_blocked(self):
        v = validator('public')

        with pytest.raises(SecurityError, match='Blocked redirect'):
            v.validate_redirect('http://169.254.169.254/latest/meta-data/')

    def test_the_error_names_where_the_redirect_came_from(self):
        v = validator('public')

        with pytest.raises(SecurityError, match='api.example.com'):
            v.validate_redirect('http://169.254.169.254/',
                                from_url='https://api.example.com/thing')


class TestParseIpLiteral:
    @pytest.mark.parametrize('raw,expected', [
        ('127.0.0.1', '127.0.0.1'),
        ('2130706433', '127.0.0.1'),
        ('0x7f000001', '127.0.0.1'),
        ('0177.0.0.1', '127.0.0.1'),
        ('127.1', '127.0.0.1'),
        ('::1', '::1'),
        ('fd00::1', 'fd00::1'),
    ])
    def test_every_notation_normalises_to_the_same_address(self, raw, expected):
        assert parse_ip_literal(raw) == ipaddress.ip_address(expected)

    @pytest.mark.parametrize('raw', ['example.com', 'svc.cluster.local', 'x'])
    def test_a_name_is_not_a_literal(self, raw):
        assert parse_ip_literal(raw) is None


class TestClassifyAddress:
    @pytest.mark.parametrize('raw,expected', [
        ('127.0.0.1', 'loopback'),
        ('::1', 'loopback'),
        ('169.254.169.254', 'link_local'),
        ('fe80::1', 'link_local'),
        ('10.0.0.1', 'private'),
        ('192.168.1.1', 'private'),
        ('fd00::1', 'private'),
        ('0.0.0.0', 'unspecified'),
        ('224.0.0.1', 'multicast'),
        ('93.184.216.34', None),
    ])
    def test_classification(self, raw, expected):
        assert classify_address(ipaddress.ip_address(raw)) == expected


class TestSanitizeHeaders:
    def test_masks_authorization(self):
        headers = {'Authorization': 'Bearer eyJhbGciOiJIUzI1NiJ9.abc123'}
        sanitized = sanitize_headers(headers)

        assert 'eyJhbGciOiJIUzI1NiJ9.abc123' not in sanitized['Authorization']
        assert 'Bearer' in sanitized['Authorization']

    def test_masks_cookie(self):
        sanitized = sanitize_headers({'Cookie': 'sessionid=abc123def456'})

        assert 'abc123def456' not in sanitized['Cookie']

    def test_preserves_non_sensitive(self):
        headers = {'Content-Type': 'application/json', 'Accept': 'text/html'}

        assert sanitize_headers(headers) == headers

    def test_empty_headers(self):
        assert sanitize_headers({}) == {}
        assert sanitize_headers(None) == {}


class TestMaskCredential:
    def test_mask_bearer_token(self):
        masked = mask_credential('Bearer eyJhbGciOiJIUzI1NiJ9')

        assert masked.startswith('Bearer ')
        assert '***' in masked

    def test_mask_simple_token(self):
        masked = mask_credential('Token abc123def456')

        assert 'Token' in masked
        assert '***' in masked

    def test_mask_short_value(self):
        assert mask_credential('short') == '***'

    def test_mask_none(self):
        assert mask_credential(None) == '***'

    def test_mask_empty(self):
        assert mask_credential('') == '***'


class TestRedactStructure:
    @pytest.mark.parametrize('key', [
        'password', 'client_secret', 'accessToken', 'api-key', 'apiKey', 'API_KEY',
        'refresh_token', 'Authorization', 'pin', 'PIN', 'user_pin', 'userPin',
        'pin-code', 'otp', 'otp_code', 'totp', 'salt', 'password_salt',
    ])
    def test_a_value_under_a_credential_name_is_masked(self, key):
        assert redact_structure({key: 'value'}) == {key: '***'}

    @pytest.mark.parametrize('key', ['shipping', 'opinion', 'spinner', 'hotpot', 'basalt'])
    def test_a_short_name_inside_an_ordinary_word_masks_nothing(self, key):
        # pin, otp and salt used to match anywhere in the key, so a validation
        # message under `shipping` came back as '***' and the caller could
        # not tell which part of the address was wrong.
        problem = {key: ['street: shorter than its min_length of 1']}

        assert redact_structure(problem) == problem
