"""One client per seat, over private socket pairs with simulated devices."""

import os
import socket
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from threading import Event, Lock

import pytest

from framewisp import seat_clients
from framewisp.activity import ReportSample
from framewisp.activity_access import Eligible, Ineligible
from framewisp.activity_transport import RemoteReports
from framewisp.physical_input import InputSample, Unavailable
from framewisp.seat_clients import SeatClients

ACCESS = Eligible(uid=1000, login_session="3", seat="seat0")
OTHER_SEAT = Eligible(uid=1000, login_session="5", seat="seat1")
WAIT = 5.0


class SimulatedDevices:
    """A seat's devices, which the service polls through a pipe."""

    def __init__(self) -> None:
        self._read, self._write = os.pipe()
        os.set_blocking(self._read, False)
        self.lost: Unavailable | None = None
        self.reads = 0
        self.closed = Event()
        # Keeps input from being written to a closed descriptor.
        self._lock = Lock()

    def input(self) -> None:
        with self._lock:
            if not self.closed.is_set():
                os.write(self._write, b"x")

    def lose(self) -> None:
        self.lost = Unavailable("An input device could not be read.")
        self.input()

    def fileno(self) -> int:
        assert self.lost is None and not self.closed.is_set()
        return self._read

    def read(self) -> InputSample | Unavailable:
        assert not self.closed.is_set()
        self.reads += 1
        try:
            active = bool(os.read(self._read, 1024))
        except BlockingIOError:
            active = False
        return self.lost or InputSample(time.monotonic(), active, held=False)

    def close(self) -> None:
        with self._lock:
            assert not self.closed.is_set()
            self.closed.set()
            os.close(self._read)
            os.close(self._write)


class SimulatedService:
    """Serves connections, with access and devices that the test sets."""

    def __init__(self, threads: ThreadPoolExecutor) -> None:
        self._threads = threads
        self._connections: list[socket.socket] = []
        # What each connection's successive checks return. The last one repeats.
        self.access: dict[socket.socket, list[Eligible | Ineligible]] = {}
        # Called during each check, after it has decided.
        self.checked: Callable[[], None] = lambda: None
        # Called while opening a seat's devices.
        self.opening: Callable[[], None] = lambda: None
        self.unavailable: Unavailable | None = None
        # The devices opened so far and their seats, oldest first.
        self.opened: list[tuple[str, SimulatedDevices]] = []
        self.clients = SeatClients(self._open, check=self._check)

    def _check(self, sock: socket.socket) -> Eligible | Ineligible:
        results = self.access[sock]
        result = results.pop(0) if len(results) > 1 else results[0]
        self.checked()
        return result

    def _open(self, seat: str) -> SimulatedDevices | Unavailable:
        if self.unavailable is not None:
            return self.unavailable
        self.opening()
        self.opened.append((seat, SimulatedDevices()))
        return self.opened[-1][1]

    def connect(
        self, *access: Eligible | Ineligible
    ) -> tuple[socket.socket, Future[str]]:
        client, service = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        client.settimeout(WAIT)
        self._connections.append(client)
        self.access[service] = list(access or (ACCESS,))
        return client, self._threads.submit(self.clients.serve, service)

    def attach(
        self, access: Eligible = ACCESS
    ) -> tuple[RemoteReports, Future[str], SimulatedDevices]:
        """Connect a client that the service accepts and answers."""
        client, ended = self.connect(access)
        reports = RemoteReports(client)
        assert isinstance(reports.read(), ReportSample)
        seat, devices = self.opened[-1]
        assert seat == access.seat
        return reports, ended, devices

    def close(self) -> None:
        for client in self._connections:
            client.close()


@pytest.fixture
def service() -> Iterator[SimulatedService]:
    with (
        ThreadPoolExecutor(max_workers=8) as threads,
        closing(SimulatedService(threads)) as service,
    ):
        yield service


def test_ineligible_peer_opens_no_devices(service: SimulatedService) -> None:
    # R-ACTIVITY-1
    client, ended = service.connect(Ineligible("the login session is locked"))
    assert ended.result(WAIT) == "the login session is locked"
    assert client.recv(1) == b""
    assert not service.opened


