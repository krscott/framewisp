"""Activity reports, alone and as input to the takeover policy.

Fixed boundary cases use the specified durations, not the modules' constants.
Times in the random and policy tests are multiples of 1/64 s so that sums stay
exact and boundaries are not blurred by rounding.
"""

import random
from collections.abc import Iterator
from dataclasses import dataclass, fields

from framewisp.activity import (
    INTERVAL,
    QUIET,
    ActivityState,
    Busy,
    Quiet,
    Report,
    advance,
    record,
)
from framewisp.takeover import (
    PAUSE_IDLE,
    ActionState,
    Enabled,
    Paused,
    Suspended,
    observe,
    resume,
)

TICK = 1 / 64
# A physical input: its time and whether a key or button is down after it.
Input = tuple[float, bool]


def report_all(inputs: list[Input], end: float) -> list[Report]:
    """Record `inputs` and advance to `end`."""
    state: ActivityState = Quiet()
    reports: list[Report] = []
    for now, held in inputs:
        state, sent = record(state, now, held=held)
        reports.extend(sent)
    flush(state, end, reports)
    return reports


def flush(state: ActivityState, now: float, reports: list[Report]) -> ActivityState:
    """Advance to `now`, collecting the report that was due by then."""
    state, report = advance(state, now)
    if report is not None:
        reports.append(report)
    return state


def test_reports_carry_only_time_and_hold() -> None:
    # R-TAKEOVER-8
    assert [f.name for f in fields(Report)] == ["at", "held"]
    # Between reports, too, nothing more about past input is kept.
    assert [f.name for f in fields(Busy)] == ["reported", "held", "due"]


def test_first_input_after_quiet_is_reported_at_once() -> None:
    # R-TAKEOVER-8
    for held in [False, True]:
        state, reports = record(Quiet(), 3, held=held)
        assert reports == (Report(3, held),)
        assert state == Busy(reported=3, held=held, due=None)


def test_later_input_is_reported_on_the_grid() -> None:
    # R-TAKEOVER-8
    inputs = [(0.0, False), (0.0, False), (0.1, True), (0.2, False), (0.3, False)]
    inputs += [(0.9, False)]
    assert report_all(inputs, 2) == [
        Report(0, False),
        Report(0.25, False),
        Report(0.5, False),
        Report(1.0, False),
    ]


def test_quiet_follows_a_period_without_input() -> None:
    # R-TAKEOVER-8
    assert report_all([(0, False), (1 - TICK, False), (2, False)], 5) == [
        Report(0, False),
        Report(1, False),
        Report(2, False),
    ]
    # Quiet starts a second after the latest report, not the latest input.
    assert report_all([(0, False), (0.125, False), (1.125, False)], 5) == [
        Report(0, False),
        Report(0.25, False),
        Report(1.25, False),
    ]
    state, _ = record(Quiet(), 0, held=False)
    assert advance(state, 1 - TICK) == (state, None)
    assert advance(state, 1) == (Quiet(), None)
    assert record(state, 1, held=False)[1] == (Report(1, False),)


def test_input_on_a_grid_point_starts_the_next_interval() -> None:
    # R-TAKEOVER-8
    for pending in [[], [(0.125, False)]]:
        inputs = [(0.0, False), *pending, (0.25, True), (0.25, False)]
        assert report_all(inputs, 2)[-1:] == [Report(0.5, False)]
        assert Report(0.25, True) not in report_all(inputs, 2)


def test_hold_keeps_reports_on_the_grid() -> None:
    # R-TAKEOVER-8
    state, _ = record(Quiet(), 0, held=True)
    state, report = advance(state, 60)
    assert (state, report) == (Busy(reported=0, held=True, due=None), None)
    state, sent = record(state, 60.1, held=False)
    assert sent == ()
    assert state == Busy(reported=0, held=False, due=60.25)
    state, report = advance(state, 60.25)
    assert report == Report(60.25, False)
    assert isinstance(advance(state, 61.25 - TICK)[0], Busy)
    assert advance(state, 61.25)[0] == Quiet()


def test_late_advance_sends_the_due_report_first() -> None:
    state, _ = record(Quiet(), 0, held=False)
    state, _ = record(state, 0.1, held=True)
    state, sent = record(state, 0.3, held=False)
    assert sent == (Report(0.25, True),)
    state, sent = record(Busy(reported=0, held=False, due=0.25), 2, held=False)
    assert sent == (Report(0.25, False), Report(2, False))


