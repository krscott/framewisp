"""Give each client of the activity service its own copy of a seat's reports.

`SeatReports` coalesces a seat's physical input once, and each client reads its
own copy through a `ClientReports`. The service must use only one `SeatReports`
at a time for all of a seat's connections. Each has its own report times, so
several at once would show more exactly when input occurred.

The service makes a `SeatReports` once it has opened the seat's devices for a
first client. When no client is left, it must close the devices at once and
discard the `SeatReports`. Nothing about past input has to be kept: a new
`SeatReports` delays its first reports too, so a client that keeps reconnecting
learns no exact times.

The service must close a connection that has made no request for a fixed time,
so that it does not keep the seat observed. It must not close one because its
client has too many unread reports until `activity_transport.answer` says so:
closing it as soon as input arrives would show when that was.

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
        # Reports the client has not read yet, oldest first. With more than
        # MAX_REPORTS, some may be missing and the client can never read them.
        self._unread: list[Report] = []

    def add(self, reports: tuple[Report, ...]) -> None:
        """Keep `reports` for the client. Only `SeatReports` calls it."""
        self._unread += reports
        del self._unread[MAX_REPORTS + 1 :]

    def read(self) -> ReportSample | Unavailable:
        sample = self._observe()
        if isinstance(sample, Unavailable):
            return sample
        if len(self._unread) > MAX_REPORTS:
            return Unavailable("The client did not ask for reports often enough.")
        reports, self._unread = tuple(self._unread), []
        return ReportSample(sample.now, reports, sample.quiet)


class SeatReports:
    """Distribute the activity reports of one period of observing a seat.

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
        self._clients: list[ClientReports] = []
        self._lost: Unavailable | None = None

    def connect(self) -> ClientReports | Unavailable:
        """Add a client that gets every report that comes due from now on."""
        # Reports due by now go to the earlier clients only.
        sample = self.observe()
        if isinstance(sample, Unavailable):
            return sample
        client = ClientReports(self.observe)
        self._clients.append(client)
        return client

    def disconnect(self, client: ClientReports) -> None:
        """Forget a client whose connection has ended. It must not read again."""
        self._clients.remove(client)

    def observe(self) -> ReportSample | Unavailable:
        """Read the seat's input and keep the reports that came due for each client.

        Call it as soon as a device has input, after connecting or answering
        clients, and every INTERVAL until the sample is quiet, to notice hidden
        releases. Once it returns Unavailable, so does every client's `read`;
        then close all connections and devices.
        """
        if self._lost is not None:
            return self._lost
        sample = self._reporter.read()
        if isinstance(sample, Unavailable):
            self._lost = sample
            return sample
        for client in self._clients:
            client.add(sample.reports)
        return sample
