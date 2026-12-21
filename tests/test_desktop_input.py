"""Observe physical input in attached sessions on a private Xvfb.

A stand-in portal sends the actions through XTEST, a fake logind and a root
window property put Xvfb on a virtual terminal, and Xvfb's own keyboard and
mouse stand in for physical devices. Nothing here uses the developer's desktop,
devices, portal, buses or login session.
"""

# pyright: reportMissingModuleSource=false

import os
import pty
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
import test_attach
from gi.repository import GLib
from test_activity_access import (
    DESKTOP,
    UID,
    FakeLogind,
    serving,
    system_bus,
)
from test_attach import blocked_state, framewisp_command, read_terminal, wait_file
from test_login_watch import changed
from test_xorg_physical_input import A_KEY, XTEST_POINTER, XvfbDevices
from Xlib import Xatom
from Xlib import display as xdisplay
from Xlib.ext import xinput

from framewisp.activity_access import LoginSession
from framewisp.activity_transport import RemoteReports
from framewisp.client import Client
from framewisp.desktop_input import observe_desktop
from framewisp.login_watch import LoginSessionWatch, watch_login_session
from framewisp.physical_input import InputSample, Unavailable
from framewisp.xorg_physical_input import XorgPhysicalInput

RUNNER: str = test_attach._SERVER  # pyright: ignore[reportPrivateUsage]
GNOME = replace(DESKTOP, type="x11", vt=2)


def show_on(display: xdisplay.Display, vt: int) -> None:
    """Name a virtual terminal on the root window, as Xorg does."""
    atom = display.intern_atom("XFree86_VT")
    display.screen().root.change_property(atom, Xatom.INTEGER, 32, [vt])
    display.sync()


