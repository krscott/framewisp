"""Carry activity reports from the activity service to an attached session.

`RemoteReports` is the attached session's end and `answer` the service's. The
client asks and the service answers with one sample taken for that request, so
a message never waits in the socket as if it were news. Messages hold only what
a `ReportSample` does. The service keeps the reason it cannot observe physical
input to itself and just ends the connection.

Both ends take an already connected AF_UNIX SOCK_SEQPACKET socket, which keeps
messages apart, and must see the same `time.monotonic()` clock. Connecting them
is up to the callers:

- The client must make sure that it reached the activity service.
- The service must answer only a peer that may receive activity reports, and
  close the connection once the peer may not (`activity_access.check_peer`).
- The service must derive the reports of all connections from one
  `ActivityReporter` that outlives them. A new one reports the next input at
  once, so a client that kept reconnecting would learn when each input occurred.
"""

import socket
import struct
import time
from collections.abc import Callable

from framewisp.activity import QUIET, Report, ReportSample, ReportSource
from framewisp.physical_input import Unavailable

# Seconds that one `RemoteReports.read` may wait for answers in total. Callers
# hold up the user's controls meanwhile, but a brief stall must not end
# observation.
READ_TIMEOUT = 1.0
# Seconds after which a sample is too old to act on: input since then is unseen.
MAX_AGE = 0.1
# Reports in one sample, enough for a client that has not read for 16 seconds.
MAX_REPORTS = 64

# A request is only the version of these messages. Change it with their format
# or meaning.
_REQUEST = b"\x01"
# An answer is the version, whether the source is quiet and the sample's time,
# then each report's time and whether a key or button is held.
_SAMPLE = struct.Struct("=cBd")
_REPORT = struct.Struct("=dB")


def answer(sock: socket.socket, source: ReportSource) -> str | None:
    """Answer the client's request, if one has arrived, with a sample of `source`.

    Call it when `sock` is readable. It waits only for `source`. Returns why the
    caller must close `sock`, or None to keep it.
    """
    sock.setblocking(False)
    try:
        request = sock.recv(len(_REQUEST) + 1)
    except BlockingIOError:
        return None
    except OSError as error:
        return f"Lost the connection to the client: {error.strerror}"
    if not request:
        return "The client ended the connection."
    if request != _REQUEST:
        return "The client sent an unknown request; its framewisp version may differ."
    sample = source.read()
    if isinstance(sample, Unavailable):
        return sample.reason
    if len(sample.reports) > MAX_REPORTS:
        return "The client did not ask for reports often enough."
    reports = (_REPORT.pack(report.at, report.held) for report in sample.reports)
    data = _SAMPLE.pack(_REQUEST, sample.quiet, sample.now) + b"".join(reports)
    try:
        sock.send(data)
    except OSError as error:
        return f"Could not answer the client: {error.strerror}"
    return None


class RemoteReports:
    """The activity service's reports, a `ReportSource`.

    It owns `sock`. Once an answer fails to arrive in time or is invalid, it
    closes `sock`, and `read` keeps returning `Unavailable`.
    """

    def __init__(
        self, sock: socket.socket, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._sock = sock
        self._clock = clock
        # The time of the latest sample and the latest report in any.
        self._now = 0.0
        self._latest: Report | None = None
        self._lost: Unavailable | None = None

    def close(self) -> None:
        self._sock.close()

    def read(self) -> ReportSample | Unavailable:
        """Ask for a sample, and again while the answer arrives too late to act on."""
        if self._lost is not None:
            return self._lost
        deadline = self._clock() + READ_TIMEOUT
        reports: tuple[Report, ...] = ()
        while True:
            sample = self._ask(deadline)
            if isinstance(sample, Unavailable):
                self._lost = sample
                self.close()
                return sample
            reports += sample.reports
            if self._clock() - sample.now <= MAX_AGE:
                return ReportSample(sample.now, reports, sample.quiet)

    def _ask(self, deadline: float) -> ReportSample | Unavailable:
        late = Unavailable(f"The activity service took over {READ_TIMEOUT:g} s.")
        asked = self._clock()
        if asked >= deadline:
            return late
        try:
            # At most one request is unanswered, so sending never has to wait.
            self._sock.setblocking(False)
            self._sock.send(_REQUEST)
            self._sock.settimeout(deadline - asked)
            data = self._sock.recv(_SAMPLE.size + MAX_REPORTS * _REPORT.size + 1)
        except TimeoutError:
            return late
        except OSError as error:
            return Unavailable(f"Lost the activity service: {error.strerror}")
        if not data:
            return Unavailable("The activity service ended the connection.")
        sample = self._parse(data, asked)
        return sample or Unavailable("The activity service gave an invalid answer.")

    def _parse(self, data: bytes, asked: float) -> ReportSample | None:
        """Return the sample in an answer to a request sent at `asked`, or None if
        it is not a possible one."""
        count, rest = divmod(len(data) - _SAMPLE.size, _REPORT.size)
        if rest or not 0 <= count <= MAX_REPORTS:
            return None
        version, quiet, now = _SAMPLE.unpack_from(data)
        # An earlier sample answers no request of ours. NaN fails every comparison.
        if version != _REQUEST or quiet > 1 or not asked <= now <= self._clock():
            return None
        reports: list[Report] = []
        since = self._now
        for at, held in _REPORT.iter_unpack(data[_SAMPLE.size :]):
            if held > 1 or not since <= at <= now:
                return None
            reports.append(Report(at, bool(held)))
            since = at
        latest = reports[-1] if reports else self._latest
        if quiet and latest and (latest.held or now < latest.at + QUIET):
            return None
        self._now, self._latest = now, latest
        return ReportSample(now, tuple(reports), bool(quiet))
