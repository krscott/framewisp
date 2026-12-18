"""Give each client of the activity service its own copy of a seat's reports.

`SeatReports` coalesces a seat's physical input once, and each client reads its
own copy through a `ClientReports`. All clients therefore get the same reports,
and a further connection reveals nothing more.

The service makes a `SeatReports` once it has opened the seat's devices for a
first client. When no client is left, it must close the devices at once and
discard the `SeatReports`. Nothing about past input has to be kept: a new
`SeatReports` delays its first reports too, so a client that keeps reconnecting
learns no exact times.

Use these from one thread. Nothing here opens devices or connections.
"""

import time
from collections.abc import Callable

from framewisp.activity import ActivityReporter, Busy, Report, ReportSample
from framewisp.activity_transport import MAX_REPORTS
from framewisp.physical_input import PhysicalInputSource, Unavailable


class ClientReports:
    """One client's copy of a seat's activity reports, a `ReportSource`."""

    def __init__(self, observe: Callable[[], ReportSample | Unavailable]) -> None:
        self._observe = observe
        # Reports the client has not read yet, oldest first.
        self._pending: list[Report] = []
        self._lost: Unavailable | None = None

    @property
    def lost(self) -> Unavailable | None:
        """Why the client gets no more reports, or None while it does."""
        return self._lost

    def add(self, reports: tuple[Report, ...]) -> None:
        """Keep `reports` for the client, or end them if it has too many unread."""
        self._pending += reports
        if len(self._pending) > MAX_REPORTS:
            self.end("The client did not ask for reports often enough.")

    def end(self, reason: str) -> None:
        """Drop the client's reports and give it no more."""
        if self._lost is None:
            self._lost = Unavailable(reason)
            self._pending = []

    def read(self) -> ReportSample | Unavailable:
        sample = self._lost or self._observe()
        if isinstance(sample, Unavailable):
            return sample
        # Observing may have ended the reports.
        if self._lost is not None:
            return self._lost
        reports, self._pending = tuple(self._pending), []
        return ReportSample(sample.now, reports, sample.quiet)


class SeatReports:
    """Distribute the activity reports of one period of observing a seat.

    Make it once `source` observes the seat's devices.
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
        self._clients: list[ClientReports] = []
        self._lost: Unavailable | None = None

    def connect(self) -> ClientReports | Unavailable:
        """Add a client that gets every report that comes due from now on.

        Call `ClientReports.end` when its connection ends.
        """
        # Reports due by now go to the earlier clients only.
        sample = self.observe()
        if isinstance(sample, Unavailable):
            return sample
        client = ClientReports(self.observe)
        self._clients.append(client)
        return client

    def observe(self) -> ReportSample | Unavailable:
        """Read the seat's input and keep the reports that came due for each client.

        Call it as soon as a device has input, and every INTERVAL until the
        sample is quiet, to notice hidden releases. Then close the connection of
        each client that is `lost`. Once this returns Unavailable, all are.
        """
        if self._lost is not None:
            return self._lost
        sample = self._reporter.read()
        if isinstance(sample, Unavailable):
            self._lost = sample
            for client in self._clients:
                client.end(sample.reason)
        else:
            for client in self._clients:
                client.add(sample.reports)
        self._clients = [client for client in self._clients if client.lost is None]
        return sample
