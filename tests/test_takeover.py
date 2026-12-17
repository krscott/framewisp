"""Boundaries use the specified durations, not the module's constants."""

import json
import math
from dataclasses import asdict

import pytest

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
        (Blocked("enabled", 0.0), "enabled again"),
        (Blocked("paused", 2.5), "idle for 2.5 more seconds"),
        (Blocked("paused", 0.01), "idle for 0.1 more seconds"),
        (Blocked("paused", None), "5 seconds after the user stops"),
        (Blocked("suspended", None), "until the user resumes them"),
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


def started(clock: Clock, source: Source) -> ActionGate:
    """A gate whose share has started, as the attached runner starts it."""
    gate = ActionGate(clock, source)
    gate.resume()
    return gate


def test_actions_start_once_input_held_at_the_start_is_reported() -> None:
    # R-TAKEOVER-12
    clock = Clock()
    source = Source(clock, held=True)
    gate = ActionGate(clock, source)
    early = gate.admit()
    assert gate.state() == "suspended"
    gate.resume()
    assert gate.state() is None
    assert early() == Blocked("suspended", None)
    clock.now = 102.125
    source.input(held=False)
    # The release is reported on the grid that started with the hold.
    assert gate.state() is None
    clock.now = 102.25
    assert gate.state() == "enabled"
    # Nothing admitted before actions started runs.
    assert early() == Blocked("enabled", 0.0)
    before = gate.admit()
    assert before() is None
    # Input after actions start is a takeover once reported, within 250 ms.
    clock.now = 102.375
    source.input()
    assert before() is None
    clock.now = 102.5
    assert before() == Blocked("paused", 5.0)


def test_input_before_the_share_starts_is_not_a_takeover() -> None:
    # R-TAKEOVER-12
    clock = Clock()
    source = Source(clock)
    gate = ActionGate(clock, source)
    # A command before approval reads the source while nothing happens.
    assert gate.admit()() == Blocked("suspended", None)
    clock.now = 101.0
    # The click that approves the share.
    source.input(held=True)
    assert gate.state() == "suspended"
    clock.now = 101.125
    source.input(held=False)
    gate.resume()
    assert gate.state() is None
    clock.now = 101.25
    assert gate.state() == "enabled"


def test_resume_waits_for_its_own_input_to_be_reported() -> None:
    # R-TAKEOVER-4, R-TAKEOVER-12
    clock = Clock()
    source = Source(clock)
    gate = started(clock, source)
    assert gate.state() == "enabled"
    gate.suspend()
    clock.now = 110.0
    # Enter goes down after a quiet second and is reported at once, while
    # actions are suspended; its line resumes them while it is held.
    source.input(held=True)
    gate.resume()
    clock.now = 111.0
    assert gate.state() is None
    assert gate.admit()() == Blocked("suspended", None)
    source.input(held=False)
    assert gate.state() is None
    # Input before the release is reported continues the resume.
    clock.now = 111.125
    source.input()
    clock.now = 111.25 - EPSILON
    assert gate.state() is None
    clock.now = 111.25
    assert gate.state() == "enabled"
    check = gate.admit()
    clock.now = 111.375
    source.input()
    assert check() is None
    clock.now = 111.5
    assert check() == Blocked("paused", 5.0)


def test_suspend_cancels_a_pending_resume() -> None:
    # R-TAKEOVER-4
    clock = Clock()
    source = Source(clock)
    gate = started(clock, source)
    gate.suspend()
    clock.now = 110.0
    source.input(held=True)
    gate.resume()
    gate.suspend()
    clock.now = 110.125
    source.input(held=False)
    assert gate.state() == "suspended"
    # The release's report does not resume actions.
    clock.now = 110.25
    assert gate.state() == "suspended"


@pytest.mark.parametrize("polled_at_report", [True, False])
def test_input_just_after_a_resume_report_is_a_takeover(
    polled_at_report: bool,
) -> None:
    # R-TAKEOVER-12
    clock = Clock()
    source = Source(clock)
    gate = started(clock, source)
    gate.suspend()
    clock.now = 110.0
    source.input(held=True)
    gate.resume()
    clock.now = 110.125
    source.input(held=False)
    assert gate.state() is None
    if polled_at_report:
        clock.now = 110.25
        assert gate.state() == "enabled"
    # Input after the release's report, read only with it or after it.
    clock.now = 110.25 + EPSILON
    source.input()
    assert gate.state() == "enabled"
    clock.now = 110.5
    assert gate.state() == "paused"


def test_reports_apply_at_their_own_time() -> None:
    # R-TAKEOVER-2, R-TAKEOVER-8
    clock = Clock()
    source = Source(clock)
    gate = started(clock, source)
    check = gate.admit()
    assert check() is None
    # A check before the next input sees a takeover after a quiet second at once.
    source.input()
    assert check() == Blocked("paused", 5.0)
    clock.now = 100.5
    source.input()
    clock.now = 100.625
    assert gate.admit()() == Blocked("paused", 4.375)
    # Checked only later, the delayed report still continues the pause from
    # its own time, not from when the input occurred or was checked.
    clock.now = 105.625
    assert gate.admit()() == Blocked("paused", 0.125)
    clock.now = 105.75
    assert gate.admit()() is None


@pytest.mark.parametrize("start", [False, True])
def test_unavailable_source_suspends_actions_for_good(start: bool) -> None:
    # R-TAKEOVER-10, R-TAKEOVER-13
    clock = Clock()
    source = Source(clock)
    gate = started(clock, source) if start else ActionGate(clock, source)
    if start:
        assert gate.state() == "enabled"
    check = gate.admit()
    source.unavailable = "lost"
    assert check() == Blocked("suspended", None)
    assert gate.lost() == "lost"
    gate.resume()
    assert gate.state() == "suspended"
