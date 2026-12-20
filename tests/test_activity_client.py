"""Attach on COSMIC through a private activity service with simulated devices.

The service listens on a socket in a private directory. The portal, logind and
system bus are stand-ins too. Nothing here uses the developer's desktop, devices,
buses, login session or activity service.
"""

# pyright: reportMissingModuleSource=false

import os
import pty
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread

import pytest
import test_attach
from test_activity_access import DESKTOP, FakeLogind, serving, system_bus
from test_attach import blocked_state, framewisp_command, read_terminal, wait_file
from test_seat_clients import ACCESS, SimulatedDevices

from framewisp import activity_client
from framewisp.activity import ReportSample
from framewisp.activity_access import Eligible, Ineligible, LoginSession
from framewisp.activity_client import connect
from framewisp.activity_listener import listen
from framewisp.activity_transport import RemoteReports
from framewisp.client import Client
from framewisp.desktop_input import observe_desktop
from framewisp.login_watch import LoginSessionWatch, watch_login_session
from framewisp.physical_input import InputSample, Unavailable
from framewisp.seat_clients import SeatClients

RUNNER: str = test_attach._SERVER  # pyright: ignore[reportPrivateUsage]


class Devices(SimulatedDevices):
    def __init__(self, held: bool) -> None:
        super().__init__()
        self.held = held

    def read(self) -> InputSample | Unavailable:
        sample = super().read()
        if isinstance(sample, Unavailable):
            return sample
        return replace(sample, held=self.held)


