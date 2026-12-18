"""Keep a seat's activity reports until the activity service's client asks.

The service has at most one client per seat, an attached session's runner. It
must refuse another connection while it has one, and keep the one it has.

The service calls `SeatReports.start` for a client, and that call first reads the
seat's devices. When the connection ends, the service must close the devices at
once and discard the `SeatReports`.

The service must not close a connection because its client has too many unread
reports until `activity_transport.answer` says so: closing it as soon as input
arrives would show when that was.

Use these from one thread.
"""

from dataclasses import replace

from framewisp.activity import (
    ActivityReporter,
    ActivityState,
    Busy,
    Report,
    ReportSample,
    record,
)
from framewisp.activity_transport import MAX_REPORTS
from framewisp.physical_input import InputSample, PhysicalInputSource, Unavailable


class SeatReports:
    """The activity reports of one connection to a seat, a `ReportSource`.

    Make it with `start`.
    """

    def __init__(self, source: PhysicalInputSource, first: InputSample) -> None:
        # Treat the first sample as a report: the next input may follow unobserved
        # input by less than QUIET, so reporting it at once would reveal its exact
        # time.
        state: ActivityState = Busy(reported=first.now, held=False, due=None)
        if first.active or first.held:
            # No later event announces this input or hold. Without it, the hold's
            # release could look like the first input in QUIET and be reported at
            # once.
            state, _ = record(state, first.now, held=first.held)
        self._reporter = ActivityReporter(source, state)
        # Reports the client has not read yet, oldest first. With more than
        # MAX_REPORTS, some may be missing and the client can never read them.
        self._unread: list[Report] = []

    @classmethod
    def start(cls, source: PhysicalInputSource) -> "SeatReports | Unavailable":
        """Read `source` for the first time and keep its reports from then on.

        That read may open the devices, which takes a while in which input goes
        unseen, so the reports start only once it is done. If it fails, close the
        connection and the devices.
        """
        first = source.read()
        return first if isinstance(first, Unavailable) else cls(source, first)

    def observe(self) -> ReportSample | Unavailable:
        """Read the seat's input and keep the reports that came due for `read`.

        Call it as soon as a device has input. Once it returns Unavailable, close
        the connection and the devices.
        """
        sample = self._reporter.read()
        if isinstance(sample, ReportSample):
            self._unread += sample.reports
            del self._unread[MAX_REPORTS + 1 :]
        return sample

    def read(self) -> ReportSample | Unavailable:
        """Observe the seat, then take every report the client has not read."""
        sample = self.observe()
        if isinstance(sample, Unavailable):
            return sample
        if len(self._unread) > MAX_REPORTS:
            return Unavailable("The client did not ask for reports often enough.")
        reports, self._unread = tuple(self._unread), []
        return replace(sample, reports=reports)
