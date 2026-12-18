"""Decide whether an attached session may send actions while the user is active.

The policy sees only whether physical input occurred and whether any key or
button is held. Callers pass monotonic times in seconds, in order, observe
either each input, including each release, when it happens, or each activity
report at its time, and observe a current sample before acting on the
resulting state. A report comes no earlier than the input it covers and, during
a pause, before that pause could end, so reports never end a pause early. They
can lengthen one, and input in the extra time continues the pause instead of
taking over again. `ActionGate` applies this policy for an attached session,
with its own clock and optionally a physical input source, and `Blocked`
reports why it refused an action.
"""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from typing import Any, Literal, cast

from framewisp.activity import QUIET, ActivityReporter, Report
from framewisp.physical_input import PhysicalInputSource, Unavailable

# Seconds without physical input that end a pause.
PAUSE_IDLE = 5.0
# Seconds of physical input after a takeover that suspend actions.
SUSTAINED_INPUT = 15.0
# The third takeover within this many seconds suspends actions.
TAKEOVER_WINDOW = 60.0
TAKEOVER_LIMIT = 3


@dataclass(frozen=True)
class Enabled:
    """Actions may run."""

    # Start times of earlier takeovers, oldest first, at most TAKEOVER_LIMIT - 1.
    # observe ignores those older than TAKEOVER_WINDOW.
    takeovers: tuple[float, ...] = ()


@dataclass(frozen=True)
class Paused:
    """A takeover holds actions back until physical input stops."""

    since: float
    # When physical input last stopped, or None while a key or button is held.
    idle_since: float | None
    # Start times of the takeovers before this one, oldest first.
    earlier: tuple[float, ...]


@dataclass(frozen=True)
class Suspended:
    """Actions wait for the user to resume them."""


@dataclass(frozen=True)
class Resuming:
    """The user resumed actions, which wait for physical input to stop.

    Physical input does not take over meanwhile. Only `ActionGate`, which sees
    the activity reports, enables them (see there).
    """

    # When the user resumed actions.
    since: float


ActionState = Enabled | Paused | Suspended | Resuming
ActionStateName = Literal["enabled", "paused", "suspended", "resuming"]


def observe(state: ActionState, now: float, *, active: bool, held: bool) -> ActionState:
    """Apply one sample of physical input.

    `active` says whether physical input, including a release, occurred at
    `now`; `held` says whether a key or button is down.
    """
    if isinstance(state, Paused):
        if state.idle_since is None:
            # A hold counts as input until the sample that sees its release.
            active = True
        elif now - state.idle_since >= PAUSE_IDLE:
            state = Enabled((*state.earlier, state.since))
    if not (active or held):
        return state
    if isinstance(state, Enabled):
        recent = tuple(t for t in state.takeovers if now - t < TAKEOVER_WINDOW)
        if len(recent) + 1 >= TAKEOVER_LIMIT:
            return Suspended()
        return Paused(since=now, idle_since=None if held else now, earlier=recent)
    if isinstance(state, Paused):
        if now - state.since >= SUSTAINED_INPUT:
            return Suspended()
        return Paused(
            since=state.since, idle_since=None if held else now, earlier=state.earlier
        )
    return state


def resume(state: ActionState) -> ActionState:
    """End a suspension at once at the user's request and forget earlier takeovers."""
    return Enabled() if isinstance(state, Suspended) else state


@dataclass(frozen=True)
class Blocked:
    """Why an attached session refused or cancelled an action, as of now."""

    action_state: ActionStateName
    # The earliest number of seconds after which a new action may run: 0 once
    # actions are enabled again, or None while a key or button is held, a
    # suspension waits for the user to resume, or a resume waits for physical
    # input to stop.
    retry_after: float | None

    def __post_init__(self) -> None:
        # `parse` builds this from a reply, so check runtime types too.
        state = cast(object, self.action_state)
        retry = cast(object, self.retry_after)
        if retry is None:
            valid = state in ("paused", "suspended", "resuming")
        else:
            # NaN fails every comparison.
            valid = isinstance(retry, float) and (
                (state == "enabled" and retry == 0.0)
                or (state == "paused" and 0 < retry <= PAUSE_IDLE)
            )
        if not valid:
            raise ValueError(f"Invalid blocked action: {state!r}, {retry!r}.")

    @staticmethod
    def of(state: ActionState, now: float) -> "Blocked":
        if isinstance(state, Enabled):
            return Blocked("enabled", 0.0)
        if isinstance(state, Suspended):
            return Blocked("suspended", None)
        if isinstance(state, Resuming):
            return Blocked("resuming", None)
        if state.idle_since is None:
            return Blocked("paused", None)
        remaining = PAUSE_IDLE - (now - state.idle_since)
        return (
            Blocked("paused", remaining) if remaining > 0 else Blocked("enabled", 0.0)
        )

    @staticmethod
    def parse(raw: object) -> "Blocked":
        if not isinstance(raw, dict) or raw.keys() != {"action_state", "retry_after"}:
            raise ValueError("blocked needs exactly action_state and retry_after.")
        return Blocked(**cast(dict[str, Any], raw))

    def message(self, command: str, *, sent: bool) -> str:
        """Explain the refusal of `command` without quoting its parameters."""
        outcome = (
            f"This {command} action was cancelled; part of it may have reached the desktop."
            if sent
            else f"This {command} action was not sent."
        )
        if self.action_state == "enabled":
            state = (
                "Actions were not enabled at some point since it was requested, "
                "and they are enabled now."
            )
        elif self.action_state == "suspended":
            state = "Actions are suspended until the user resumes them."
        elif self.action_state == "resuming":
            state = (
                "The user has resumed actions. They are enabled once the user "
                f"stops using the desktop for {QUIET:g} second; do not ask the "
                "user to resume them again."
            )
        elif self.retry_after is None:
            state = (
                "Actions are paused while the user uses the desktop. They resume "
                f"{PAUSE_IDLE:g} seconds after the user stops, unless continued use "
                "suspends them."
            )
        else:
            state = (
                "Actions are paused because the user used the desktop. They resume "
                # Round up, so a pause never claims to end in 0.0 seconds.
                f"if the user stays idle for {math.ceil(self.retry_after * 10) / 10:.1f} "
                "more seconds."
            )
        return (
            f"{outcome} {state} The desktop may have changed: take a new screenshot "
            "before choosing the next action, and do not repeat earlier actions "
            "without checking their effect."
        )


