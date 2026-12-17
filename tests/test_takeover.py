from framewisp.takeover import (
    PAUSE_IDLE,
    SUSTAINED_INPUT,
    TAKEOVER_WINDOW,
    Enabled,
    Paused,
    Suspended,
    TakeoverPolicy,
)

EPSILON = 0.01


def interact(policy: TakeoverPolicy, now: float) -> TakeoverPolicy:
    return policy.observe(now, active=True, held=False)


def idle(policy: TakeoverPolicy, now: float) -> TakeoverPolicy:
    return policy.observe(now, active=False, held=False)


def take_over_and_release(policy: TakeoverPolicy, now: float) -> TakeoverPolicy:
    """Take over at `now` and let the pause end."""
    policy = idle(interact(policy, now), now + PAUSE_IDLE)
    assert policy.state == Enabled()
    return policy


def test_takeover_pauses_actions() -> None:
    # R-TAKEOVER-1
    policy = TakeoverPolicy()
    assert policy.actions_enabled
    assert idle(policy, 1).actions_enabled
    for active, held in [(True, False), (False, True), (True, True)]:
        paused = policy.observe(1, active=active, held=held)
        assert paused.state == Paused(since=1, last_input=1)
        assert not paused.actions_enabled


def test_pause_ends_after_idle_period() -> None:
    # R-TAKEOVER-2
    policy = interact(TakeoverPolicy(), 0)
    policy = interact(policy, 3)
    assert idle(policy, 3 + PAUSE_IDLE - EPSILON).state == Paused(since=0, last_input=3)
    assert idle(policy, 3 + PAUSE_IDLE).actions_enabled


def test_pause_never_ends_while_held() -> None:
    # R-TAKEOVER-2
    policy = TakeoverPolicy().observe(0, active=True, held=True)
    for now in [PAUSE_IDLE, 2 * PAUSE_IDLE, SUSTAINED_INPUT - EPSILON]:
        policy = policy.observe(now, active=False, held=True)
        assert policy.state == Paused(since=0, last_input=now)
    # The release is input, so the pause lasts PAUSE_IDLE beyond it.
    policy = policy.observe(SUSTAINED_INPUT - EPSILON, active=True, held=False)
    assert not idle(policy, SUSTAINED_INPUT + PAUSE_IDLE - 2 * EPSILON).actions_enabled
    assert idle(policy, SUSTAINED_INPUT + PAUSE_IDLE).actions_enabled


def test_sustained_input_suspends_actions() -> None:
    # R-TAKEOVER-3
    policy = interact(TakeoverPolicy(), 0)
    for now in range(1, int(SUSTAINED_INPUT)):
        policy = interact(policy, now)
    assert interact(policy, SUSTAINED_INPUT - EPSILON).state == Paused(
        since=0, last_input=SUSTAINED_INPUT - EPSILON
    )
    assert interact(policy, SUSTAINED_INPUT).state == Suspended()
    assert policy.observe(SUSTAINED_INPUT, active=False, held=True).state == Suspended()


def test_idle_period_restarts_sustained_input() -> None:
    # R-TAKEOVER-3
    policy = take_over_and_release(TakeoverPolicy(), 0)
    policy = interact(policy, SUSTAINED_INPUT)
    assert policy.state == Paused(since=SUSTAINED_INPUT, last_input=SUSTAINED_INPUT)


def test_third_takeover_within_window_suspends_actions() -> None:
    # R-TAKEOVER-3
    policy = take_over_and_release(TakeoverPolicy(), 0)
    policy = take_over_and_release(policy, 20)
    assert interact(policy, TAKEOVER_WINDOW - EPSILON).state == Suspended()
    third = interact(policy, TAKEOVER_WINDOW)
    assert third.state == Paused(since=TAKEOVER_WINDOW, last_input=TAKEOVER_WINDOW)
    assert third.takeovers == (20, TAKEOVER_WINDOW)


def test_input_during_pause_is_not_a_new_takeover() -> None:
    # R-TAKEOVER-3
    policy = interact(TakeoverPolicy(), 0)
    for now in [1, 2, 3]:
        policy = idle(interact(policy, now), now + 0.5)
    assert policy.takeovers == (0,)
    assert policy.state == Paused(since=0, last_input=3)


def test_suspension_lasts_until_resume() -> None:
    # R-TAKEOVER-4
    policy = TakeoverPolicy().suspend()
    assert policy.state == Suspended()
    for now in [0, TAKEOVER_WINDOW, 10 * TAKEOVER_WINDOW]:
        policy = idle(policy, now)
        assert policy.state == Suspended()
    assert policy.resume().actions_enabled


def test_suspend_from_any_state() -> None:
    # R-TAKEOVER-4
    paused = interact(TakeoverPolicy(), 0)
    for policy in [TakeoverPolicy(), paused, paused.suspend()]:
        assert policy.suspend().state == Suspended()


def test_resume_forgets_earlier_takeovers() -> None:
    # R-TAKEOVER-4
    policy = take_over_and_release(TakeoverPolicy(), 0)
    policy = take_over_and_release(policy, 10)
    policy = interact(policy, 20)
    assert policy.state == Suspended()
    policy = policy.resume()
    assert policy == TakeoverPolicy()
    assert interact(policy, 21).state == Paused(since=21, last_input=21)