@pytest.fixture
def gnome(
    xvfb_server: subprocess.Popen[bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[str]:
    """Make Xvfb look like a GNOME Xorg desktop; give the system bus address."""
    with (
        # Xvfb forgets its properties when its last client disconnects.
        closing(xdisplay.Display()) as display,
        # Unix socket paths are short, so this cannot be in tmp_path.
        tempfile.TemporaryDirectory(prefix="fw-input-", dir="/tmp") as directory,
        system_bus(tmp_path) as address,
    ):
        show_on(display, 2)
        monkeypatch.setenv("XDG_RUNTIME_DIR", directory)
        monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", address)
        monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
        monkeypatch.setenv("XDG_CURRENT_DESKTOP", "ubuntu:GNOME")
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        yield address


@pytest.fixture
def devices(gnome: str) -> Iterator[XvfbDevices]:
    with closing(XvfbDevices()) as devices:
        yield devices


@pytest.fixture
def start(gnome: str, tmp_path: Path) -> Iterator[Callable[[], tuple[int, int]]]:
    """Start the runner in a terminal, type ATTACH and wait at the portal dialog.

    Gives its PID and the terminal.
    """
    (tmp_path / "xvfb").touch()
    running: list[tuple[subprocess.Popen[bytes], int]] = []

    def run() -> tuple[int, int]:
        master, slave = pty.openpty()
        process = subprocess.Popen(
            [sys.executable, "-c", RUNNER, str(tmp_path), "terminal"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        os.close(slave)
        running.append((process, master))
        prompt = read_terminal(master, b"Type ATTACH").decode()
        assert "watches this desktop for your own keyboard, mouse and touch" in prompt
        assert "does not replace the stop shortcuts" in prompt
        os.write(master, b"ATTACH\n")
        wait_file(tmp_path / "waiting")
        return process.pid, master

    try:
        yield run
    finally:
        for process, master in running:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            os.close(master)


def finish(pid: int) -> int:
    """Wait for the runner and give its exit status."""
    deadline = time.monotonic() + 5
    while True:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status)
        assert time.monotonic() < deadline, "The runner did not exit"
        time.sleep(0.01)


def act(tmp_path: Path, *arguments: str) -> None:
    """Send an action that must succeed."""
    command = framewisp_command(tmp_path, *arguments)
    _, stderr = command.communicate(timeout=10)
    assert command.returncode == 0, stderr


def pointer() -> str:
    """Describe Xvfb's XTEST pointer, which holds the agent's buttons."""
    return subprocess.run(
        ["xinput", "query-state", str(XTEST_POINTER)],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    ).stdout


def moved_to() -> str:
    return subprocess.run(
        ["xdotool", "getmouselocation"],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    ).stdout


# R-ATTACH-5, R-TAKEOVER-1, R-TAKEOVER-2, R-TAKEOVER-5, R-TAKEOVER-9,
# R-TAKEOVER-12, R-TAKEOVER-14
def test_own_input_pauses_actions_but_the_agents_does_not(
    gnome: str,
    devices: XvfbDevices,
    start: Callable[[], tuple[int, int]],
    tmp_path: Path,
) -> None:
    with serving(gnome, FakeLogind((GNOME,), elsewhere="3")):
        pid, terminal = start()
        assert not (tmp_path / "observing").exists()
        # The user still holds a key when approving.
        devices.key(A_KEY, True)
        (tmp_path / "approve").touch()
        output = read_terminal(terminal, b"Actions resuming")
        assert b"Attached:" in output and b"will not pause" not in output
        client = Client(tmp_path / "session")
        assert blocked_state(client) == "resuming"
        released = time.monotonic()
        devices.key(A_KEY, False)
        output = read_terminal(terminal, b"Actions enabled")
        assert time.monotonic() - released >= 1
        assert b"paused" not in output

        # The agent's own input reaches the X server, and is not a takeover.
        act(tmp_path, "move", "300", "200")
        assert "x:300 y:200" in moved_to()
        act(tmp_path, "click", "310", "210")
        act(tmp_path, "scroll", "310", "210", "down", "--ticks", "2")
        act(tmp_path, "key", "ctrl+a")
        act(tmp_path, "type", "hello")
        act(tmp_path, "drag", "100", "100", "400", "300", "--duration", "1")
        assert blocked_state(client) is None

        dragging = framewisp_command(
            tmp_path, "drag", "100", "100", "500", "400", "--duration", "20"
        )
        try:
            deadline = time.monotonic() + 5
            while "button[1]=down" not in pointer():
                assert time.monotonic() < deadline, "The drag did not start"
                time.sleep(0.01)
            began = time.monotonic()
            devices.move(40, 0)
            _, stderr = dragging.communicate(timeout=5)
            assert time.monotonic() - began < 2
        finally:
            if dragging.poll() is None:
                dragging.kill()
                dragging.wait(timeout=5)
        assert "This drag action was cancelled" in stderr
        assert "Actions are paused because the user used the desktop" in stderr
        assert "=down" not in pointer()
        output = read_terminal(terminal, b"Actions paused")
        # Only the physical motion paused them.
        assert output.count(b"Actions ") == 1
        # The pause ends after 5 seconds without physical input.
        time.sleep(3)
        read_terminal(terminal, b"Actions enabled")
        act(tmp_path, "move", "50", "60")
        assert "x:50 y:60" in moved_to()
        os.kill(pid, signal.SIGINT)
        assert finish(pid) == 0


# R-TAKEOVER-10, R-TAKEOVER-13
def test_losing_the_x_server_ends_the_share(
    gnome: str,
    xvfb_server: subprocess.Popen[bytes],
    start: Callable[[], tuple[int, int]],
    tmp_path: Path,
) -> None:
    with serving(gnome, FakeLogind((GNOME,), elsewhere="3")):
        pid, terminal = start()
        (tmp_path / "approve").touch()
        read_terminal(terminal, b"Actions enabled")
        xvfb_server.terminate()
        read_terminal(terminal, b"Physical input can no longer be observed")
        assert finish(pid) == 1


# R-TAKEOVER-14
def test_unverified_desktop_falls_back_before_attaching(
    gnome: str,
    devices: XvfbDevices,
    start: Callable[[], tuple[int, int]],
    tmp_path: Path,
) -> None:
    # $DISPLAY names another X server than the login session's.
    with serving(gnome, FakeLogind((replace(GNOME, vt=3),), elsewhere="3")):
        pid, terminal = start()
        (tmp_path / "approve").touch()
        output = read_terminal(terminal, b"Actions enabled").decode()
        warning = output.index("will not pause agent actions")
        assert warning < output.index("Attached:")
        assert (
            "press Enter here" in output
            and "not the desktop on virtual terminal 3" in output
        )
        devices.key(A_KEY, True)
        devices.key(A_KEY, False)
        assert blocked_state(Client(tmp_path / "session")) is None
        # The manual fallback works.
        os.write(terminal, b"\n")
        read_terminal(terminal, b"Actions suspended")
        os.kill(pid, signal.SIGINT)
        assert finish(pid) == 0


# R-ATTACH-13, R-TAKEOVER-14
def test_unnamed_virtual_terminal_falls_back_and_locking_still_stops(
    gnome: str, start: Callable[[], tuple[int, int]], tmp_path: Path
) -> None:
    logind = FakeLogind((GNOME,), elsewhere="3", vt_type=None)
    with serving(gnome, logind):
        pid, terminal = start()
        (tmp_path / "approve").touch()
        output = read_terminal(terminal, b"Actions enabled").decode()
        assert "names no virtual terminal" in output
        assert "will not stop this desktop share" not in output
        assert output.index("will not pause agent actions") < output.index("Attached:")
        logind.sessions = (replace(GNOME, locked=True),)
        changed(logind, "3", LockedHint=GLib.Variant("b", True))
        read_terminal(terminal, b"Stopped sharing: Your login session is locked.")
        assert finish(pid) == 0


def observed(
    tmp_path: Path, address: str, logind: FakeLogind
) -> XorgPhysicalInput | RemoteReports | Unavailable:
    with serving(address, logind):
        watch = watch_login_session(Event(), tmp_path)
        assert isinstance(watch, LoginSessionWatch), watch
        try:
            return observe_desktop(watch, lambda: False)
        finally:
            watch.close()


# R-TAKEOVER-14
def test_own_login_sessions_server_is_observed(gnome: str, tmp_path: Path) -> None:
    source = observed(tmp_path, gnome, FakeLogind((GNOME,), elsewhere="3"))
    assert isinstance(source, XorgPhysicalInput), source
    with source:
        assert isinstance(source.read(), InputSample)


# R-TAKEOVER-14
@pytest.mark.parametrize(
    ("login", "vt_type", "reason"),
    [
        (replace(GNOME, uid=UID + 1), "u", "another user"),
        (replace(GNOME, remote=True), "u", "is remote"),
        # A second seat has no virtual terminal, so logind gives 0.
        (replace(GNOME, seat="seat1", vt=None), "u", "names no virtual terminal"),
        (GNOME, None, "names no virtual terminal"),
        (GNOME, "i", "names no virtual terminal"),
        (replace(GNOME, vt=3), "u", "not the desktop on virtual terminal 3"),
    ],
    ids=["other-user", "remote", "zero-vt", "missing-vt", "bad-vt", "other-vt"],
)
def test_other_desktops_are_not_observed(
    gnome: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    login: LoginSession,
    vt_type: str | None,
    reason: str,
) -> None:
    refuse_selection(monkeypatch)
    logind = FakeLogind((login,), elsewhere="3", vt_type=vt_type)
    result = observed(tmp_path, gnome, logind)
    assert isinstance(result, Unavailable)
    assert reason in result.reason


# R-TAKEOVER-14
def test_a_server_on_no_virtual_terminal_is_not_observed(
    xvfb_display: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As a nested or virtual server, even one in the same login session.
    refuse_selection(monkeypatch)
    result = XorgPhysicalInput.open(vt=2)
    assert isinstance(result, Unavailable)
    assert "not the desktop" in result.reason


# R-TAKEOVER-14
@pytest.mark.parametrize(
    ("name", "value", "reason"),
    [
        ("XDG_CURRENT_DESKTOP", "KDE", "only on GNOME on Xorg"),
        ("XDG_SESSION_TYPE", "wayland", "only on GNOME on Xorg"),
        # Forwarded by ssh.
        ("DISPLAY", "localhost:10.0", "not name an X server on this computer"),
    ],
)
def test_only_local_gnome_on_xorg_is_observed(
    gnome: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
    reason: str,
) -> None:
    monkeypatch.setenv(name, value)

    def opened(*_: object, **__: object) -> None:
        raise AssertionError("Connected to the X server")

    monkeypatch.setattr(XorgPhysicalInput, "open", opened)
    result = observed(tmp_path, gnome, FakeLogind((GNOME,), elsewhere="3"))
    assert isinstance(result, Unavailable)
    assert reason in result.reason


# R-TAKEOVER-14
def test_unknown_login_session_is_not_observed(gnome: str) -> None:
    result = observe_desktop(None, lambda: False)
    assert isinstance(result, Unavailable)
    assert "cannot tell which login session" in result.reason


def refuse_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail if any input is requested from the X server."""

    def select(**_: object) -> None:
        raise AssertionError("Asked the X server for input")

    monkeypatch.setattr(xinput, "XISelectEvents", select)
