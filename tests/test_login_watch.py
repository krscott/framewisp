"""Check that leaving the login session ends a desktop share, against a fake logind."""

# pyright: reportMissingModuleSource=false

import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
import test_attach
from gi.repository import GLib
from test_activity_access import (
    DESKTOP,
    SERVICE_MANAGER,
    SSH,
    UID,
    FakeLogind,
    serving,
    session_path,
    system_bus,
)
from test_attach import read_terminal, wait_file

from framewisp.activity_access import MANAGER, MANAGER_PATH, SESSION, LoginSession
from framewisp.login_watch import (
    AWAY,
    LoginSessionWatch,
    Unwatched,
    watch_login_session,
)
from framewisp.portal import dispatch_events

# test_attach's runner script with a stand-in portal.
RUNNER: str = test_attach._SERVER  # pyright: ignore[reportPrivateUsage]
PROPERTIES = "org.freedesktop.DBus.Properties"
OTHER = replace(DESKTOP, id="7", path=session_path("7"), seat="seat1")


@pytest.fixture
def address(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    with system_bus(tmp_path) as address:
        monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", address)
        yield address


def changed(logind: FakeLogind, login_id: str, **values: GLib.Variant) -> None:
    """Announce that a login session's properties changed, as logind does."""
    assert logind.bus is not None
    logind.bus.emit_signal(
        None,
        session_path(login_id),
        PROPERTIES,
        "PropertiesChanged",
        GLib.Variant("(sa{sv}as)", (SESSION, values, [])),
    )


def emit(
    logind: FakeLogind, path: str, interface: str, name: str, *values: GLib.Variant
) -> None:
    assert logind.bus is not None
    parameters = GLib.Variant.new_tuple(*values) if values else None
    logind.bus.emit_signal(None, path, interface, name, parameters)


def until(stop: Event, timeout: float = 5) -> bool:
    """Dispatch the watch's signals and timers until `stop` is set."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        dispatch_events()
        if stop.wait(0.01):
            return True
    return False


def watch(tmp_path: Path, stop: Event) -> LoginSessionWatch:
    result = watch_login_session(stop, tmp_path)
    assert isinstance(result, LoginSessionWatch), result
    return result


def ask_to_lock(logind: FakeLogind, runtime: Path) -> None:
    emit(logind, session_path("3"), SESSION, "Lock")


def lock(logind: FakeLogind, runtime: Path) -> None:
    logind.sessions = (replace(DESKTOP, locked=True), OTHER)
    changed(logind, "3", LockedHint=GLib.Variant("b", True))


def switch(logind: FakeLogind, runtime: Path) -> None:
    logind.sessions = (replace(DESKTOP, state="online"), OTHER)
    changed(logind, "3", Active=GLib.Variant("b", False))


def close(logind: FakeLogind, runtime: Path) -> None:
    # logind changes State without a signal.
    logind.sessions = (replace(DESKTOP, state="closing"), OTHER)


def remove(logind: FakeLogind, runtime: Path) -> None:
    emit(
        logind,
        MANAGER_PATH,
        MANAGER,
        "SessionRemoved",
        GLib.Variant("s", "3"),
        GLib.Variant("o", session_path("3")),
    )


def sleep(logind: FakeLogind, runtime: Path) -> None:
    emit(logind, MANAGER_PATH, MANAGER, "PrepareForSleep", GLib.Variant("b", True))


def cosmic_lock(logind: FakeLogind, runtime: Path) -> None:
    (runtime / "cosmic-greeter-3.lock").touch()


# R-ATTACH-13
@pytest.mark.parametrize(
    ("leave", "reason"),
    [
        (ask_to_lock, "Your login session was asked to lock."),
        (lock, "Your login session is locked."),
        (switch, "Your login session is not the active one on its seat."),
        (close, "Your login session has ended."),
        (remove, "Your login session has ended."),
        (sleep, "The computer is preparing to sleep."),
        (
            cosmic_lock,
            "Your login session is locked: {runtime}/cosmic-greeter-3.lock exists.",
        ),
    ],
)
def test_leaving_the_login_session_stops(
    address: str,
    tmp_path: Path,
    leave: Callable[[FakeLogind, Path], object],
    reason: str,
) -> None:
    logind = FakeLogind((DESKTOP, OTHER), session_pids={os.getpid(): "3"})
    stop = Event()
    with serving(address, logind):
        login = watch(tmp_path, stop)
        try:
            assert not until(stop, 0.1)
            leave(logind, tmp_path)
            assert until(stop)
        finally:
            login.close()
    assert login.left == reason.format(runtime=tmp_path)


# R-ATTACH-13
def test_other_login_sessions_and_resuming_do_not_stop(
    address: str, tmp_path: Path
) -> None:
    logind = FakeLogind((DESKTOP, OTHER), session_pids={os.getpid(): "3"})
    stop = Event()
    with serving(address, logind):
        login = watch(tmp_path, stop)
        try:
            emit(logind, session_path("7"), SESSION, "Lock")
            logind.sessions = (DESKTOP, replace(OTHER, locked=True, state="closing"))
            changed(logind, "7", LockedHint=GLib.Variant("b", True))
            emit(
                logind,
                MANAGER_PATH,
                MANAGER,
                "SessionRemoved",
                GLib.Variant("s", "7"),
                GLib.Variant("o", session_path("7")),
            )
            emit(
                logind,
                MANAGER_PATH,
                MANAGER,
                "PrepareForSleep",
                GLib.Variant("b", False),
            )
            (tmp_path / "cosmic-greeter-7.lock").touch()
            # Outlast a read of the login session's State.
            assert not until(stop, 1.5)
        finally:
            login.close()
    assert login.left is None


# R-ATTACH-13
@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"LockedHint": GLib.Variant("b", True)}, AWAY["locked"]),
        ({"Active": GLib.Variant("b", False)}, AWAY["inactive"]),
    ],
)
def test_leaving_and_returning_before_a_read_stops(
    address: str, tmp_path: Path, values: dict[str, GLib.Variant], reason: str
) -> None:
    """The signal counts even when the user is back before a read."""
    logind = FakeLogind((DESKTOP,), session_pids={os.getpid(): "3"})
    stop = Event()
    with serving(address, logind):
        login = watch(tmp_path, stop)
        try:
            changed(logind, "3", **values)
            assert until(stop)
        finally:
            login.close()
    assert login.left == reason


# R-ATTACH-13
def test_a_tty_started_desktop_is_watched(address: str, tmp_path: Path) -> None:
    """Compositors started from a text login run in a seated tty login session."""
    logind = FakeLogind(
        (replace(DESKTOP, type="tty"),), session_pids={os.getpid(): "3"}
    )
    stop = Event()
    with serving(address, logind):
        login = watch(tmp_path, stop)
        try:
            emit(logind, session_path("3"), SESSION, "Lock")
            assert until(stop)
        finally:
            login.close()
    assert login.left == "Your login session was asked to lock."


# R-ATTACH-13
def test_an_earlier_stop_keeps_its_reason(address: str, tmp_path: Path) -> None:
    logind = FakeLogind((DESKTOP,), session_pids={os.getpid(): "3"})
    stop = Event()
    with serving(address, logind):
        login = watch(tmp_path, stop)
        try:
            stop.set()
            emit(logind, session_path("3"), SESSION, "Lock")
            until(Event(), 0.2)
            cosmic_lock(logind, tmp_path)
            login.check()
        finally:
            login.close()
    assert login.left is None


# R-ATTACH-13
@pytest.mark.parametrize("state", ["active", "online"])
def test_a_signal_during_a_check_gives_the_reason(
    address: str, tmp_path: Path, state: str
) -> None:
    logind = FakeLogind((DESKTOP,), session_pids={os.getpid(): "3"})
    stop = Event()
    with serving(address, logind):
        login = watch(tmp_path, stop)
        try:
            # The signal precedes logind's reply on the same connection, and
            # only the check dispatches it.
            logind.sessions = (replace(DESKTOP, state=state),)
            sleep(logind, tmp_path)
            login.check()
        finally:
            login.close()
    assert stop.is_set()
    assert login.left == "The computer is preparing to sleep."


# R-ATTACH-13
def test_terminal_in_service_manager_watches_the_users_desktop(
    address: str, tmp_path: Path
) -> None:
    logind = FakeLogind((SERVICE_MANAGER, DESKTOP, SSH), user_pids={os.getpid(): UID})
    stop = Event()
    with serving(address, logind):
        login = watch(tmp_path, stop)
        try:
            emit(logind, session_path("3"), SESSION, "Lock")
            assert until(stop)
        finally:
            login.close()
    assert login.left == "Your login session was asked to lock."


# R-ATTACH-13
@pytest.mark.parametrize(
    ("login", "locker", "reason"),
    [
        (replace(DESKTOP, locked=True), False, "Your login session is locked."),
        (
            replace(DESKTOP, state="online"),
            False,
            "Login session 3 is not the active one on its seat; "
            "run this from a terminal on the current desktop.",
        ),
        (
            replace(DESKTOP, state="closing"),
            False,
            "Login session 3 has ended; run this from a terminal "
            "on the current desktop.",
        ),
        (
            DESKTOP,
            True,
            "Your login session is locked: {runtime}/cosmic-greeter-3.lock exists.",
        ),
    ],
    ids=["locked", "inactive", "closing", "cosmic"],
)
def test_away_at_start_refuses(
    address: str, tmp_path: Path, login: LoginSession, locker: bool, reason: str
) -> None:
    if locker:
        (tmp_path / "cosmic-greeter-3.lock").touch()
    logind = FakeLogind((login,), session_pids={os.getpid(): "3"})
    with serving(address, logind), pytest.raises(RuntimeError) as refusal:
        watch_login_session(Event(), tmp_path)
    assert str(refusal.value) == reason.format(runtime=tmp_path)


# R-ATTACH-13
@pytest.mark.parametrize(
    ("logind", "reason"),
    [
        (FakeLogind((SSH,), session_pids={os.getpid(): "4"}), "has no desktop"),
        (
            FakeLogind((DESKTOP, OTHER), user_pids={os.getpid(): UID}),
            "2 graphical login sessions",
        ),
        (FakeLogind((DESKTOP,)), "no login session"),
    ],
    ids=["ssh", "ambiguous", "unplaced"],
)
def test_unknown_desktop_still_stops_for_sleep(
    address: str, tmp_path: Path, logind: FakeLogind, reason: str
) -> None:
    stop = Event()
    with serving(address, logind):
        result = watch_login_session(stop, tmp_path)
        assert isinstance(result, Unwatched)
        assert reason in result.reason
        assert result.sleep is not None
        try:
            # No login session is guessed, so none of their events count.
            for login in logind.sessions:
                emit(logind, login.path, SESSION, "Lock")
                changed(logind, login.id, LockedHint=GLib.Variant("b", True))
                emit(
                    logind,
                    MANAGER_PATH,
                    MANAGER,
                    "SessionRemoved",
                    GLib.Variant("s", login.id),
                    GLib.Variant("o", login.path),
                )
                (tmp_path / f"cosmic-greeter-{login.id}.lock").touch()
            emit(
                logind,
                MANAGER_PATH,
                MANAGER,
                "PrepareForSleep",
                GLib.Variant("b", False),
            )
            assert not until(stop, 0.5)
            result.sleep.check()
            assert not stop.is_set()
            sleep(logind, tmp_path)
            assert until(stop)
        finally:
            result.sleep.close()
    assert result.sleep.left == "The computer is preparing to sleep."
    assert result.sleep.bus.is_closed()


# R-ATTACH-13
@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
def test_losing_the_system_bus_stops(address: str, tmp_path: Path, known: bool) -> None:
    session_pids = {os.getpid(): "3"} if known else {}
    logind = FakeLogind((DESKTOP,), session_pids=session_pids)
    stop = Event()
    with serving(address, logind):
        result = watch_login_session(stop, tmp_path)
        login = result.sleep if isinstance(result, Unwatched) else result
        assert login is not None
        assert isinstance(result, LoginSessionWatch) == known
        try:
            # Closing the connection emits its "closed" signal, as losing the
            # bus does.
            login.bus.close_sync(None)
            assert until(stop)
        finally:
            login.close()
    assert (
        login.left
        == "Lost the system bus, so framewisp can no longer hear from logind."
    )


# R-ATTACH-13
def test_without_system_bus_is_unwatched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", f"unix:path={tmp_path}/missing")
    result = watch_login_session(Event(), tmp_path)
    assert isinstance(result, Unwatched)
    assert result.reason.startswith("cannot connect to the system bus")
    assert result.sleep is None


# R-ATTACH-13
def test_without_logind_is_unwatched(address: str, tmp_path: Path) -> None:
    result = watch_login_session(Event(), tmp_path)
    assert isinstance(result, Unwatched)
    assert result.reason.startswith("cannot query logind")
    assert result.sleep is None


# R-ATTACH-13
def test_losing_logind_stops(address: str, tmp_path: Path) -> None:
    logind = FakeLogind((DESKTOP,), session_pids={os.getpid(): "3"})
    stop = Event()
    with serving(address, logind):
        login = watch(tmp_path, stop)
    try:
        assert until(stop)
    finally:
        login.close()
    assert login.left is not None
    assert login.left.startswith("Cannot check your login session for locks")


@pytest.fixture
def runtime_dir(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    # Unix socket paths are short, so the runtime directory cannot be in tmp_path.
    with tempfile.TemporaryDirectory(prefix="fw-login-", dir="/tmp") as directory:
        monkeypatch.setenv("XDG_RUNTIME_DIR", directory)
        # Never send X11 releases to the developer's real display.
        monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
        monkeypatch.setenv("WAYLAND_DISPLAY", "framewisp-test-unused")
        yield Path(directory)


def start_runner(tmp_path: Path, teaching: bool) -> subprocess.Popen[str]:
    if teaching:
        (tmp_path / "teach").touch()
    return subprocess.Popen(
        [sys.executable, "-c", RUNNER, str(tmp_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


# R-ATTACH-13
@pytest.mark.parametrize("teaching", [False, True], ids=["attached", "teaching"])
@pytest.mark.parametrize(
    ("elsewhere", "vt_type", "leave", "warning", "reason"),
    [
        ("3", "u", lock, None, "Your login session is locked."),
        # Watching a login session does not need its virtual terminal.
        ("3", None, lock, None, "Your login session is locked."),
        # The runner is in no login session, and so its desktop is unknown.
        (
            None,
            "u",
            sleep,
            "Locking the screen or switching users will not stop this desktop "
            "share: the process is in no login session",
            "The computer is preparing to sleep.",
        ),
    ],
    ids=["lock", "lock-no-vt", "sleep-unknown-desktop"],
)
def test_leaving_stops_a_desktop_share(
    address: str,
    runtime_dir: Path,
    tmp_path: Path,
    teaching: bool,
    elsewhere: str | None,
    vt_type: str | None,
    leave: Callable[[FakeLogind, Path], object],
    warning: str | None,
    reason: str,
) -> None:
    logind = FakeLogind((DESKTOP,), elsewhere=elsewhere, vt_type=vt_type)
    with serving(address, logind):
        runner = start_runner(tmp_path, teaching)
        try:
            wait_file(tmp_path / "waiting")
            (tmp_path / "approve").touch()
            assert runner.stdout is not None
            ready = b"Teaching session ready:" if teaching else b"Attached:"
            read_terminal(runner.stdout.fileno(), ready)
            leave(logind, runtime_dir)
            stdout, stderr = runner.communicate(timeout=5)
        finally:
            if runner.poll() is None:
                runner.kill()
            runner.wait(timeout=5)
    assert runner.returncode == 0, stderr
    if warning is None:
        assert "will not stop this desktop share" not in stderr
    else:
        assert warning in stderr
    assert f"Stopped sharing: {reason}" in stderr
    assert stdout.endswith("Your apps and desktop are still running.\n")
    assert not (tmp_path / "session/session.json").exists()
    if teaching:
        lesson = json.loads((tmp_path / "lesson/lesson.json").read_text())
        assert lesson["status"] == "complete"


# R-ATTACH-13
@pytest.mark.parametrize("teaching", [False, True], ids=["attached", "teaching"])
@pytest.mark.parametrize(
    ("leave", "reason"),
    [
        (
            cosmic_lock,
            "Your login session is locked: {runtime}/cosmic-greeter-3.lock exists.",
        ),
        (close, "Your login session has ended."),
        # logind exits.
        (None, "Cannot check your login session for locks: "),
    ],
    ids=["cosmic", "closing", "lost-logind"],
)
def test_leaving_without_a_signal_before_approval_never_starts_the_session(
    address: str,
    runtime_dir: Path,
    tmp_path: Path,
    teaching: bool,
    leave: Callable[[FakeLogind, Path], object] | None,
    reason: str,
) -> None:
    (tmp_path / "no-login-timers").touch()
    logind = FakeLogind((DESKTOP,), elsewhere="3")
    with ExitStack() as services:
        services.enter_context(serving(address, logind))
        runner = start_runner(tmp_path, teaching)
        try:
            wait_file(tmp_path / "waiting")
            if leave is None:
                services.close()
            else:
                leave(logind, runtime_dir)
            (tmp_path / "approve").touch()
            stdout, stderr = runner.communicate(timeout=5)
        finally:
            if runner.poll() is None:
                runner.kill()
            runner.wait(timeout=5)
    assert runner.returncode == 0, stderr
    assert f"Stopped sharing: {reason.format(runtime=runtime_dir)}" in stderr
    assert "Attached:" not in stdout
    # Nor does it observe physical input.
    assert not (tmp_path / "observing").exists()
    assert not (tmp_path / "resumed").exists()
    assert not (tmp_path / "lesson").exists()


# R-ATTACH-13
def test_login_session_ending_while_observing_starts_never_starts_the_session(
    address: str, runtime_dir: Path, tmp_path: Path
) -> None:
    for name in ("no-login-timers", "physical-input", "hold-observing"):
        (tmp_path / name).touch()
    logind = FakeLogind((DESKTOP,), elsewhere="3")
    with serving(address, logind):
        runner = start_runner(tmp_path, False)
        try:
            wait_file(tmp_path / "waiting")
            (tmp_path / "approve").touch()
            wait_file(tmp_path / "observing")
            close(logind, runtime_dir)
            (tmp_path / "hold-observing").unlink()
            stdout, stderr = runner.communicate(timeout=5)
        finally:
            if runner.poll() is None:
                runner.kill()
            runner.wait(timeout=5)
    assert runner.returncode == 0, stderr
    assert "Stopped sharing: Your login session has ended." in stderr
    assert "Attached:" not in stdout
    assert (tmp_path / "source-closed").exists()


# R-ATTACH-13
def test_locked_login_session_never_asks_for_permission(
    address: str, runtime_dir: Path, tmp_path: Path
) -> None:
    logind = FakeLogind((replace(DESKTOP, locked=True),), elsewhere="3")
    with serving(address, logind):
        runner = start_runner(tmp_path, False)
        _, stderr = runner.communicate(timeout=10)
    assert runner.returncode == 1
    assert "Could not share the desktop: Your login session is locked." in stderr
    assert not (tmp_path / "waiting").exists()


# R-ATTACH-13
@pytest.mark.parametrize(
    ("teaching", "queued"),
    [
        (False, "stop-on-approval"),
        (True, "stop-on-approval"),
        (False, "stop-on-resume"),
    ],
)
def test_stop_queued_while_starting_never_starts_the_session(
    runtime_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    teaching: bool,
    queued: str,
) -> None:
    monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", f"unix:path={tmp_path}/no-bus")
    (tmp_path / queued).touch()
    (tmp_path / "physical-input").touch()
    runner = start_runner(tmp_path, teaching)
    try:
        wait_file(tmp_path / "waiting")
        (tmp_path / "approve").touch()
        stdout, stderr = runner.communicate(timeout=5)
    finally:
        if runner.poll() is None:
            runner.kill()
        runner.wait(timeout=5)
    assert runner.returncode == 0, stderr
    assert stdout.endswith(
        "Stopped sharing. Your apps and desktop are still running.\n"
    )
    # Physical input is observed only to resume actions, and never after.
    observed = queued == "stop-on-resume"
    assert (tmp_path / "observing").exists() == observed
    assert (tmp_path / "source-closed").exists() == observed
    assert "Attached:" not in stdout
    assert not (tmp_path / "lesson").exists()
