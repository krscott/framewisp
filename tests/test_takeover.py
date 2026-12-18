"""Boundaries use the specified durations, not the module's constants."""

import json
import math
from dataclasses import asdict
from threading import Event, Thread

import pytest

from framewisp.activity import QUIET, ActivityReporter, Report, ReportSample
from framewisp.physical_input import InputSample, Unavailable
from framewisp.takeover import (
    ActionGate,
    ActionState,
    Blocked,
    Enabled,
    Paused,
    Suspended,
    observe,
    resume,
)

EPSILON = 0.01
# (active, held) samples that report physical input.
INPUT_SAMPLES = [(True, False), (False, True), (True, True)]


def interact(state: ActionState, now: float) -> ActionState:
    return observe(state, now, active=True, held=False)


def idle(state: ActionState, now: float) -> ActionState:
    return observe(state, now, active=False, held=False)


def take_over_and_release(state: ActionState, now: float) -> ActionState:
    """Take over at `now` and let the pause end."""
    state = idle(interact(state, now), now + 5)
    assert isinstance(state, Enabled)
    return state


def test_takeover_pauses_actions() -> None:
    # R-TAKEOVER-1
    assert idle(Enabled(), 1) == Enabled()
    for active, held in INPUT_SAMPLES:
        assert observe(Enabled(), 1, active=active, held=held) == Paused(
            since=1, idle_since=None if held else 1, earlier=()
        )


def test_pause_ends_after_idle_period() -> None:
    # R-TAKEOVER-2
    state = interact(interact(Enabled(), 0), 3)
    assert isinstance(idle(state, 8 - EPSILON), Paused)
    assert idle(state, 8) == Enabled((0,))


def test_pause_ends_without_an_idle_sample() -> None:
    # R-TAKEOVER-2, R-TAKEOVER-3
    state = interact(interact(Enabled(), 0), 3)
    assert interact(state, 8 - EPSILON) == Paused(
        since=0, idle_since=8 - EPSILON, earlier=()
    )
    assert interact(state, 8) == Paused(since=8, idle_since=8, earlier=(0,))


def test_hold_counts_as_input() -> None:
    # R-TAKEOVER-2, R-TAKEOVER-3
    state = observe(Enabled(), 0, active=True, held=True)
    for now in [5, 10, 15 - EPSILON]:
        state = observe(state, now, active=False, held=True)
        assert state == Paused(since=0, idle_since=None, earlier=())
    assert observe(state, 15, active=False, held=True) == Suspended()
    # The hold lasts until the sample that sees its release, even if inactive.
    state = observe(Enabled(), 0, active=True, held=True)
    for active in [True, False]:
        released = observe(state, 14, active=active, held=False)
        assert released == Paused(since=0, idle_since=14, earlier=())
        assert isinstance(idle(released, 19 - EPSILON), Paused)
        assert idle(released, 19) == Enabled((0,))


def test_sustained_input_suspends_actions() -> None:
    # R-TAKEOVER-3
    state = interact(Enabled(), 0)
    for now in range(1, 15):
        state = interact(state, now)
    assert isinstance(interact(state, 15 - EPSILON), Paused)
    for active, held in INPUT_SAMPLES:
        assert observe(state, 15, active=active, held=held) == Suspended()


def test_idle_period_restarts_sustained_input() -> None:
    # R-TAKEOVER-3
    state = take_over_and_release(Enabled(), 0)
    assert interact(state, 15) == Paused(since=15, idle_since=15, earlier=(0,))


def test_third_takeover_within_window_suspends_actions() -> None:
    # R-TAKEOVER-3
    state = take_over_and_release(Enabled(), 0)
    state = interact(interact(state, 20), 22)
    state = idle(state, 27)
    assert state == Enabled((0, 20))
    assert interact(state, 60 - EPSILON) == Suspended()
    assert interact(state, 60) == Paused(since=60, idle_since=60, earlier=(20,))


