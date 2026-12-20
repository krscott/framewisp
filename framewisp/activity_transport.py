"""Carry activity reports from the activity service to an attached session.

`RemoteReports` is the attached session's end and `answer` the service's. The
client asks and the service answers with one sample taken for that request, so
a message never waits in the socket as if it were news. Messages hold only what
a `ReportSample` does. The service keeps the reason it cannot observe physical
input to itself and just ends the connection.

Both ends take an already connected AF_UNIX SOCK_SEQPACKET socket, which keeps
messages apart, and must see the same `time.monotonic()` clock. Connecting them
is up to the callers:

- The client must make sure that it reached the activity service, as
  `activity_client.connect` does. It must connect only when it starts to read, then
  keep reading.
- The service must answer only a peer that may receive activity reports, and
  close the connection once the peer may not (`activity_access.check_peer`).
  Answers must not wait for that check, since a late one ends observation.
- Each connection needs a new `seat_reports.SeatReports`, which returns every
  report since the connection began exactly once.
- The service must read devices as input arrives, not only when asked. Otherwise
  the time an answer takes would show whether input was waiting.
"""

import select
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
# Seconds that `RemoteReports.start` may wait for the first answer. The service may
# first have to start, ask logind about the client and open the seat's devices.
START_TIMEOUT = 10.0
# Seconds between checks whether to give up that wait.
_START_INTERVAL = 0.05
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
# When the connection ends. A service that ends it with a request unread resets it.
_ENDED = Unavailable("The activity service ended the connection.")
_REFUSED = Unavailable(
    "The activity service refused this login session or cannot watch its seat. "
    "Another program may already use it, or you may need to log in again."
)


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
        # Reports in the first answer, which the next `read` returns.
        self._unread: tuple[Report, ...] = ()

    def close(self) -> None:
        self._sock.close()

    def start(self, interrupted: Callable[[], bool]) -> Unavailable | None:
        """Wait for the first answer, which can take longer than later ones.

        Optional, but only before the first `read`. While waiting, it keeps calling
        `interrupted` and gives up once that returns True. The next `read` asks for
        a current sample and adds this answer's reports.
        """
        began = self._clock()
        lost = None if self._ask() is None else _REFUSED
        while lost is None:
            if select.select([self._sock], [], [], _START_INTERVAL)[0]:
                answer = self._receive(began, began, START_TIMEOUT)
                if not isinstance(answer, Unavailable):
                    self._unread = answer[0].reports
                    return None
                # The service does not say why it ends a connection.
                lost = _REFUSED if answer is _ENDED else answer
            elif interrupted():
                lost = Unavailable("Stopped waiting for the activity service.")
            elif self._clock() >= began + START_TIMEOUT:
                lost = _late(START_TIMEOUT)
        self._lost = lost
        self.close()
        return lost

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
        began = asked = self._clock()
        reports, self._unread = self._unread, ()
        while True:
            lost = self._ask()
            if lost is not None:
                return lost
            answer = self._receive(asked, began, READ_TIMEOUT)
            if isinstance(answer, Unavailable):
                return answer
            sample, received = answer
            reports += sample.reports
            if received - sample.now <= MAX_AGE:
                return ReportSample(sample.now, reports, sample.quiet)
            asked = received

    def _ask(self) -> Unavailable | None:
        try:
            # At most one request is unanswered, so sending never has to wait.
            self._sock.setblocking(False)
            self._sock.send(_REQUEST)
        except OSError:
            return _ENDED
        return None

    def _receive(
        self, asked: float, began: float, timeout: float
    ) -> tuple[ReportSample, float] | Unavailable:
        """Return the answer to the request sent at `asked`, and when it arrived.

        Wait until `timeout` seconds after `began`.
        """
        deadline = began + timeout
        try:
            self._sock.settimeout(deadline - asked)
            data = self._sock.recv(_SAMPLE.size + MAX_REPORTS * _REPORT.size + 1)
        except TimeoutError:
            return _late(timeout)
        except OSError:
            return _ENDED
        received = self._clock()
        if not data:
            return _ENDED
        if received >= deadline:
            return _late(timeout)
        sample = self._parse(data, asked, received)
        if sample is None:
            return Unavailable("The activity service gave an invalid answer.")
        return sample, received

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


def _late(timeout: float) -> Unavailable:
    return Unavailable(f"The activity service took over {timeout:g} s.")
