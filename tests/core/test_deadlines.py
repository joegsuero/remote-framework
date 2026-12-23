"""Deadlines: the budget object, the nesting rule and the wire format.

Time is injected throughout, so nothing here sleeps.
"""
import pytest

from remote_framework.deadlines import (
    Deadline,
    DeadlineExceeded,
    clamp_timeout,
    compensating,
    current_deadline,
    deadline,
    parse_deadline_header,
    remaining_time,
    reset_deadline,
    set_deadline,
)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


def budget(seconds, clock):
    return Deadline.after(seconds, time_source=clock)


class TestTheBudget:
    def test_it_counts_down(self, clock):
        d = budget(5.0, clock)
        clock.advance(2.0)

        assert d.remaining() == pytest.approx(3.0)

    def test_it_goes_negative_once_spent(self, clock):
        d = budget(1.0, clock)
        clock.advance(1.5)

        assert d.remaining() == pytest.approx(-0.5)
        assert d.expired

    def test_a_fresh_budget_is_not_expired(self, clock):
        assert not budget(0.001, clock).expired

    def test_check_returns_what_is_left(self, clock):
        d = budget(4.0, clock)
        clock.advance(1.0)

        assert d.check() == pytest.approx(3.0)

    def test_check_refuses_once_spent(self, clock):
        d = budget(1.0, clock)
        clock.advance(1.25)

        with pytest.raises(DeadlineExceeded) as exc_info:
            d.check('GET /products/')

        assert 'GET /products/' in str(exc_info.value)
        assert exc_info.value.overrun == pytest.approx(0.25)
        assert exc_info.value.deadline is d

    def test_the_refusal_says_nothing_was_sent(self, clock):
        d = budget(0.0, clock)

        with pytest.raises(DeadlineExceeded, match='was not sent'):
            d.check()


class TestTheWireFormat:
    def test_it_travels_as_remaining_milliseconds(self, clock):
        # Relative, not absolute: two machines agreeing on the clock is an
        # assumption, and a wrong one fails silently.
        assert budget(2.5, clock).remaining_ms() == 2500

    def test_milliseconds_round_down(self, clock):
        d = budget(1.0009, clock)

        # Handing the callee a millisecond you no longer have is how a chain
        # of services each overruns by a hair.
        assert d.remaining_ms() == 1000

    def test_a_spent_budget_sends_zero_not_a_negative(self, clock):
        d = budget(1.0, clock)
        clock.advance(3.0)

        assert d.remaining_ms() == 0

    @pytest.mark.parametrize('header,expected', [
        ('2500', 2.5),
        (' 2500 ', 2.5),
        ('2500.5', 2.5005),
    ])
    def test_a_valid_header_becomes_a_budget(self, header, expected, clock):
        assert (parse_deadline_header(header, time_source=clock).remaining()
                == pytest.approx(expected))

    @pytest.mark.parametrize('header', [None, '', 'soon', 'PT2S', '2500ms',
                                        'nan', 'inf', '1e400'])
    def test_junk_degrades_to_no_deadline(self, header):
        # An upstream service sending a malformed header should not turn an
        # otherwise fine request into an error.
        assert parse_deadline_header(header) is None

    def test_an_already_spent_header_arrives_expired(self, clock):
        assert parse_deadline_header('-500', time_source=clock).expired


class TestTheContext:
    def test_there_is_no_deadline_by_default(self):
        assert current_deadline() is None
        assert remaining_time() is None

    def test_the_block_runs_under_the_budget(self, clock):
        with deadline(3.0, time_source=clock):
            assert current_deadline().remaining() == pytest.approx(3.0)

    def test_it_is_gone_afterwards(self, clock):
        with deadline(3.0, time_source=clock):
            pass

        assert current_deadline() is None

    def test_it_is_gone_after_an_exception(self, clock):
        with pytest.raises(ValueError), deadline(3.0, time_source=clock):
            raise ValueError('boom')

        assert current_deadline() is None

    def test_a_deadline_instance_can_be_passed_straight_in(self, clock):
        d = budget(7.0, clock)

        with deadline(d) as active:
            assert active is d

    def test_seconds_are_accepted_as_a_string(self, clock):
        with deadline('1.5', time_source=clock):
            assert current_deadline().remaining() == pytest.approx(1.5)