def test_input_during_pause_is_not_a_new_takeover() -> None:
    # R-TAKEOVER-3
    state = interact(Enabled(), 0)
    for now in [1, 2, 3]:
        state = idle(interact(state, now), now + 0.5)
    assert state == Paused(since=0, idle_since=3, earlier=())


def test_suspension_lasts_until_resume() -> None:
    # R-TAKEOVER-4
    state: ActionState = Suspended()
    for now in [0, 60, 600]:
        for active, held in [(False, False), *INPUT_SAMPLES]:
            state = observe(state, now, active=active, held=held)
            assert state == Suspended()
    assert resume(state) == Enabled()


def test_resume_ends_only_a_suspension() -> None:
    # R-TAKEOVER-4
    paused = interact(Enabled(), 0)
    assert resume(paused) == paused
    assert resume(Enabled((0,))) == Enabled((0,))


def test_resume_forgets_earlier_takeovers() -> None:
    # R-TAKEOVER-4
    state = take_over_and_release(Enabled(), 0)
    state = take_over_and_release(state, 10)
    state = interact(state, 20)
    assert state == Suspended()
    assert interact(resume(state), 21) == Paused(since=21, idle_since=21, earlier=())


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_pause_blocks_actions_admitted_before_it() -> None:
    # R-TAKEOVER-5, R-TAKEOVER-6
    clock = Clock()
    gate = ActionGate(clock)
    before = gate.admit()
    assert before() is None
    gate.observe(active=True, held=False)
    assert before() == Blocked("paused", 5.0)
    assert gate.admit()() == Blocked("paused", 5.0)
    clock.now += 2
    assert gate.admit()() == Blocked("paused", 3.0)
    clock.now += 3
    # The pause has ended, but nothing replays the earlier action.
    assert before() == Blocked("enabled", 0.0)
    assert gate.admit()() is None


def test_suspension_needs_no_physical_input_and_waits_for_resume() -> None:
    # R-TAKEOVER-4, R-TAKEOVER-5, R-TAKEOVER-6
    clock = Clock()
    gate = ActionGate(clock)
    before = gate.admit()
    gate.suspend()
    clock.now += 3600
    assert before() == gate.admit()() == Blocked("suspended", None)
    gate.resume()
    assert before() == Blocked("enabled", 0.0)
    assert gate.admit()() is None


def test_held_input_has_no_retry_time_and_can_suspend_without_samples() -> None:
    # R-TAKEOVER-2, R-TAKEOVER-3, R-TAKEOVER-6
    clock = Clock()
    gate = ActionGate(clock)
    gate.observe(active=True, held=True)
    clock.now += 10
    assert gate.admit()() == Blocked("paused", None)
    # A key still held when checked continues the takeover.
    clock.now += 5
    assert gate.admit()() == Blocked("suspended", None)


def test_resume_ends_a_suspension_reached_while_unobserved() -> None:
    # R-TAKEOVER-3, R-TAKEOVER-4
    clock = Clock()
    gate = ActionGate(clock)
    gate.observe(active=True, held=True)
    clock.now += 16
    gate.resume()
    gate.observe(active=True, held=False)
    assert gate.admit()() == Blocked("paused", 5.0)
    clock.now += 5
    assert gate.admit()() is None


def test_an_expired_pause_reports_enabled() -> None:
    assert Blocked.of(Paused(since=0, idle_since=0, earlier=()), 5) == Blocked(
        "enabled", 0.0
    )


def test_release_starts_the_retry_time() -> None:
    # R-TAKEOVER-6
    clock = Clock()
    gate = ActionGate(clock)
    gate.observe(active=True, held=True)
    clock.now += 1
    gate.observe(active=True, held=False)
    clock.now += 1.5
    assert gate.admit()() == Blocked("paused", 3.5)


