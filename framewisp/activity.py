"""Coalesce physical input into activity reports.

Callers pass each physical input, in order, as only its monotonic time in
seconds and whether any key or button is down after it, never which key, button
or device, nor where the pointer is. An activity report says only that physical
input occurred, no later than the report's time, and whether a key or button is
held.

The first input after a quiet period is reported at once, so a takeover after
one is not delayed. Later input is reported at most once per INTERVAL, on a
grid that starts at that first report, so reports do not reveal when each input
occurred. A report never precedes the input it covers and, during a pause,
comes before that pause could end (see QUIET), so reports fed to
`takeover.observe` never end a pause early. `ActivityReporter` applies these
rules to a physical input source's samples.
"""

import math
from dataclasses import dataclass

from framewisp.physical_input import PhysicalInputSource, Unavailable

# Seconds between reports while input continues.
INTERVAL = 0.25
# Seconds after the latest report without input or a hold that make the next
# input be reported at once. A multiple of INTERVAL, and below
# takeover.PAUSE_IDLE: a delayed report then comes before the pause it
# continues could end, and any input after a pause ends is reported at once.
QUIET = 1.0


@dataclass(frozen=True)
class Report:
    """Physical input occurred by `at`; `held` says whether a key or button is down."""

    at: float
    held: bool


@dataclass(frozen=True)
class Quiet:
    """The next physical input is reported at once."""


@dataclass(frozen=True)
class Busy:
    """Physical input is reported on the grid that starts at its first report."""

    # Time of the latest report, a point on the grid.
    reported: float
    # Whether a key or button is down as of the latest input.
    held: bool
    # When input since the latest report is reported, or None if there was none.
    due: float | None


ActivityState = Quiet | Busy


def advance(state: ActivityState, now: float) -> tuple[ActivityState, Report | None]:
    """Report input that is due by `now`. Call it at each `Busy.due`."""
    report = None
    if isinstance(state, Busy) and state.due is not None and now >= state.due:
        report = Report(state.due, state.held)
        state = Busy(reported=state.due, held=state.held, due=None)
    if (
        isinstance(state, Busy)
        and state.due is None
        and not state.held
        and now >= state.reported + QUIET
    ):
        state = Quiet()
    return state, report


def record(
    state: ActivityState, now: float, *, held: bool
) -> tuple[ActivityState, tuple[Report, ...]]:
    """Take one physical input at `now`.

    `held` says whether a key or button is down after it. Returns the reports
    to send now: a late report that was due by `now`, if any, and this
    input's report if it is reported at once.
    """
    state, late = advance(state, now)
    reports = () if late is None else (late,)
    if isinstance(state, Quiet):
        return Busy(reported=now, held=held, due=None), (*reports, Report(now, held))
    due = state.due if state.due is not None else _next_tick(state.reported, now)
    return Busy(reported=state.reported, held=held, due=due), reports


def _next_tick(reported: float, now: float) -> float:
    """Return the first grid point after `now`, for `now` no earlier than `reported`."""
    due = reported + (math.floor((now - reported) / INTERVAL) + 1) * INTERVAL
    # Rounding must not let a report precede or coincide with its input.
    return due if due > now else due + INTERVAL


class ActivityReporter:
    """Coalesce a source's samples into activity reports.

    Call `read`, then `advance` with a time no earlier than the sample's, and
    repeat often enough to advance at each report's due time.
    """

    def __init__(self, source: PhysicalInputSource) -> None:
        self._source = source
        self._state: ActivityState = Quiet()

    def read(self) -> tuple[Report, ...] | Unavailable:
        """Record the source's latest sample; return the reports due by its time."""
        sample = self._source.read()
        if isinstance(sample, Unavailable):
            return sample
        # Whether the previous input left a key or button held.
        held = isinstance(self._state, Busy) and self._state.held
        if not (sample.active or sample.held != held):
            return ()
        self._state, reports = record(self._state, sample.now, held=sample.held)
        return reports

    def advance(self, now: float) -> Report | None:
        self._state, report = advance(self._state, now)
        return report

    @property
    def quiet(self) -> bool:
        """Whether the next input is reported at once, as of the latest advance.

        Then every input read so far is reported, nothing is held, and no
        report came in the last QUIET seconds.
        """
        return isinstance(self._state, Quiet)
