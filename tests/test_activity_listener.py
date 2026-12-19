"""Accept connections on a private socket, with simulated access and devices."""

import os
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Event, Thread

import pytest

from framewisp.activity import ReportSample
from framewisp.activity_access import Eligible, Ineligible
from framewisp.activity_listener import MAX_CONNECTIONS, listen
from framewisp.activity_transport import RemoteReports
from framewisp.physical_input import InputSample, Unavailable
from framewisp.seat_clients import SeatClients

WAIT = 5.0


def hold(sock: socket.socket) -> None:
    """Greet the client, then wait until the connection ends."""
    with sock:
        sock.send(b"served")
        sock.recv(1)


class Service:
    """Runs `listen` on a thread."""

    def __init__(self, path: Path) -> None:
        self.serve: Callable[[socket.socket], object] = hold
        self.error: Exception | None = None
        self._path = str(path)
        self._clients: list[socket.socket] = []
        self._stop = os.eventfd(0)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.listener.bind(self._path)
        self.listener.listen()
        self._thread = Thread(target=self._listen, daemon=True)

    def _listen(self) -> None:
        try:
            listen(self.listener, lambda sock: self.serve(sock), stop=self._stop)
        except Exception as error:
            self.error = error

    def start(self) -> None:
        self._thread.start()

    def connect(self) -> socket.socket:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        client.settimeout(WAIT)
        client.connect(self._path)
        self._clients.append(client)
        return client

    def request_stop(self) -> None:
        os.eventfd_write(self._stop, 1)

    def running_after(self, seconds: float) -> bool:
        self._thread.join(seconds)
        return self._thread.is_alive()

    def join(self) -> None:
        assert not self.running_after(WAIT)

    def stop(self) -> None:
        self.request_stop()
        self.join()

    def close(self) -> None:
        self.stop()
        for client in self._clients:
            client.close()
        self.listener.close()
        os.close(self._stop)


@pytest.fixture
def service() -> Iterator[Service]:
    # A socket's path must be short, which pytest's tmp_path may not be.
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        service = Service(Path(directory) / "socket")
        service.start()
        yield service
        service.close()


def descriptors() -> int:
    return len(os.listdir("/proc/self/fd"))


def test_stops_while_idle_and_leaves_the_socket_open(service: Service) -> None:
    service.stop()
    assert service.error is None
    # It can still accept, as the next service will.
    client = service.connect()
    connection, _ = service.listener.accept()
    with connection:
        connection.send(b"next")
    assert client.recv(8) == b"next"


def test_excess_connections_are_closed_until_one_ends(service: Service) -> None:
    # R-ACTIVITY-9
    clients = [service.connect() for _ in range(MAX_CONNECTIONS)]
    assert all(client.recv(8) == b"served" for client in clients)
    before = descriptors()
    for _ in range(3 * MAX_CONNECTIONS):
        with service.connect() as refused:
            assert refused.recv(8) == b""
    assert descriptors() <= before
    # One place is free as soon as its client sees the connection end.
    clients[0].send(b"x")
    assert clients[0].recv(8) == b""
    assert service.connect().recv(8) == b"served"
    assert service.connect().recv(8) == b""


def test_slow_check_does_not_delay_another_client(service: Service) -> None:
    # R-ACTIVITY-9
    checking, finish = Event(), Event()

    class IdleDevices:
        def __init__(self) -> None:
            self._read, self._write = os.pipe()

        def fileno(self) -> int:
            return self._read

        def read(self) -> InputSample:
            return InputSample(time.monotonic(), active=False, held=False)

        def close(self) -> None:
            os.close(self._read)
            os.close(self._write)

    def check(_: socket.socket) -> Eligible | Ineligible:
        if not checking.is_set():
            checking.set()
            finish.wait(WAIT)
            return Ineligible("the login session is locked")
        return Eligible(uid=1000, login_session="3", seat="seat0")

    service.serve = SeatClients(lambda _: IdleDevices(), check=check).serve
    slow = service.connect()
    assert checking.wait(WAIT)
    reports = RemoteReports(service.connect())
    assert isinstance(reports.read(), ReportSample)
    finish.set()
    assert slow.recv(8) == b""
    assert isinstance(reports.read(), ReportSample)
    service.stop()
    assert isinstance(reports.read(), Unavailable)


def test_stopping_ends_connections_and_waits_for_them(service: Service) -> None:
    cut_off, finish = Event(), Event()

    def slow(sock: socket.socket) -> None:
        hold(sock)
        cut_off.set()
        finish.wait(WAIT)

    service.serve = slow
    before = descriptors()
    client = service.connect()
    assert client.recv(8) == b"served"
    service.request_stop()
    assert cut_off.wait(WAIT)
    assert client.recv(8) == b""
    assert service.running_after(0.05)
    finish.set()
    service.join()
    client.close()
    assert descriptors() <= before


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_failed_serve_calls_release_their_places(service: Service) -> None:
    def fail(_: socket.socket) -> None:
        raise RuntimeError("bug")

    service.serve = fail
    before = descriptors()
    for _ in range(2 * MAX_CONNECTIONS):
        with service.connect() as client:
            assert client.recv(8) == b""
    assert descriptors() <= before
    service.serve = hold
    assert service.connect().recv(8) == b"served"


def test_failing_to_start_a_thread_ends_every_connection(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = descriptors()
    client = service.connect()
    assert client.recv(8) == b"served"

    def fail(_: Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", fail)
    refused = service.connect()
    assert refused.recv(8) == b""
    assert client.recv(8) == b""
    service.join()
    assert isinstance(service.error, RuntimeError)
    client.close()
    refused.close()
    assert descriptors() <= before
