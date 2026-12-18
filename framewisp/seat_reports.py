"""Keep a seat's activity reports until the activity service's client asks.

The service has at most one client per seat, an attached session's runner. It
must refuse another connection while it has one, and keep the one it has.

The service makes a `SeatReports` for a client once it has opened the seat's
devices. When the connection ends, it must close the devices at once and discard
the `SeatReports`. Nothing about past input has to be kept: a new `SeatReports`
delays its first reports too, so a client that keeps reconnecting learns no
exact times.

The service must close a connection that has made no request for a fixed time,
so that it neither keeps the seat observed nor keeps other clients out. It must
not close one because its client has too many unread reports until
`activity_transport.answer` says so: closing it as soon as input arrives would
show when that was.

Use these from one thread. Nothing here opens devices or connections.
"""

import time
from collections.abc import Callable
from dataclasses import replace

from framewisp.activity import ActivityReporter, Busy, Report, ReportSample
from framewisp.activity_transport import MAX_REPORTS
from framewisp.physical_input import PhysicalInputSource, Unavailable


class SeatReports:
    """The activity reports of one connection to a seat, a `ReportSource`.

    Make it once `source` observes the seat's devices. `clock` must be the
    source's.
    """

    def __init__(
        self,
        source: PhysicalInputSource,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # Treat the start as a report: the next input may follow unobserved input
        # by less than QUIET, so reporting it at once would reveal its exact time.
        start = Busy(reported=clock(), held=False, due=None)
        self._reporter = ActivityReporter(source, start)
        # Reports the client has not read yet, oldest first. With more than
        # MAX_REPORTS, some may be missing and the client can never read them.
        self._unread: list[Report] = []

    def observe(self) -> ReportSample | Unavailable:
        """Read the seat's input and keep the reports that came due for `read`.

        Call it as soon as a device has input, and every INTERVAL, to notice
        hidden releases. Once it returns Unavailable, close the connection and
        the devices.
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