class Service:
    """The activity service, with access and devices that the test sets."""

    def __init__(self, path: Path) -> None:
        self.access: Eligible | Ineligible = ACCESS
        # Whether a key is held when it opens the devices.
        self.held = False
        # It opens the devices only while this is set.
        self.open = Event()
        self.open.set()
        self.opening = Event()
        self.connections = 0
        self.opened: list[Devices] = []
        self.clients = SeatClients(self._open, check=lambda _: self.access)
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self._listener.bind(str(path))
        self._listener.listen()
        self._stopped, self._stop = os.pipe()
        self._thread = Thread(
            target=lambda: listen(self._listener, self._serve, stop=self._stopped)
        )
        self._thread.start()

    def _serve(self, sock: socket.socket) -> None:
        self.connections += 1
        self.clients.serve(sock)

    def _open(self, _seat: str) -> Devices:
        self.opening.set()
        assert self.open.wait(5)
        self.opened.append(Devices(self.held))
        return self.opened[-1]

    def close(self) -> None:
        self.open.set()
        os.write(self._stop, b"x")
        self._thread.join(5)
        assert not self._thread.is_alive()
        self._listener.close()
        os.close(self._stopped)
        os.close(self._stop)


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Make the desktop look like COSMIC on Wayland."""
    # Unix socket paths are short, so this cannot be in tmp_path.
    with tempfile.TemporaryDirectory(prefix="fw-client-", dir="/tmp") as directory:
        runtime = Path(directory)
        monkeypatch.setenv("XDG_RUNTIME_DIR", directory)
        monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
        monkeypatch.setenv("WAYLAND_DISPLAY", "framewisp-test-unused")
        monkeypatch.setenv("XDG_CURRENT_DESKTOP", "COSMIC")
        # As the runner script does.
        monkeypatch.setattr(activity_client, "SOCKET", runtime / "activity.sock")
        monkeypatch.setattr(activity_client, "OWNER", os.getuid())
        yield runtime


@pytest.fixture
def service(runtime: Path) -> Iterator[Service]:
    service = Service(runtime / "activity.sock")
    try:
        yield service
    finally:
        service.close()


@pytest.fixture
def logind(
    runtime: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[FakeLogind]:
    logind = FakeLogind((DESKTOP,), elsewhere="3")
    with system_bus(tmp_path) as address, serving(address, logind):
        monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", address)
        yield logind


Runner = tuple[subprocess.Popen[bytes], int]


@pytest.fixture
def runner(logind: FakeLogind, tmp_path: Path) -> Iterator[Runner]:
    """Type ATTACH in a terminal and wait at the portal dialog."""
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", RUNNER, str(tmp_path), "terminal"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    try:
        prompt = read_terminal(master, b"Type ATTACH")
        assert b"framewisp watches your seat's keyboards, mice and touch" in prompt
        assert b"does not replace the stop shortcuts" in prompt
        os.write(master, b"ATTACH\n")
        wait_file(tmp_path / "waiting")
        yield process, master
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        os.close(master)


# R-ATTACH-5, R-TAKEOVER-1, R-TAKEOVER-2, R-TAKEOVER-5, R-TAKEOVER-12,
# R-TAKEOVER-14
def test_own_input_pauses_actions(
    service: Service, runner: Runner, tmp_path: Path
) -> None:
    process, terminal = runner
    # The user still holds a key when approving.
    service.held = True
    assert service.connections == 0
    (tmp_path / "approve").touch()
    output = read_terminal(terminal, b"Actions resuming")
    assert b"Attached:" in output and b"will not pause" not in output
    (devices,) = service.opened
    client = Client(tmp_path / "session")
    time.sleep(1.5)
    assert blocked_state(client) == "resuming"
    released = time.monotonic()
    devices.held = False
    devices.input()
    output = read_terminal(terminal, b"Actions enabled")
    # A quiet second follows the release's report.
    assert time.monotonic() - released >= 1
    assert b"paused" not in output

    typing = framewisp_command(tmp_path, "type", "hello", "--interval", "3")
    try:
        wait_file(tmp_path / "events")
        began = time.monotonic()
        devices.input()
        _, stderr = typing.communicate(timeout=5)
        # Reported at once, after the quiet second.
        assert time.monotonic() - began < 1
    finally:
        if typing.poll() is None:
            typing.kill()
            typing.wait(timeout=5)
    assert "Actions are paused because the user used the desktop" in stderr
    read_terminal(terminal, b"Actions paused")
    time.sleep(3)
    read_terminal(terminal, b"Actions enabled")
    assert time.monotonic() - began >= 5
    process.send_signal(signal.SIGINT)
    assert process.wait(5) == 0
    assert devices.closed.wait(5)
    assert service.connections == 1


# R-TAKEOVER-14
def test_refused_client_falls_back_before_attaching(
    service: Service, runner: Runner, tmp_path: Path
) -> None:
    process, terminal = runner
    service.access = Ineligible("the login session is locked")
    (tmp_path / "approve").touch()
    output = read_terminal(terminal, b"Actions enabled")
    warning = output.index(b"will not pause agent actions")
    assert warning < output.index(b"Attached:")
    assert b"press Enter here" in output
    assert b"activity service refused this login session" in output
    # It does not try again, even once the service would accept it.
    service.access = ACCESS
    os.write(terminal, b"\n")
    read_terminal(terminal, b"Actions suspended")
    assert service.connections == 1
    process.send_signal(signal.SIGINT)
    assert process.wait(5) == 0


# R-TAKEOVER-14
def test_missing_service_falls_back_before_attaching(
    runner: Runner, tmp_path: Path
) -> None:
    (tmp_path / "approve").touch()
    output = read_terminal(runner[1], b"Actions enabled")
    assert b"The activity service is not installed" in output
    assert output.index(b"will not pause") < output.index(b"Attached:")


# R-TAKEOVER-10, R-TAKEOVER-13
def test_losing_the_service_ends_the_share(
    service: Service, runner: Runner, tmp_path: Path
) -> None:
    process, terminal = runner
    (tmp_path / "approve").touch()
    read_terminal(terminal, b"Actions enabled")
    service.opened[0].lose()
    output = read_terminal(terminal, b"apps and desktop are still running")
    assert b"Physical input can no longer be observed" in output
    assert process.wait(5) == 1
    assert service.connections == 1


# R-ATTACH-13
def test_locking_ends_the_share_even_if_the_service_notices_first(
    service: Service,
    logind: FakeLogind,
    runner: Runner,
    tmp_path: Path,
) -> None:
    process, terminal = runner
    (tmp_path / "approve").touch()
    read_terminal(terminal, b"Actions enabled")
    logind.sessions = (replace(DESKTOP, locked=True),)
    service.clients.revoke_all()
    read_terminal(terminal, b"Stopped sharing: Your login session is locked.")
    assert process.wait(5) == 0
    assert service.opened[0].closed.wait(5)


# R-ATTACH-13
def test_cosmics_lock_file_ends_the_share(
    service: Service, runner: Runner, runtime: Path, tmp_path: Path
) -> None:
    process, terminal = runner
    (tmp_path / "approve").touch()
    read_terminal(terminal, b"Actions enabled")
    (runtime / "cosmic-greeter-3.lock").touch()
    read_terminal(terminal, b"Stopped sharing: Your login session is locked")
    assert process.wait(5) == 0
    assert service.opened[0].closed.wait(5)


# R-TAKEOVER-10
def test_waits_for_a_service_that_starts_slowly(
    service: Service, runner: Runner, tmp_path: Path
) -> None:
    _, terminal = runner
    service.open.clear()
    (tmp_path / "approve").touch()
    assert service.opening.wait(5)
    # Longer than later answers may take.
    time.sleep(1.5)
    service.open.set()
    output = read_terminal(terminal, b"Actions enabled")
    assert b"Attached:" in output and b"will not pause" not in output


def interrupt(process: subprocess.Popen[bytes], runtime: Path) -> None:
    process.send_signal(signal.SIGTERM)


def cosmic_lock(process: subprocess.Popen[bytes], runtime: Path) -> None:
    (runtime / "cosmic-greeter-3.lock").touch()


# R-ATTACH-13
@pytest.mark.parametrize("leave", [interrupt, cosmic_lock])
def test_stopping_while_the_service_starts_never_attaches(
    service: Service,
    runner: Runner,
    runtime: Path,
    tmp_path: Path,
    leave: Callable[[subprocess.Popen[bytes], Path], None],
) -> None:
    process, terminal = runner
    service.open.clear()
    (tmp_path / "approve").touch()
    assert service.opening.wait(5)
    leave(process, runtime)
    output = read_terminal(terminal, b"apps and desktop are still running")
    assert b"Attached:" not in output and b"will not pause" not in output
    assert process.wait(5) == 0


# R-TAKEOVER-14
def test_teaching_never_connects(
    service: Service, logind: FakeLogind, tmp_path: Path
) -> None:
    (tmp_path / "teach").touch()
    (tmp_path / "approve").touch()
    runner = subprocess.Popen(
        [sys.executable, "-c", RUNNER, str(tmp_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        assert runner.stdout is not None
        read_terminal(runner.stdout.fileno(), b"Teaching session ready")
        runner.send_signal(signal.SIGINT)
        runner.communicate(timeout=5)
    finally:
        if runner.poll() is None:
            runner.kill()
            runner.wait(timeout=5)
    assert service.connections == 0


# R-TAKEOVER-14
def test_connects_to_a_socket_of_the_trusted_user(service: Service) -> None:
    reports = connect(lambda: False)
    assert isinstance(reports, RemoteReports)
    assert isinstance(reports.read(), ReportSample)
    reports.close()


# R-TAKEOVER-14
def test_untrusted_endpoints_get_no_connection(
    service: Service, runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused() -> None:
        result = connect(lambda: False)
        assert isinstance(result, Unavailable)
        assert "only root can change" in result.reason

    # Another user could replace the socket.
    runtime.chmod(0o1777)
    refused()
    runtime.chmod(0o700)
    link = runtime / "link.sock"
    link.symlink_to(runtime / "activity.sock")
    monkeypatch.setattr(activity_client, "SOCKET", link)
    refused()
    monkeypatch.setattr(activity_client, "SOCKET", runtime / "activity.sock")
    monkeypatch.setattr(activity_client, "OWNER", os.getuid() + 1)
    refused()
    assert service.connections == 0


# R-TAKEOVER-14
def test_a_listener_of_another_user_gets_no_request(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(str(runtime / "activity.sock"))
        listener.listen()
        root = os.getuid() + 1

        def lstat(path: Path) -> os.stat_result:
            info = list(path.stat(follow_symlinks=False))
            info[stat.ST_UID] = root
            return os.stat_result(info)

        with monkeypatch.context() as patch:
            patch.setattr(activity_client, "OWNER", root)
            patch.setattr(os, "lstat", lstat)
            result = connect(lambda: False)
        assert isinstance(result, Unavailable)
        assert "Root does not listen" in result.reason
        connection, _ = listener.accept()
        with connection:
            assert connection.recv(8) == b""


# R-TAKEOVER-14
def test_stopped_service_is_unavailable(runtime: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(str(runtime / "activity.sock"))
    result = connect(lambda: False)
    assert isinstance(result, Unavailable)
    assert "Cannot connect" in result.reason


# R-TAKEOVER-14
@pytest.mark.parametrize(
    ("login", "reason"),
    [
        (replace(DESKTOP, remote=True), "is remote"),
        (replace(DESKTOP, uid=DESKTOP.uid + 1), "another user"),
        (replace(DESKTOP, type="x11"), "not a Wayland one"),
        (None, "cannot tell which login session"),
    ],
    ids=["remote", "other-user", "x11", "unknown"],
)
def test_other_login_sessions_never_connect(
    logind: FakeLogind,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    login: LoginSession | None,
    reason: str,
) -> None:
    refuse_connections(monkeypatch)
    watch = None
    if login is not None:
        logind.sessions = (login,)
        watched = watch_login_session(Event(), tmp_path)
        assert isinstance(watched, LoginSessionWatch)
        watch = watched
    try:
        result = observe_desktop(watch, lambda: False)
    finally:
        if watch is not None:
            watch.close()
    assert isinstance(result, Unavailable)
    assert reason in result.reason


# R-TAKEOVER-14
@pytest.mark.parametrize(
    ("name", "value"),
    [("XDG_CURRENT_DESKTOP", "KDE"), ("XDG_SESSION_TYPE", "x11")],
)
def test_other_desktops_never_connect(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    refuse_connections(monkeypatch)
    monkeypatch.setenv(name, value)
    result = observe_desktop(None, lambda: False)
    assert isinstance(result, Unavailable)
    assert "only on GNOME on Xorg and COSMIC on Wayland" in result.reason


def refuse_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    def connect(_interrupted: Callable[[], bool]) -> None:
        raise AssertionError("Connected to the activity service")

    monkeypatch.setattr(activity_client, "connect", connect)