def test_second_client_is_refused_without_disturbing_the_first(
    service: SimulatedService,
) -> None:
    # R-ACTIVITY-7
    reports, ended, devices = service.attach()
    second, refused = service.connect()
    assert refused.result(WAIT) == "The seat already has a client."
    assert second.recv(1) == b""
    assert len(service.opened) == 1
    assert isinstance(reports.read(), ReportSample)
    assert not ended.done() and not devices.closed.is_set()


def test_seats_are_independent(service: SimulatedService) -> None:
    # R-ACTIVITY-7
    first, first_ended, _ = service.attach()
    other, other_ended, _ = service.attach(OTHER_SEAT)
    service.clients.revoke(ACCESS.login_session)
    first_ended.result(WAIT)
    assert isinstance(first.read(), Unavailable)
    assert isinstance(other.read(), ReportSample)
    assert not other_ended.done()


def test_slow_check_does_not_delay_other_clients(service: SimulatedService) -> None:
    reports, _, _ = service.attach()
    checking, answered = Event(), Event()

    def stall() -> None:
        checking.set()
        answered.wait(WAIT)

    service.checked = stall
    _, refused = service.connect()
    assert checking.wait(WAIT)
    assert isinstance(reports.read(), ReportSample)
    assert not refused.done()
    answered.set()
    assert refused.result(WAIT) == "The seat already has a client."


