"""Serve activity reports to at most one client per seat (R-ACTIVITY-7).

`SeatClients` serves connected AF_UNIX SOCK_SEQPACKET sockets. Each `serve` call
handles one connection until it ends and needs its own thread, so that neither
checking another client nor another seat's devices can delay an answer.

Nothing uses this yet. Its caller must:

- Accept the connections, and limit how many it serves at once. Each one takes a
  thread while it is checked, even if it is then refused.
- Call `revoke` whenever the seat's client might no longer pass `check_peer`. Its
  login session may be locked, switched away or ended, or its user may start
  another graphical one. `serve` checks access only when a connection starts.
- While it cannot tell when to call `revoke`, make `check` refuse every client,
  then revoke every seat's client. `revoke` alone misses a connection that does
  not have its seat yet.
"""

import math
import select
import socket
import time
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from threading import Lock
from typing import Protocol

from framewisp.activity import INTERVAL
from framewisp.activity_access import Eligible, Ineligible, check_peer
from framewisp.activity_transport import answer
from framewisp.physical_input import PhysicalInputSource, Unavailable
from framewisp.seat_reports import SeatReports

# Seconds without a request after which a client loses its seat. Runners ask many
# times a second. A brief pause, such as a stopped process or a stalled desktop,
# must not end the desktop share, but a stuck runner must not keep the seat from
# the next one. After 16 seconds of continuous input, a client is already cut off
# when it next asks (activity_transport.MAX_REPORTS).
IDLE_TIMEOUT = 30.0

_ENDED = "The client ended the connection."


class SeatSource(PhysicalInputSource, Protocol):
    """Physical input on one seat's devices, which stay open until `close`."""

    def fileno(self) -> int:
        """Return a descriptor that is readable while a device has input.

        It stays valid until `read` returns Unavailable or `close` is called.
        """
        ...

    def close(self) -> None: ...


class SeatClients:
    """The one client of each seat, and the devices opened for it.

    `open_source` opens the devices of a seat, as logind names it. `check`
    decides whether a connected peer may receive activity reports.
    """

    def __init__(
        self,
        open_source: Callable[[str], SeatSource | Unavailable],
        *,
        check: Callable[[socket.socket], Eligible | Ineligible] = check_peer,
    ) -> None:
        self._open_source = open_source
        self._check = check
        self._lock = Lock()
        # The connection that holds each seat.
        self._clients: dict[str, socket.socket] = {}

    def serve(self, sock: socket.socket) -> str:
        """Serve the client connected to `sock`, then close it.

        Blocks until the connection ends and returns why. The reason is for the
        service: the client only sees the connection end. By then its devices are
        closed and its seat is free. After `revoke`, the reason reads as if the
        client had disconnected.
        """
        with sock:
            access = self._check(sock)
            if isinstance(access, Ineligible):
                return access.reason
            with self._claim(access.seat, sock) as claimed:
                if not claimed:
                    return "The seat already has a client."
                # `revoke` could not find this connection before it had the seat.
                current = self._check(sock)
                if isinstance(current, Ineligible):
                    return current.reason
                if current != access:
                    return "The client's login session changed while it connected."
                if _hung_up(sock):
                    return "The connection ended before the client was served."
                source = self._open_source(access.seat)
                if isinstance(source, Unavailable):
                    return source.reason
                with closing(source):
                    return _report(sock, source)

    def revoke(self, seat: str) -> None:
        """Cut off the seat's client, if any, from another thread.

        The client gets no answer sent after this returns. Its `serve` call then
        closes the devices and returns. The client may connect again, which checks
        its access again.
        """
        with self._lock:
            sock = self._clients.get(seat)
            if sock is not None:
                # Unlike closing it, this wakes `serve` and cannot free the
                # descriptor while `serve` uses it.
                sock.shutdown(socket.SHUT_RDWR)

    @contextmanager
    def _claim(self, seat: str, sock: socket.socket) -> Generator[bool]:
        """Hold the seat for `sock`, or yield False if another connection does."""
        with self._lock:
            claimed = self._clients.setdefault(seat, sock) is sock
        try:
            yield claimed
        finally:
            if claimed:
                with self._lock:
                    del self._clients[seat]


def _hung_up(sock: socket.socket) -> bool:
    """Whether the client disconnected or `revoke` cut it off."""
    poll = select.poll()
    # An empty mask still reports a hangup.
    poll.register(sock, 0)
    return bool(poll.poll(0))


def _report(sock: socket.socket, source: SeatSource) -> str:
    """Answer the client until the connection must end, and return why.

    Input alone never ends it, as that would show the client when input occurred.
    """
    # Opening the devices and each read can take time. Do not read them, or read
    # them again, for a client that left or was cut off meanwhile.
    if _hung_up(sock):
        return _ENDED
    reports = SeatReports(source)  # Reads the devices.
    if _hung_up(sock):
        return _ENDED
    ready = select.poll()
    ready.register(sock, select.POLLIN)
    # The source's descriptor is valid only if making the reports did not lose it.
    sample = reports.observe()
    if isinstance(sample, Unavailable):
        return sample.reason
    ready.register(source.fileno(), select.POLLIN)
    deadline = time.monotonic() + IDLE_TIMEOUT
    while (remaining := deadline - time.monotonic()) > 0:
        # Observe at least every INTERVAL, as another program's grab can hide the
        # release of a held key, which makes nothing readable.
        events = ready.poll(math.ceil(min(remaining, INTERVAL) * 1000))
        # Do not observe for a request that a client left behind.
        if _hung_up(sock):
            return _ENDED
        # Any event counts, so that `answer` notices an error.
        if any(fd == sock.fileno() for fd, _ in events):
            reason = answer(sock, reports)
            if reason is not None:
                return reason
            deadline = time.monotonic() + IDLE_TIMEOUT
        elif time.monotonic() < deadline:
            sample = reports.observe()
            if isinstance(sample, Unavailable):
                return sample.reason
    return f"The client did not ask for reports for {IDLE_TIMEOUT:g} s."
