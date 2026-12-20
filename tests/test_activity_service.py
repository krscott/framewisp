"""Run the activity service on a private socket, with a fake logind and devices."""

import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from threading import Event

import pytest
from test_access_watch import release_name
from test_activity_access import (
    DESKTOP,
    FakeLogind,
    needs_pidfd,
    serving,
    system_bus,
)

from framewisp.activity import ReportSample
from framewisp.activity_transport import RemoteReports
from framewisp.physical_input import Unavailable

WAIT = 10.0
PROBE = Path(__file__).with_name("activity_service_probe.py")


class Service:
    """The service's process, and the socket that systemd would keep open."""

    def __init__(self, path: Path) -> None:
        self._path = str(path)
        self._clients: list[socket.socket] = []
        self._process: subprocess.Popen[str] | None = None
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.listener.bind(self._path)
        self.listener.listen()

    def start(
        self, fd: int | None = None, environment: dict[str, str] | None = None
    ) -> None:
        """Start the service with `fd`, or no descriptor if it is negative."""
        fd = self.listener.fileno() if fd is None else fd
        self._process = subprocess.Popen(
            [sys.executable, str(PROBE), *([str(fd)] if fd >= 0 else [])],
            env={**os.environ, "LISTEN_FDS": "1", **(environment or {})},
            pass_fds=[fd] if fd >= 0 else [],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    @property
    def process(self) -> subprocess.Popen[str]:
        assert self._process is not None
        return self._process

    def connect(self) -> socket.socket:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        client.settimeout(WAIT)
        client.connect(self._path)
        self._clients.append(client)
        return client

    def attach(self) -> RemoteReports:
        """Connect a client and wait until the service opened its devices."""
        reports = RemoteReports(self.connect())
        assert self.process.stdout is not None
        assert self.process.stdout.readline() == f"opened {DESKTOP.seat}\n"
        assert isinstance(reports.read(), ReportSample)
        return reports

    def ended(self) -> tuple[int, str, str]:
        """Wait for the process; return its exit status, stdout and stderr."""
        out, err = self.process.communicate(timeout=WAIT)
        return self.process.returncode, out, err

    def waiting(self) -> bool:
        """Whether a client is still in the backlog, so the service left it there."""
        self.listener.settimeout(0)
        try:
            self.listener.accept()[0].close()
        except BlockingIOError:
            return False
        return True

    def close(self) -> None:
        if self._process is not None:
            self._process.kill()
            self._process.communicate()
        for client in self._clients:
            client.close()
        self.listener.close()


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Service]:
    # A test without a fake logind must not reach the computer's own.
    monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", f"unix:path={tmp_path}/none")
    # A socket's path must be short, which pytest's tmp_path may not be.
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        service = Service(Path(directory) / "socket")
        yield service
        service.close()


@pytest.fixture
def address(
    service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    with system_bus(tmp_path) as address:
        monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", address)
        yield address
        # Before its bus goes away.
        service.close()


@pytest.fixture
def logind(address: str) -> Iterator[FakeLogind]:
    """A fake logind that places this process in the DESKTOP login session."""
    logind = FakeLogind((DESKTOP,), session_pids={os.getpid(): DESKTOP.id})
    with serving(address, logind):
        yield logind


# R-ACTIVITY-11
@needs_pidfd
@pytest.mark.usefixtures("logind")
def test_serves_clients_until_terminated(service: Service) -> None:
    service.start()
    reports = service.attach()
    service.process.send_signal(signal.SIGTERM)
    assert service.ended() == (0, f"closed {DESKTOP.seat}\n", "")
    assert isinstance(reports.read(), Unavailable)
    # The next service can use the socket.
    service.connect()
    assert service.waiting()


# R-ACTIVITY-11
def test_opens_no_devices_for_a_refused_client(
    service: Service, logind: FakeLogind
) -> None:
    logind.session_pids.clear()
    service.start()
    assert service.connect().recv(1) == b""
    service.process.send_signal(signal.SIGTERM)
    assert service.ended() == (0, "", "")


# R-ACTIVITY-11
@needs_pidfd
def test_losing_logind_cuts_off_clients_and_fails(
    service: Service, logind: FakeLogind
) -> None:
    service.start()
    reports = service.attach()
    release_name(logind)
    assert service.ended() == (1, f"closed {DESKTOP.seat}\n", "logind stopped.\n")
    assert isinstance(reports.read(), Unavailable)


# R-ACTIVITY-11
def test_losing_logind_while_starting_serves_no_one(
    service: Service, logind: FakeLogind
) -> None:
    logind.on_start = lambda: release_name(logind)
    service.connect()
    service.start()
    assert service.ended() == (1, "", "logind stopped.\n")


# R-ACTIVITY-10, R-ACTIVITY-11
@pytest.mark.usefixtures("address")
def test_accepts_no_one_without_logind(service: Service) -> None:
    service.connect()
    service.start()
    status, out, err = service.ended()
    assert (status, out) == (1, "")
    assert err.startswith("Cannot watch logind: ")
    assert service.waiting()


# R-ACTIVITY-11
def test_terminates_at_once_while_waiting_for_logind(
    service: Service, logind: FakeLogind
) -> None:
    asked, answer = Event(), Event()

    def stall() -> None:
        asked.set()
        answer.wait(WAIT)

    logind.on_start = stall
    service.connect()
    service.start()
    try:
        assert asked.wait(WAIT)
        start = time.monotonic()
        service.process.send_signal(signal.SIGTERM)
        assert service.ended() == (-signal.SIGTERM, "", "")
        # Well before it would stop waiting for logind.
        assert time.monotonic() - start < 2
        assert service.waiting()
    finally:
        answer.set()


def assert_refused(service: Service) -> None:
    status, out, err = service.ended()
    assert (status, out) == (1, "")
    assert "must be started by systemd with exactly one socket" in err
    assert len(err.splitlines()) == 1


# R-ACTIVITY-11
@pytest.mark.parametrize(
    "environment",
    [
        {"LISTEN_PID": ""},
        {"LISTEN_PID": str(os.getpid())},
        {"LISTEN_FDS": ""},
        {"LISTEN_FDS": "0"},
        {"LISTEN_FDS": "2"},
    ],
    ids=["no pid", "another pid", "no count", "no sockets", "two sockets"],
)
def test_refuses_sockets_not_passed_to_it_alone(
    service: Service, environment: dict[str, str]
) -> None:
    service.start(environment=environment)
    assert_refused(service)


# R-ACTIVITY-11
@pytest.mark.parametrize(
    "kind", ["none", "file", "not listening", "connected", "stream", "internet"]
)
def test_refuses_other_descriptors(service: Service, kind: str) -> None:
    if kind == "none":
        service.start(-1)
        return assert_refused(service)
    family = socket.AF_INET if kind == "internet" else socket.AF_UNIX
    stream = kind in ("stream", "internet")
    type = socket.SOCK_STREAM if stream else socket.SOCK_SEQPACKET
    connected, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with (
        connected,
        peer,
        socket.socket(family, type) as single,
        open(os.devnull) as file,
    ):
        if stream:
            # An address that the kernel picks.
            single.bind("" if family == socket.AF_UNIX else ("127.0.0.1", 0))
            single.listen()
        others = {"file": file.fileno(), "connected": connected.fileno()}
        service.start(others.get(kind, single.fileno()))
        assert_refused(service)
