"""Tests for the typed exception hierarchy.

The point of the hierarchy is that a caller can act on a failure without
reading `status_code` and without guessing whether the request reached the
server. Both of those are asserted here.
"""
import pytest

from remote_framework.exceptions import (
    MultipleObjectsReturned,
    ObjectDoesNotExist,
    RemoteAPIError,
    RemoteAuthenticationError,
    RemoteConflict,
    RemoteConnectionError,
    RemoteModelException,
    RemoteNotFound,
    RemotePermissionDenied,
    RemoteRateLimited,
    RemoteServerError,
    RemoteTimeout,
    RemoteUnavailable,
    RemoteValidationError,
    SecurityError,
    exception_for_status,
)

ALL_EXCEPTIONS = [
    ObjectDoesNotExist, MultipleObjectsReturned, SecurityError,
    RemoteAPIError, RemoteValidationError, RemoteAuthenticationError,
    RemotePermissionDenied, RemoteNotFound, RemoteConflict, RemoteRateLimited,
    RemoteServerError, RemoteUnavailable,
    RemoteConnectionError, RemoteTimeout,
]


class TestHierarchy:
    @pytest.mark.parametrize('error_class', ALL_EXCEPTIONS)
    def test_everything_is_catchable_as_the_base(self, error_class):
        assert issubclass(error_class, RemoteModelException)

    @pytest.mark.parametrize('error_class', [
        RemoteValidationError, RemoteAuthenticationError,
        RemotePermissionDenied, RemoteNotFound, RemoteConflict,
        RemoteRateLimited, RemoteServerError, RemoteUnavailable,
    ])
    def test_answered_errors_stay_catchable_as_remote_api_error(self, error_class):
        # Existing `except RemoteAPIError` handlers must keep working.
        assert issubclass(error_class, RemoteAPIError)

    def test_timeout_stays_catchable_as_a_connection_error(self):
        assert issubclass(RemoteTimeout, RemoteConnectionError)

    def test_unavailable_is_a_kind_of_server_error(self):
        # So `except RemoteServerError` covers "the service is broken" whether
        # it answered 500 or 503.
        assert issubclass(RemoteUnavailable, RemoteServerError)

    def test_the_two_families_do_not_overlap(self):
        # The distinction that matters: did the request definitely arrive?
        assert not issubclass(RemoteAPIError, RemoteConnectionError)
        assert not issubclass(RemoteConnectionError, RemoteAPIError)

    def test_a_query_miss_is_not_an_api_error(self):
        # `get()` matching nothing is a normal outcome, not a protocol failure.
        assert not issubclass(ObjectDoesNotExist, RemoteAPIError)
        assert not issubclass(ObjectDoesNotExist, RemoteConnectionError)


class TestStatusMapping:
    @pytest.mark.parametrize('status,expected', [
        (400, RemoteValidationError),
        (422, RemoteValidationError),
        (401, RemoteAuthenticationError),
        (403, RemotePermissionDenied),
        (404, RemoteNotFound),
        (409, RemoteConflict),
        (429, RemoteRateLimited),
        (500, RemoteServerError),
        (502, RemoteUnavailable),
        (503, RemoteUnavailable),
        (504, RemoteUnavailable),
    ])
    def test_known_statuses_map_to_their_type(self, status, expected):
        assert exception_for_status(status) is expected

    @pytest.mark.parametrize('status', [507, 508, 599])
    def test_an_unlisted_5xx_is_still_a_server_error(self, status):
        assert exception_for_status(status) is RemoteServerError

    @pytest.mark.parametrize('status', [402, 405, 418, 451, None])
    def test_anything_else_falls_back_to_the_generic_type(self, status):
        assert exception_for_status(status) is RemoteAPIError


class TestValidationErrorDetail:
    """A Django developer expects per-field detail, not a string to grep."""

    def test_error_dict_exposes_fields(self):
        error = RemoteValidationError(
            'bad request', status_code=400,
            response_data={'price': ['Must be positive.'],
                           'name': ['This field is required.']},
        )

        assert error.error_dict == {
            'price': ['Must be positive.'],
            'name': ['This field is required.'],
        }

    def test_a_bare_string_value_is_wrapped_in_a_list(self):
        error = RemoteValidationError(
            'bad', status_code=400, response_data={'price': 'Must be positive.'})

        assert error.error_dict == {'price': ['Must be positive.']}

    def test_messages_flattens_every_field(self):
        error = RemoteValidationError(
            'bad', status_code=400,
            response_data={'price': ['Too low.', 'Not a number.'],
                           'name': ['Required.']},
        )

        assert sorted(error.messages) == [
            'Not a number.', 'Required.', 'Too low.']

    def test_a_list_body_becomes_messages(self):
        # DRF's non_field_errors arrive as a bare list.
        error = RemoteValidationError(
            'bad', status_code=400, response_data=['Something is wrong.'])

        assert error.messages == ['Something is wrong.']

    def test_a_plain_string_body_becomes_one_message(self):
        error = RemoteValidationError(
            'bad', status_code=400, response_data='Bad Request')

        assert error.messages == ['Bad Request']

    def test_an_unparseable_body_yields_an_empty_dict_not_a_crash(self):
        error = RemoteValidationError('bad', status_code=400, response_data=None)

        assert error.error_dict == {}
        assert error.messages == []


class TestRateLimited:
    def test_retry_after_is_carried(self):
        error = RemoteRateLimited('slow down', status_code=429, retry_after=30.0)

        assert error.retry_after == 30.0

    def test_retry_after_defaults_to_none(self):
        assert RemoteRateLimited('slow down', status_code=429).retry_after is None

    def test_it_is_still_a_normal_api_error(self):
        error = RemoteRateLimited('slow down', status_code=429,
                                  response_data={'detail': 'Throttled.'})

        assert error.status_code == 429
        assert error.response_data == {'detail': 'Throttled.'}


class TestAttributes:
    def test_status_code_and_body_are_kept(self):
        error = RemoteNotFound('gone', status_code=404,
                               response_data={'detail': 'Not found.'})

        assert error.status_code == 404
        assert error.response_data == {'detail': 'Not found.'}

    def test_the_message_is_the_str(self):
        assert str(RemoteNotFound('gone', status_code=404)) == 'gone'