class ActionGate:
    """An attached session's action state, shared by the threads that use it.

    Once actions stop being enabled, every action admitted before then stays
    blocked, even after actions are enabled again.

    While it observes a physical input source, every decision first reads it and
    applies the activity reports due by then at their own times, so a check
    before each input sees all input reported by then. The source's samples must
    use `clock`'s time. Observing suspends actions, to be resumed once the share
    starts. A resume waits until QUIET seconds have passed since it and the
    reporter is quiet, as seen by a decision. Input that comes with the resume,
    such as its gesture, input still queued from before it, or input during the
    share's approval, therefore continues the wait instead of taking over. The
    next input is then reported at once, so it takes over before any later
    decision admits an action. A source that becomes unavailable suspends
    actions for good. Without a source, a resume enables actions at once.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = Lock()
        self._reporter: ActivityReporter | None = None
        self._state: ActionState = Enabled()
        # Whether the latest sample saw a key or button held. Checks sample
        # with it, as a held key counts as input until its release is seen.
        self._held = False
        # Counts changes from enabled to paused or suspended.
        self._blocks = 0
        # Why the physical input source is no longer read, if it is not.
        self._lost: str | None = None

    def start_observing(self, source: PhysicalInputSource) -> None:
        """Suspend actions, and read `source` from now on.

        Every action admitted before then stays blocked.
        """
        with self._lock:
            self._reporter = ActivityReporter(source)
            self._update(Suspended())

    def stop_observing(self) -> None:
        """Wait for a read in progress, so the source can be closed, and never
        read it again. Suspends actions for good if a source was observed."""
        with self._lock:
            if self._reporter is not None and self._lost is None:
                self._lost = "The desktop share has ended."
                self._update(Suspended())

    def _update(self, state: ActionState) -> None:
        if isinstance(self._state, Enabled) and not isinstance(state, Enabled):
            self._blocks += 1
        self._state = state

    def _observe(self, now: float, *, active: bool, held: bool) -> None:
        self._held = held
        self._update(observe(self._state, now, active=active, held=held))

    def _current(self) -> tuple[ActionState, float]:
        """Apply the reports due and the passage of time up to now."""
        reports: tuple[Report, ...] = ()
        reporter = self._reporter if self._lost is None else None
        if reporter is not None:
            read = reporter.read()
            if isinstance(read, Unavailable):
                self._lost, reporter = read.reason, None
                self._update(Suspended())
            else:
                reports = read
        # Read the clock after the source, so no report is due after `now`.
        now = self._clock()
        if reporter is not None and (late := reporter.advance(now)) is not None:
            reports = (*reports, late)
        for report in reports:
            self._observe(report.at, active=True, held=report.held)
        self._observe(now, active=False, held=self._held)
        state = self._state
        if (
            isinstance(state, Resuming)
            and reporter is not None
            and reporter.quiet
            and now >= state.since + QUIET
        ):
            self._update(Enabled())
        return self._state, now

    def observe(self, *, active: bool, held: bool) -> None:
        """Apply an activity report as a sample of physical input now."""
        with self._lock:
            self._observe(self._clock(), active=active, held=held)

    def state(self) -> ActionStateName:
        with self._lock:
            state, _ = self._current()
        if isinstance(state, Enabled):
            return "enabled"
        if isinstance(state, Paused):
            return "paused"
        return "resuming" if isinstance(state, Resuming) else "suspended"

    def lost(self) -> str | None:
        """Why the physical input source is no longer read, or None."""
        with self._lock:
            return self._lost

    def suspend(self) -> None:
        with self._lock:
            self._update(Suspended())

    def resume(self) -> None:
        with self._lock:
            # A hold may have become a suspension since the last sample.
            state, now = self._current()
            if isinstance(state, Suspended) and self._lost is None:
                self._update(resume(state) if self._reporter is None else Resuming(now))

    def admit(self) -> Callable[[], Blocked | None]:
        """Admit an action requested now.

        The returned check says why the action must not send more input, or
        None while it may.
        """
        with self._lock:
            state, _ = self._current()
            admitted = self._blocks if isinstance(state, Enabled) else None

        def check() -> Blocked | None:
            with self._lock:
                state, now = self._current()
                if admitted == self._blocks and isinstance(state, Enabled):
                    return None
                return Blocked.of(state, now)

        return check