def random_inputs(rng: random.Random, *, count: int) -> list[Input]:
    """Bursts of input with gaps near the policy's and the reports' boundaries."""
    inputs: list[Input] = []
    now = 0.0
    held = False
    while len(inputs) < count:
        gap = rng.choice(
            [
                INTERVAL,
                QUIET,
                PAUSE_IDLE,
                PAUSE_IDLE,
                rng.uniform(0, 8),
                rng.uniform(0, 60),
            ]
        )
        now += max(TICK, round((gap + rng.uniform(-0.3, 0.3)) / TICK) * TICK)
        for _ in range(rng.randint(1, 12)):
            if rng.random() < 0.2:
                held = not held
            inputs.append((now, held))
            now += rng.randint(0, 24) * TICK
    return inputs


def report_times(inputs: list[Input]) -> list[float]:
    """Return when each of `inputs` is reported."""
    state: ActivityState = Quiet()
    times: list[float] = []
    for now, held in inputs:
        state, _ = record(state, now, held=held)
        assert isinstance(state, Busy)
        times.append(now if state.due is None else state.due)
    return times


def test_reports_follow_input_within_an_interval() -> None:
    # R-TAKEOVER-8
    # Times far from 0 or off the 1/64 grid are rounded as monotonic times are.
    for base in [0.0, 0.3, 123456.789]:
        slack = abs(base) * 1e-12
        for seed in range(200):
            inputs = [
                (base + now, held)
                for now, held in random_inputs(random.Random(seed), count=60)
            ]
            reports = report_all(inputs, inputs[-1][0] + 2 * QUIET)
            for earlier, later in zip(reports, reports[1:]):
                assert later.at - earlier.at >= INTERVAL - slack
            times = report_times(inputs)
            assert sorted(set(times)) == [r.at for r in reports]
            for (now, _), at in zip(inputs, times):
                # A report is at its input or later, by at most INTERVAL.
                assert now <= at <= now + INTERVAL + slack
            assert reports[-1].held == inputs[-1][1]


def test_reports_do_not_depend_on_when_inputs_within_an_interval_occurred() -> None:
    # R-TAKEOVER-8
    for seed in range(200):
        inputs = random_inputs(random.Random(seed), count=60)
        end = inputs[-1][0] + 2 * QUIET
        reports = report_all(inputs, end)
        times = report_times(inputs)
        # Move each input not reported at once to the start or the end of its
        # interval, which keeps the inputs in order.
        for offset in [INTERVAL, TICK]:
            moved = [
                (now if at == now else at - offset, held)
                for (now, held), at in zip(inputs, times)
            ]
            assert moved != inputs
            assert report_all(moved, end) == reports


@dataclass
class Step:
    now: float
    # The action states before and after `now` from exact input and from reports.
    exact_before: ActionState
    exact: ActionState
    reported_before: ActionState
    reported: ActionState
    activity: ActivityState


def replay(inputs: list[Input], end: float) -> Iterator[Step]:
    """Apply `inputs` to the policy directly and through activity reports.

    Yields at each input and every TICK, after an idle sample of each policy.
    The user resumes a suspended policy after PAUSE_IDLE without input, so
    that later input is tested too. No input from before a resume is then
    reported after it.
    """
    exact: ActionState = Enabled()
    exact_held = False
    reported: ActionState = Enabled()
    reported_held = False
    reported_at = 0.0
    activity: ActivityState = Quiet()
    grid = (k * TICK for k in range(int(end / TICK) + 1))
    times = sorted({*(now for now, _ in inputs), *grid})
    pending = iter(inputs)
    upcoming = next(pending, None)
    for now in times:
        exact_before, reported_before = exact, reported
        reports: list[Report] = []
        activity = flush(activity, now, reports)
        while upcoming is not None and upcoming[0] == now:
            exact_held = upcoming[1]
            exact = observe(exact, now, active=True, held=exact_held)
            activity, sent = record(activity, now, held=exact_held)
            reports.extend(sent)
            upcoming = next(pending, None)
        for report in reports:
            reported_held, reported_at = report.held, report.at
            reported = observe(reported, report.at, active=True, held=report.held)
        exact = observe(exact, now, active=False, held=exact_held)
        reported = observe(reported, now, active=False, held=reported_held)
        if not reported_held and now - reported_at >= PAUSE_IDLE:
            exact, reported = resume(exact), resume(reported)
        yield Step(now, exact_before, exact, reported_before, reported, activity)


def test_reports_never_end_a_pause_early() -> None:
    # R-TAKEOVER-2, R-TAKEOVER-8
    for seed in range(100):
        inputs = random_inputs(random.Random(seed), count=40)
        last = None
        held = False
        position = 0
        for step in replay(inputs, inputs[-1][0] + 2 * PAUSE_IDLE):
            while position < len(inputs) and inputs[position][0] <= step.now:
                last, held = inputs[position]
                position += 1
            if isinstance(step.reported, Enabled):
                assert not held
                assert last is None or step.now - last >= PAUSE_IDLE
                # Input while actions are enabled is reported at once.
                assert step.activity == Quiet()