@pytest.mark.parametrize(
    "blocked",
    [
        Blocked("enabled", 0.0),
        Blocked("paused", 2.5),
        Blocked("paused", None),
        Blocked("suspended", None),
        Blocked("resuming", None),
    ],
)
def test_blocked_round_trips(blocked: Blocked) -> None:
    assert Blocked.parse(json.loads(json.dumps(asdict(blocked)))) == blocked


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {"action_state": "enabled", "retry_after": None},
        {"action_state": "enabled", "retry_after": 1.0},
        {"action_state": "enabled", "retry_after": 0},
        {"action_state": "paused", "retry_after": 0.0},
        {"action_state": "paused", "retry_after": 10**400},
        {"action_state": "paused", "retry_after": math.nan},
        {"action_state": "suspended", "retry_after": 1.0},
        {"action_state": "resuming", "retry_after": 1.0},
        {"action_state": "paused", "retry_after": -1.0},
        {"action_state": "paused", "retry_after": 5.01},
        {"action_state": "paused", "retry_after": 1e308},
        {"action_state": "paused", "retry_after": True},
        {"action_state": "paused", "retry_after": math.inf},
        {"action_state": "paused", "retry_after": "1"},
        {"action_state": "stopped", "retry_after": None},
        {"action_state": "paused", "retry_after": None, "extra": 1},
        {"action_state": "paused"},
    ],
)
def test_invalid_blocked_reasons_are_rejected(raw: object) -> None:
    with pytest.raises(ValueError):
        Blocked.parse(raw)


@pytest.mark.parametrize(
    "blocked,expected",
    [
        (Blocked("enabled", 0.0), "enabled now"),
        (Blocked("paused", 2.5), "idle for 2.5 more seconds"),
        (Blocked("paused", 0.01), "idle for 0.1 more seconds"),
        (Blocked("paused", None), "5 seconds after the user stops"),
        (Blocked("suspended", None), "until the user resumes them"),
        (Blocked("resuming", None), "do not ask the user to resume them again"),
    ],
)
@pytest.mark.parametrize(
    "sent,outcome",
    [
        (False, "This click action was not sent."),
        (True, "This click action was cancelled; part of it may have reached"),
    ],
)
def test_refusals_advise_a_fresh_observation(
    blocked: Blocked, expected: str, sent: bool, outcome: str
) -> None:
    # R-TAKEOVER-6
    message = blocked.message("click", sent=sent)
    assert message.startswith(outcome)
    assert expected in message
    assert "take a new screenshot" in message


class Source:
    """Simulated physical input. A sample covers input since the previous
    read, at the time of the read, as `XorgPhysicalInput.read` does."""

    def __init__(self, clock: Clock, *, held: bool = False) -> None:
        self.clock = clock
        self.active = False
        self.held = held
        self.unavailable: str | None = None

    def input(self, *, held: bool | None = None) -> None:
        self.active = True
        self.held = self.held if held is None else held

    def read(self) -> InputSample | Unavailable:
        if self.unavailable is not None:
            return Unavailable(self.unavailable)
        active, self.active = self.active, False
        return InputSample(self.clock.now, active, self.held)


def enabled(clock: Clock, source: Source) -> ActionGate:
    """A gate whose share started a quiet second ago, as the attached runner
    starts it."""
    gate = ActionGate(clock)
    gate.start_observing(ActivityReporter(source))
    gate.resume()
    clock.now += QUIET
    assert gate.state() == "enabled"
    return gate


def test_actions_start_a_quiet_second_after_the_share_starts() -> None:
    # R-TAKEOVER-6, R-TAKEOVER-12
    clock = Clock()
    source = Source(clock)
    gate = ActionGate(clock)
    gate.start_observing(ActivityReporter(source))
    early = gate.admit()
    assert gate.state() == "suspended"
    gate.resume()
    assert gate.state() == "resuming"
    assert early() == gate.admit()() == Blocked("resuming", None)
    clock.now = 101 - EPSILON
    assert gate.state() == "resuming"
    clock.now = 101.0
    assert gate.state() == "enabled"
    # Nothing admitted before actions started runs.
    assert early() == Blocked("enabled", 0.0)
    assert gate.admit()() is None