class TestNestingOnlyShrinks:
    def test_an_inner_block_cannot_extend_the_budget(self, clock):
        # This is what makes `with deadline(...)` safe to write inside a
        # library without knowing who called it.
        with deadline(5.0, time_source=clock):
            with deadline(30.0, time_source=clock):
                assert current_deadline().remaining() == pytest.approx(5.0)

    def test_an_inner_block_can_shrink_it(self, clock):
        with deadline(30.0, time_source=clock):
            with deadline(2.0, time_source=clock):
                assert current_deadline().remaining() == pytest.approx(2.0)

    def test_the_outer_budget_comes_back(self, clock):
        with deadline(30.0, time_source=clock):
            with deadline(2.0, time_source=clock):
                pass

            assert current_deadline().remaining() == pytest.approx(30.0)

    def test_the_outer_budget_keeps_counting_down(self, clock):
        with deadline(10.0, time_source=clock):
            clock.advance(4.0)
            with deadline(8.0, time_source=clock):
                # 6 seconds are left of the outer budget, so 8 is not on offer.
                assert current_deadline().remaining() == pytest.approx(6.0)

    def test_none_clears_the_budget_for_the_block(self, clock):
        # For the background job that deliberately outlives the request that
        # scheduled it.
        with deadline(5.0, time_source=clock):
            with deadline(None):
                assert current_deadline() is None

            assert current_deadline() is not None


class TestTheLowLevelApi:
    def test_set_and_reset_round_trip(self, clock):
        token = set_deadline(budget(3.0, clock))
        try:
            assert current_deadline().remaining() == pytest.approx(3.0)
        finally:
            reset_deadline(token)

        assert current_deadline() is None

    def test_set_keeps_the_tighter_budget(self, clock):
        outer = set_deadline(budget(2.0, clock))
        inner = set_deadline(budget(60.0, clock))
        try:
            assert current_deadline().remaining() == pytest.approx(2.0)
        finally:
            reset_deadline(inner)
            reset_deadline(outer)


class TestClampTimeout:
    def test_without_a_deadline_the_timeout_stands(self):
        assert clamp_timeout(30) == 30

    def test_the_deadline_wins_when_it_is_shorter(self, clock):
        with deadline(2.0, time_source=clock):
            assert clamp_timeout(30) == pytest.approx(2.0)

    def test_the_timeout_wins_when_it_is_shorter(self, clock):
        with deadline(60.0, time_source=clock):
            assert clamp_timeout(5) == 5

    def test_a_missing_timeout_falls_back_to_the_deadline(self, clock):
        with deadline(2.0, time_source=clock):
            assert clamp_timeout(None) == pytest.approx(2.0)

    def test_a_spent_budget_refuses_instead_of_clamping(self, clock):
        # Sending a request whose answer is already too late to use costs the
        # remote service real work for nothing.
        d = budget(1.0, clock)
        with deadline(d):
            clock.advance(2.0)

            with pytest.raises(DeadlineExceeded):
                clamp_timeout(30, 'GET /products/')


class TestCompensating:
    """The one scope allowed more time than its outer one."""

    def test_it_gives_an_undo_time_after_the_deadline_ran_out(self):
        clock = FakeClock()
        with deadline(1, time_source=clock):
            clock.advance(2)
            assert remaining_time() < 0
            with compensating(3) as budget:
                assert 2.9 < remaining_time() <= 3
                assert current_deadline() is budget
            assert remaining_time() < 0

    def test_it_is_bounded_even_with_no_deadline_outside(self):
        assert current_deadline() is None
        with compensating(2):
            assert 1.9 < remaining_time() <= 2
        assert current_deadline() is None

    def test_by_default_it_reads_the_setting(self):
        from django.test import override_settings
        with override_settings(REMOTE_MODEL_COMPENSATION_GRACE=0.25), compensating():
            assert 0 < remaining_time() <= 0.25

    def test_left_unset_it_is_five_seconds(self):
        with compensating():
            assert 4.9 < remaining_time() <= 5
