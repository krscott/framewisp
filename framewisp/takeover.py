"""Decide whether an attached session may send actions while the user is active.

The policy sees only whether physical input occurred and whether any key or
button is held. Callers pass monotonic times in seconds.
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


@dataclass(frozen=True)
class Paused:
    """A takeover holds actions back until physical input stops."""

    since: float
    last_input: float


@dataclass(frozen=True)
class Suspended:
    """Actions wait for the user to resume them."""


ActionState = Enabled | Paused | Suspended


@dataclass(frozen=True)
class TakeoverPolicy:
    """The action state and the start times of recent takeovers."""

    state: ActionState = Enabled()
    # At most TAKEOVER_LIMIT - 1 times, oldest first.
    takeovers: tuple[float, ...] = ()

    @property
    def actions_enabled(self) -> bool:
        return isinstance(self.state, Enabled)

    def observe(self, now: float, *, active: bool, held: bool) -> "TakeoverPolicy":
        """Apply one sample of physical input.

        `active` says whether any physical input, including a release, occurred
        since the previous sample; `held` says whether a key or button is down.
        A pause ends at the first sample without either that comes PAUSE_IDLE
        seconds after the pause's last input.
        """
        state = self.state
        if not (active or held):
            if isinstance(state, Paused) and now - state.last_input >= PAUSE_IDLE:
                return TakeoverPolicy(Enabled(), self.takeovers)
            return self
        if isinstance(state, Enabled):
            recent = tuple(t for t in self.takeovers if now - t < TAKEOVER_WINDOW)
            if len(recent) + 1 >= TAKEOVER_LIMIT:
                return self.suspend()
            return TakeoverPolicy(Paused(since=now, last_input=now), (*recent, now))
        if isinstance(state, Paused):
            if now - state.since >= SUSTAINED_INPUT:
                return self.suspend()
            return TakeoverPolicy(Paused(since=state.since, last_input=now), self.takeovers)
        return self

    def suspend(self) -> "TakeoverPolicy":
        """Hold actions until the user resumes them."""
        return TakeoverPolicy(Suspended())

    def resume(self) -> "TakeoverPolicy":
        """Enable actions and forget earlier takeovers, as the user asked."""
        return TakeoverPolicy()