@pytest.mark.parametrize("polled", [True, False])
def test_a_key_held_at_the_start_waits_for_its_release_and_a_quiet_second(
    polled: bool,
) -> None:
    # R-TAKEOVER-12
    clock = Clock()
    source = Source(clock, held=True)
    gate = ActionGate(clock)
    gate.start_observing(ActivityReporter(source))
    gate.resume()
    assert gate.state() == "resuming"
    clock.now = 102.125
    source.input(held=False)
    assert gate.state() == "resuming"
    if polled:
        # The release is reported on the grid that started with the hold.
        clock.now = 102.25
        assert gate.state() == "resuming"
        clock.now = 103.25 - EPSILON
        assert gate.state() == "resuming"
    # Unpolled, one decision applies the release's report and its quiet second.
    clock.now = 103.25
    check = gate.admit()
    assert check() is None
    # The next input takes over at once, before any later check passes.
    source.input()
    assert check() == Blocked("paused", 5.0)


def test_input_while_resuming_restarts_the_quiet_second() -> None:
    # R-TAKEOVER-12
    clock = Clock()
    source = Source(clock)
    gate = enabled(clock, source)
    gate.suspend()
    clock.now = 110.0
    gate.resume()
    # Continuing input never takes over and keeps actions from starting.
    for step in range(13):
        clock.now = 110.5 + step * 0.125
        source.input()
        assert gate.admit()() == Blocked("resuming", None)
    # The latest input, at 112, is reported on the grid at 112.25.
    clock.now = 113.25 - EPSILON
    assert gate.state() == "resuming"
    clock.now = 113.25
    check = gate.admit()
    assert check() is None
    source.input()
    assert check() == Blocked("paused", 5.0)


@pytest.mark.parametrize("read_at", [110.875, 111.0])
def test_input_read_after_a_resume_restarts_its_wait(read_at: float) -> None:
    # R-TAKEOVER-12
    clock = Clock()
    source = Source(clock)
    gate = enabled(clock, source)
    gate.suspend()
    clock.now = 110.0
    gate.resume()
    # The resume gesture, still queued when the resume took effect, is read
    # only now, up to the moment its quiet second would end.
    clock.now = read_at
    source.input()
    assert gate.state() == "resuming"
    clock.now = read_at + QUIET - EPSILON
    assert gate.state() == "resuming"
    clock.now = read_at + QUIET
    assert gate.state() == "enabled"


@pytest.mark.parametrize("polled", [True, False])
def test_a_report_pending_at_a_resume_delays_its_quiet_second(polled: bool) -> None:
    # R-TAKEOVER-12
    clock = Clock()
    source = Source(clock)
    gate = enabled(clock, source)
    gate.suspend()
    clock.now = 109.75
    source.input()
    assert gate.state() == "suspended"
    # Reported on the grid at 110, after the resume.
    clock.now = 109.875
    source.input()
    assert gate.state() == "suspended"
    clock.now = 109.9
    gate.resume()
    if polled:
        clock.now = 110.9
        assert gate.state() == "resuming"
        clock.now = 111.0 - EPSILON
        assert gate.state() == "resuming"
    # Unpolled, one decision applies the pending report and its quiet second.
    clock.now = 111.0
    assert gate.state() == "enabled"


@pytest.mark.parametrize("delay", [0.0, 0.125, 3.0])
def test_the_first_input_after_actions_start_takes_over_at_once(delay: float) -> None:
    # R-TAKEOVER-1, R-TAKEOVER-8, R-TAKEOVER-12
    clock = Clock()
    source = Source(clock)
    gate = enabled(clock, source)
    check = gate.admit()
    # Input at the moment actions started, read with no other decision
    # between, takes over when it is read.
    source.input()
    clock.now += delay
    assert check() == Blocked("paused", 5.0)
    assert gate.state() == "paused"


