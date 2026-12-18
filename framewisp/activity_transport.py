"""Carry activity reports from the activity service to an attached session.

`RemoteReports` is the attached session's end and `answer` the service's. The
client asks and the service answers with one sample taken for that request, so
a message never waits in the socket as if it were news. Messages hold only what
a `ReportSample` does. The service keeps the reason it cannot observe physical
input to itself and just ends the connection.

Both ends take an already connected AF_UNIX SOCK_SEQPACKET socket, which keeps
messages apart, and must see the same `time.monotonic()` clock. Connecting them
is up to the callers:

- The client must make sure that it reached the activity service. It must connect
  only when it starts to read, then keep reading.
- The service must answer only a peer that may receive activity reports, and
  close the connection once the peer may not (`activity_access.check_peer`).
  Answers must not wait for that check, since a late one ends observation.
- Each connection needs its own `ReportSource`, which returns every report since
  the connection began exactly once. An `ActivityReporter` returns each report to only
  one caller, so connections must not share one directly.
- All reports for a seat must still come from one `ActivityReporter` that outlives
  the connections. A new one reports the next input at once, so a client that
  kept reconnecting would learn when each input occurred.
- The service must read devices as input arrives, not only when asked. Otherwise
  the time an answer takes would show whether input was waiting.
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

# A request is only the version of these messages, and the service answers no
# other. Change it with their format or meaning.
_REQUEST = b"\x01"
# An answer is the sample's time and whether the source is quiet, then each
# report's time and whether a key or button is held.
_SAMPLE = struct.Struct("=dB")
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
    data = _SAMPLE.pack(sample.now, sample.quiet) + b"".join(reports)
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
        self._previous: ReportSample | None = None
        # The latest report in any sample.
        self._latest: Report | None = None
        self._lost: Unavailable | None = None

    def close(self) -> None:
        self._sock.close()

    def read(self) -> ReportSample | Unavailable:
        if self._lost is not None:
            return self._lost
        sample = self._read()
        if isinstance(sample, Unavailable):
            self._lost = sample
            self.close()
        return sample

    def _read(self) -> ReportSample | Unavailable:
        """Ask for a sample, and again while the answer arrives too late to act on."""
        asked = self._clock()
        deadline = asked + READ_TIMEOUT
        late = Unavailable(f"The activity service took over {READ_TIMEOUT:g} s.")
        reports: tuple[Report, ...] = ()
        while True:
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
            received = self._clock()
            if not data:
                return Unavailable("The activity service ended the connection.")
            if received >= deadline:
                return late
            sample = self._parse(data, asked, received)
            if sample is None:
                return Unavailable("The activity service gave an invalid answer.")
            reports += sample.reports
            if received - sample.now <= MAX_AGE:
                return ReportSample(sample.now, reports, sample.quiet)
            asked = received

    def _parse(self, data: bytes, asked: float, received: float) -> ReportSample | None:
        """Return the sample in an answer, or None if it is not a possible one.

        `asked` and `received` are when the request was sent and the answer arrived.
        """
        # An answer with too many reports was cut off within one.
        if len(data) < _SAMPLE.size or (len(data) - _SAMPLE.size) % _REPORT.size:
            return None
        now, quiet = _SAMPLE.unpack_from(data)
        # An earlier sample answers no request of ours. NaN fails every comparison.
        if quiet > 1 or not asked <= now <= received:
            return None
        previous, latest = self._previous, self._latest
        since = 0.0 if previous is None else previous.now
        reports: list[Report] = []
        for at, held in _REPORT.iter_unpack(data[_SAMPLE.size :]):
            if held > 1 or not since <= at <= now:
                return None
            latest = Report(at, bool(held))
            reports.append(latest)
            since = at
        # A source is quiet exactly when nothing is held and QUIET has passed since
        # its latest report. Before any report, it can only become quiet.
        if latest:
            possible = quiet == (not latest.held and now >= latest.at + QUIET)
        else:
            possible = quiet or not (previous and previous.quiet)
        if not possible:
            return None
        self._previous = ReportSample(now, tuple(reports), bool(quiet))
        self._latest = latest
        return self._previous
