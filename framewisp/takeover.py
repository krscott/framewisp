"""Decide whether an attached session may send actions while the user is active.

The policy sees only whether physical input occurred and whether any key or
button is held. Callers pass monotonic times in seconds, observe each input,
including each release, when it happens, and observe a current sample before
acting on the resulting state.
"""

from dataclasses import dataclass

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

    # Start times of recent takeovers, oldest first, at most TAKEOVER_LIMIT - 1.
    takeovers: tuple[float, ...] = ()


@dataclass(frozen=True)
class Paused:
    """A takeover holds actions back until physical input stops."""

    since: float
    last_input: float
    # Whether a key or button was down at the last sample.
    held: bool
    # Start times of the takeovers before this one, oldest first.
    earlier: tuple[float, ...]


@dataclass(frozen=True)
class Suspended:
    """Actions wait for the user to resume them."""


ActionState = Enabled | Paused | Suspended


def observe(state: ActionState, now: float, *, active: bool, held: bool) -> ActionState:
    """Apply one sample of physical input.

    `active` says whether physical input, including a release, occurred at
    `now`; `held` says whether a key or button is down.
    """
    if isinstance(state, Paused):
        if state.held:
            # A hold counts as input until the sample that sees its release.
            active = True
        elif now - state.last_input >= PAUSE_IDLE:
            state = Enabled((*state.earlier, state.since))
    if not (active or held):
        return state
    if isinstance(state, Enabled):
        recent = tuple(t for t in state.takeovers if now - t < TAKEOVER_WINDOW)
        if len(recent) + 1 >= TAKEOVER_LIMIT:
            return Suspended()
        return Paused(since=now, last_input=now, held=held, earlier=recent)
    if isinstance(state, Paused):
        if now - state.since >= SUSTAINED_INPUT:
            return Suspended()
        return Paused(
            since=state.since, last_input=now, held=held, earlier=state.earlier
        )
    return state


def resume(state: ActionState) -> ActionState:
    """End a suspension at the user's request and forget earlier takeovers."""
    return Enabled() if isinstance(state, Suspended) else state
