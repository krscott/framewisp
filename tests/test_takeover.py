"""Boundaries use the specified durations, not the module's constants."""

from framewisp.takeover import ActionState, Enabled, Paused, Suspended, observe, resume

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