def test_disconnecting_closes_devices_and_frees_the_seat(
    service: SimulatedService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R-ACTIVITY-7
    monkeypatch.setattr(seat_clients, "INTERVAL", 2 * WAIT)
    reports, ended, devices = service.attach()
    reads = devices.reads
    reports.close()
    assert ended.result(WAIT) == "The client ended the connection."
    assert devices.closed.is_set() and devices.reads == reads
    service.attach()
    assert len(service.opened) == 2


def test_seat_is_free_once_the_client_sees_the_connection_end(
    service: SimulatedService,
) -> None:
    client, _ = service.connect()
    client.send(b"not a request")
    assert client.recv(1) == b""
    service.attach()


def test_losing_the_devices_ends_the_connection(service: SimulatedService) -> None:
    # R-TAKEOVER-10
    reports, ended, devices = service.attach()
    devices.lose()
    assert ended.result(WAIT) == "An input device could not be read."
    assert devices.closed.is_set()
    assert isinstance(reports.read(), Unavailable)
    service.attach()


def test_starting_reads_the_devices_once(
    service: SimulatedService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(seat_clients, "INTERVAL", 2 * WAIT)
    _, _, devices = service.attach()
    # The other read answered the client's request.
    assert devices.reads == 2


def test_failed_first_read_closes_the_devices_and_frees_the_seat(
    service: SimulatedService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R-TAKEOVER-10
    read = SimulatedDevices.read

    def fail(devices: SimulatedDevices) -> InputSample | Unavailable:
        devices.lost = Unavailable("An input device could not be opened.")
        return read(devices)

    with monkeypatch.context() as patch:
        patch.setattr(SimulatedDevices, "read", fail)
        client, ended = service.connect()
        assert ended.result(WAIT) == "An input device could not be opened."
    assert client.recv(1) == b""
    devices = service.opened[0][1]
    assert devices.reads == 1
    assert devices.closed.is_set()
    service.attach()


def test_unavailable_devices_leave_the_seat_free(service: SimulatedService) -> None:
    service.unavailable = Unavailable("An input device could not be opened.")
    _, ended = service.connect()
    assert ended.result(WAIT) == "An input device could not be opened."
    service.unavailable = None
    service.attach()


def test_failing_devices_are_closed_and_free_the_seat(
    service: SimulatedService,
) -> None:
    client, ended = service.connect()
    client.send(b"\x01")
    assert client.recv(1024)
    devices = service.opened[0][1]

    def fail() -> InputSample | Unavailable:
        raise RuntimeError("bug")

    devices.read = fail  # type: ignore[method-assign]
    assert isinstance(ended.exception(WAIT), RuntimeError)
    assert client.recv(1) == b""
    assert devices.closed.is_set()
    service.attach()


def test_revoking_access_ends_the_connection(service: SimulatedService) -> None:
    # R-ACTIVITY-1
    client, ended = service.connect()
    client.send(b"\x01")
    assert client.recv(1024)
    service.clients.revoke(ACCESS.login_session)
    # The client is cut off before the service's thread notices.
    with pytest.raises(BrokenPipeError):
        client.send(b"\x01")
    ended.result(WAIT)
    assert service.opened[0][1].closed.is_set()
    # The seat has no client now, and the next one is checked again.
    service.clients.revoke(ACCESS.login_session)
    service.attach()


def test_access_lost_while_connecting_opens_no_devices(
    service: SimulatedService,
) -> None:
    # R-ACTIVITY-1
    _, ended = service.connect(ACCESS, Ineligible("the login session is locked"))
    assert ended.result(WAIT) == "the login session is locked"
    _, ended = service.connect(ACCESS, OTHER_SEAT)
    assert (
        ended.result(WAIT) == "The client's login session changed while it connected."
    )
    assert not service.opened
    service.attach()


def test_revocation_during_the_last_check_opens_no_devices(
    service: SimulatedService,
) -> None:
    # R-ACTIVITY-1
    service.checked = lambda: service.clients.revoke(ACCESS.login_session)
    _, ended = service.connect()
    assert ended.result(WAIT) == "The connection ended before the client was served."
    assert not service.opened


@pytest.mark.parametrize("disconnect", [False, True])
@pytest.mark.parametrize("reads", [0, 1])
def test_client_cut_off_while_starting_causes_no_further_reads_or_answers(
    service: SimulatedService,
    monkeypatch: pytest.MonkeyPatch,
    reads: int,
    disconnect: bool,
) -> None:
    """Cut off a client with a queued request after `reads` reads of its devices."""
    # R-ACTIVITY-1, R-ACTIVITY-7
    requested = Event()

    def cut_off() -> None:
        assert requested.wait(WAIT)
        if disconnect:
            client.close()
        else:
            service.clients.revoke(ACCESS.login_session)

    read = SimulatedDevices.read

    def read_then_cut_off(devices: SimulatedDevices) -> InputSample | Unavailable:
        sample = read(devices)
        if devices.reads == reads:
            cut_off()
        return sample

    with monkeypatch.context() as patch:
        if reads:
            patch.setattr(SimulatedDevices, "read", read_then_cut_off)
        else:
            patch.setattr(service, "opening", cut_off)
        client, ended = service.connect()
        client.send(b"\x01")
        requested.set()
        assert ended.result(WAIT) == "The client ended the connection."
    devices = service.opened[0][1]
    assert devices.reads == reads
    assert devices.closed.is_set()
    if not disconnect:
        # Closing the connection with the request still unread resets it.
        with pytest.raises(ConnectionResetError):
            client.recv(1)
    service.attach()


@pytest.mark.parametrize("active", [False, True])
def test_devices_are_read_as_input_arrives_and_while_there_is_none(
    service: SimulatedService, monkeypatch: pytest.MonkeyPatch, active: bool
) -> None:
    # R-ACTIVITY-2, R-ACTIVITY-7
    monkeypatch.setattr(seat_clients, "INTERVAL", 2 * WAIT if active else 0.05)
    _, _, devices = service.attach()
    reads = devices.reads
    if active:
        devices.input()
    deadline = time.monotonic() + WAIT
    while devices.reads == reads and time.monotonic() < deadline:
        time.sleep(0.001)
    assert devices.reads > reads


@pytest.mark.parametrize("busy", [False, True])
def test_stalled_client_loses_the_seat_whether_or_not_there_is_input(
    service: SimulatedService, monkeypatch: pytest.MonkeyPatch, busy: bool
) -> None:
    # R-ACTIVITY-8
    monkeypatch.setattr(seat_clients, "IDLE_TIMEOUT", 0.3)
    start = time.monotonic()
    client, ended = service.connect()
    while not ended.done():
        assert time.monotonic() - start < WAIT
        if busy and service.opened:
            service.opened[0][1].input()
        time.sleep(0.01)
    assert time.monotonic() - start >= 0.3
    assert ended.result() == "The client did not ask for reports for 0.3 s."
    assert client.recv(1) == b""
    assert service.opened[0][1].closed.is_set()
    service.attach()


def test_requests_keep_the_seat(
    service: SimulatedService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R-ACTIVITY-8
    monkeypatch.setattr(seat_clients, "IDLE_TIMEOUT", 1.0)
    reports, ended, _ = service.attach()
    for _ in range(12):
        time.sleep(0.1)
        assert isinstance(reports.read(), ReportSample)
    assert not ended.done()