def test_suspend_cancels_a_resumption() -> None:
    # R-TAKEOVER-4, R-TAKEOVER-12
    clock = Clock()
    source = Source(clock)
    gate = enabled(clock, source)
    gate.suspend()
    clock.now = 110.0
    source.input(held=True)
    gate.resume()
    assert gate.state() == "resuming"
    gate.suspend()
    assert gate.state() == "suspended"
    clock.now = 110.125
    source.input(held=False)
    clock.now = 120.0
    assert gate.admit()() == Blocked("suspended", None)


def test_reports_apply_at_their_own_time() -> None:
    # R-TAKEOVER-2, R-TAKEOVER-8
    clock = Clock()
    source = Source(clock)
    gate = enabled(clock, source)
    start = clock.now
    check = gate.admit()
    assert check() is None
    # A check before the next input sees a takeover after a quiet second at once.
    source.input()
    assert check() == Blocked("paused", 5.0)
    clock.now = start + 0.5
    source.input()
    clock.now = start + 0.625
    assert gate.admit()() == Blocked("paused", 4.375)
    # Checked only later, the delayed report still continues the pause from
    # its own time, not from when the input occurred or was checked.
    clock.now = start + 5.625
    assert gate.admit()() == Blocked("paused", 0.125)
    clock.now = start + 5.75
    assert gate.admit()() is None


@pytest.mark.parametrize("start", ["suspended", "resuming", "enabled"])
def test_unavailable_source_suspends_actions_for_good(start: str) -> None:
    # R-TAKEOVER-10, R-TAKEOVER-13
    clock = Clock()
    source = Source(clock)
    if start == "enabled":
        gate = enabled(clock, source)
    else:
        gate = ActionGate(clock)
        gate.start_observing(ActivityReporter(source))
        if start == "resuming":
            gate.resume()
    assert gate.state() == start
    check = gate.admit()
    source.unavailable = "lost"
    assert check() == Blocked("suspended", None)
    assert gate.lost() == "lost"
    gate.resume()
    clock.now += 10
    assert gate.state() == "suspended"