def test_reports_add_no_takeovers() -> None:
    # R-TAKEOVER-1, R-TAKEOVER-3, R-TAKEOVER-8
    for seed in range(100):
        inputs = random_inputs(random.Random(seed), count=40)
        for step in replay(inputs, inputs[-1][0] + 2 * PAUSE_IDLE):
            if took_over(step.reported_before, step.reported, step.now):
                # A takeover through reports happens when the input does, and
                # is a takeover of exact input too, unless that is suspended.
                assert isinstance(step.exact, Suspended) or took_over(
                    step.exact_before, step.exact, step.now
                )


def took_over(before: ActionState, after: ActionState, now: float) -> bool:
    """Whether input at `now` started a pause or, with no pause left, suspended."""
    if isinstance(after, Paused):
        return after.since == now
    if isinstance(after, Suspended) and isinstance(before, Paused):
        return before.idle_since is not None and now - before.idle_since >= 5
    return isinstance(after, Suspended) and isinstance(before, Enabled)


def final(inputs: list[Input], end: float) -> tuple[ActionState, ActionState]:
    """Return the action states at `end` from exact input and from reports."""
    *_, step = replay(inputs, end)
    return step.exact, step.reported


def test_reports_make_a_pause_last_up_to_an_interval_longer() -> None:
    # R-TAKEOVER-2, R-TAKEOVER-8
    inputs = [(0.0, False), (0.125, False)]
    assert final(inputs, 5.125) == (
        Enabled((0,)),
        Paused(since=0, idle_since=0.25, earlier=()),
    )
    assert isinstance(final(inputs, 5.25 - TICK)[1], Paused)
    assert final(inputs, 5.25)[1] == Enabled((0,))
    # Input in that time continues the pause instead of taking over again.
    inputs.append((5.1875, False))
    assert final(inputs, 5.25) == (
        Paused(since=5.1875, idle_since=5.1875, earlier=(0,)),
        Paused(since=0, idle_since=5.1875, earlier=()),
    )


def test_reports_can_merge_a_third_takeover_into_a_pause() -> None:
    # R-TAKEOVER-3, R-TAKEOVER-8
    inputs = [(0.0, False), (0.125, False), (5.1875, False), (20.0, False)]
    assert final(inputs, 20) == (
        Suspended(),
        Paused(since=20, idle_since=20, earlier=(0,)),
    )


def test_hold_suspends_after_sustained_input_with_or_without_reports() -> None:
    # R-TAKEOVER-3, R-TAKEOVER-8
    inputs = [(0.0, True)]
    assert final(inputs, 15 - TICK) == (
        Paused(since=0, idle_since=None, earlier=()),
        Paused(since=0, idle_since=None, earlier=()),
    )
    assert final(inputs, 15) == (Suspended(), Suspended())


def test_input_an_interval_before_the_sustained_limit_can_suspend() -> None:
    # R-TAKEOVER-3, R-TAKEOVER-8
    inputs = [(k * 0.125, False) for k in range(int(14.625 / 0.125) + 1)]
    exact, reported = final(inputs, 15)
    assert exact == Paused(since=0, idle_since=14.625, earlier=())
    assert reported == Paused(since=0, idle_since=14.75, earlier=())
    inputs.append((14.75, False))
    exact, reported = final(inputs, 15)
    assert exact == Paused(since=0, idle_since=14.75, earlier=())
    assert reported == Suspended()


def test_takeover_as_a_pause_ends_counts_toward_the_limit() -> None:
    # R-TAKEOVER-3, R-TAKEOVER-8
    inputs = [(0.0, False), (20.0, False), (22.0, False), (27.0, False)]
    *_, step = replay(inputs, 27)
    for before, after in [
        (step.exact_before, step.exact),
        (step.reported_before, step.reported),
    ]:
        assert before == Paused(since=20, idle_since=22, earlier=(0,))
        assert after == Suspended()
        assert took_over(before, after, 27)


def test_third_takeover_boundary_is_exact() -> None:
    # R-TAKEOVER-3, R-TAKEOVER-8
    takeovers = [(0.0, False), (0.125, False), (20.0, False), (22.125, False)]
    for third, expected in [
        (60 - TICK, Suspended()),
        (60.0, Paused(since=60, idle_since=60, earlier=(20,))),
    ]:
        inputs = [*takeovers, (third, False)]
        assert final(inputs, third) == (expected, expected)