class CoalescedInput:
    """Simulated activity reports that reach the gate already coalesced. A
    sample has the reports sent since the previous read."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.sent: list[Report] = []
        self.latest: Report | None = None
        self.unavailable: str | None = None
        # How long a read takes to return after its sample.
        self.stall = 0.0

    def report(self, at: float, *, held: bool) -> None:
        self.latest = Report(at, held)
        self.sent.append(self.latest)

    def read(self) -> ReportSample | Unavailable:
        if self.unavailable is not None:
            return Unavailable(self.unavailable)
        now, latest = self.clock.now, self.latest
        reports, self.sent = tuple(self.sent), []
        quiet = latest is None or not latest.held and now >= latest.at + 1
        self.clock.now += self.stall
        return ReportSample(now, reports, quiet)


def enabled_by_reports(clock: Clock, source: CoalescedInput) -> ActionGate:
    """A gate whose share started a quiet second ago."""
    gate = ActionGate(clock)
    gate.start_observing(source)
    assert gate.state() == "suspended"
    gate.resume()
    clock.now += 1
    assert gate.state() == "enabled"
    return gate


@pytest.mark.parametrize("together", [True, False])
@pytest.mark.parametrize("read_after", [0.0, 0.125])
def test_coalesced_reports_are_not_delayed_again(
    read_after: float, together: bool
) -> None:
    # R-TAKEOVER-2, R-TAKEOVER-8
    clock = Clock()
    source = CoalescedInput(clock)
    gate = enabled_by_reports(clock, source)
    start = clock.now
    source.report(start, held=True)
    if not together:
        assert gate.admit()() == Blocked("paused", None)
    # A release at 0.10 is reported at 0.25. Coalesced again, it would count
    # as held until 0.50.
    source.report(start + 0.25, held=False)
    clock.now = start + 0.25 + read_after
    assert gate.admit()() == Blocked("paused", 5.0 - read_after)
    clock.now = start + 5.25
    assert gate.admit()() is None


def test_every_report_in_a_sample_counts() -> None:
    # R-TAKEOVER-3
    clock = Clock()
    source = CoalescedInput(clock)
    gate = enabled_by_reports(clock, source)
    start = clock.now
    for after in (0, 10, 20):
        source.report(start + after, held=False)
    clock.now = start + 30
    assert gate.state() == "suspended"


def test_a_resume_waits_for_the_report_source_to_be_quiet() -> None:
    # R-TAKEOVER-12
    clock = Clock()
    source = CoalescedInput(clock)
    gate = enabled_by_reports(clock, source)
    gate.suspend()
    start = clock.now
    gate.resume()
    source.report(start + 0.25, held=False)
    for after in (0.25, 1.0, 1.25 - EPSILON):
        clock.now = start + after
        assert gate.admit()() == Blocked("resuming", None)
    clock.now = start + 1.25
    assert gate.admit()() is None
    # A quiet source does not shorten a later resume's own quiet second.
    gate.suspend()
    gate.resume()
    clock.now = start + 2.25 - EPSILON
    assert gate.state() == "resuming"
    clock.now = start + 2.25
    assert gate.state() == "enabled"


@pytest.mark.parametrize("start", ["suspended", "resuming", "enabled", "paused"])
def test_losing_the_report_source_suspends_actions_for_good(start: str) -> None:
    # R-TAKEOVER-10, R-TAKEOVER-13
    clock = Clock()
    source = CoalescedInput(clock)
    if start in ("enabled", "paused"):
        gate = enabled_by_reports(clock, source)
        if start == "paused":
            source.report(clock.now, held=False)
    else:
        gate = ActionGate(clock)
        gate.start_observing(source)
        if start == "resuming":
            gate.resume()
    assert gate.state() == start
    check = gate.admit()
    source.unavailable = "lost"
    assert check() == Blocked("suspended", None)
    assert gate.lost() == "lost"
    # A source that recovers is not trusted again.
    source.unavailable = None
    gate.resume()
    clock.now += 10
    assert gate.state() == "suspended"


def test_decisions_use_the_report_samples_time() -> None:
    # R-TAKEOVER-2
    clock = Clock()
    source = CoalescedInput(clock)
    gate = enabled_by_reports(clock, source)
    start = clock.now
    source.report(start, held=False)
    assert gate.state() == "paused"
    # The pause would have ended by the time this read returns, but a report
    # may have come due after its sample.
    clock.now, source.stall = start + 1, 4.0
    assert gate.state() == "paused"
    assert clock.now == start + 5
    assert gate.state() == "enabled"


def test_observing_blocks_actions_admitted_before_it() -> None:
    # R-TAKEOVER-12: a client can connect while the user approves the share.
    clock = Clock()
    gate = ActionGate(clock)
    early = gate.admit()
    gate.start_observing(ActivityReporter(Source(clock)))
    gate.resume()
    clock.now += QUIET
    assert gate.state() == "enabled"
    assert early() == Blocked("enabled", 0.0)


def test_stopping_observation_waits_for_a_read_and_ends_reading() -> None:
    clock = Clock()
    reading, finish = Event(), Event()

    class Slow(Source):
        reads = 0

        def read(self) -> InputSample | Unavailable:
            self.reads += 1
            if self.reads > 1:
                reading.set()
                assert finish.wait(5)
            return super().read()

    source = Slow(clock)
    gate = ActionGate(clock)
    gate.start_observing(ActivityReporter(source))
    gate.resume()
    checking = Thread(target=gate.state, daemon=True)
    stopping = Thread(target=gate.stop_observing, daemon=True)
    checking.start()
    assert reading.wait(5)
    stopping.start()
    stopping.join(timeout=0.1)
    assert stopping.is_alive()
    finish.set()
    stopping.join(timeout=5)
    assert not stopping.is_alive()
    gate.resume()
    assert gate.state() == "suspended"
    assert source.reads == 2
