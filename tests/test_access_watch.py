"""Cut off clients that lose access, against a fake logind on a private bus."""

# pyright: reportMissingModuleSource=false

import os
import signal
import socket
import time
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import NoReturn

import pytest
from gi.repository import Gio, GLib
from test_activity_access import (
    DESKTOP,
    OTHER_SEAT,
    UID,
    FakeLogind,
    needs_pidfd,
    peer,
    serving,
    system_bus,
)
from test_seat_clients import WAIT, SimulatedDevices

from framewisp import access_watch
from framewisp.access_watch import AccessWatch, watch_access
from framewisp.activity import ReportSample
from framewisp.activity_access import (
    LOGIND,
    MANAGER,
    MANAGER_PATH,
    SESSION,
    Eligible,
    Ineligible,
)
from framewisp.activity_transport import RemoteReports
from framewisp.physical_input import Unavailable

pytestmark = needs_pidfd
ACCESS = Eligible(uid=UID, login_session=DESKTOP.path, seat=DESKTOP.seat)
NEVER = 3600.0
Announce = Callable[[FakeLogind, str], None]


class Service:
    """An activity service with simulated devices, whose clients are this process."""

    def __init__(self, threads: ThreadPoolExecutor) -> None:
        self._threads = threads
        self._clients: list[socket.socket] = []
        self.opened: list[SimulatedDevices] = []
        self.lost: list[str] = []
        self.was_lost = Event()
        started = watch_access(self._open, self._on_lost)
        assert isinstance(started, AccessWatch)
        self.watch = started

    def _open(self, _seat: str) -> SimulatedDevices:
        self.opened.append(SimulatedDevices())
        return self.opened[-1]

    def _on_lost(self, reason: str) -> None:
        self.lost.append(reason)
        self.was_lost.set()

    def serve(self, sock: socket.socket) -> Future[str]:
        return self._threads.submit(self.watch.clients.serve, sock)

    def serve_silent(self, sock: socket.socket) -> Future[str]:
        """Serve a client that asks for nothing, and wait until it has its seat."""
        opened = len(self.opened)
        ended = self.serve(sock)
        deadline = time.monotonic() + WAIT
        while len(self.opened) == opened:
            assert time.monotonic() < deadline
            time.sleep(0.001)
        return ended

    def connect(self) -> tuple[RemoteReports, Future[str]]:
        client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self._clients.append(client)
        return RemoteReports(client), self.serve(server)

    def attach(self) -> tuple[RemoteReports, Future[str]]:
        """Connect a client that the service accepts and answers."""
        reports, ended = self.connect()
        assert isinstance(reports.read(), ReportSample)
        return reports, ended

    def refusal(self) -> str:
        """Connect a client that the service refuses, and return why."""
        opened = len(self.opened)
        reports, ended = self.connect()
        reason = ended.result(WAIT)
        assert isinstance(reports.read(), Unavailable)
        assert len(self.opened) == opened
        return reason

    def close(self) -> None:
        self.watch.close()
        for client in self._clients:
            client.close()


@contextmanager
def running() -> Generator[Service]:
    with ThreadPoolExecutor(max_workers=8) as threads:
        service = Service(threads)
        try:
            yield service
        finally:
            service.close()


@pytest.fixture
def address(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    with system_bus(tmp_path) as address:
        monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", address)
        yield address


@pytest.fixture
def signals_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not check clients again, so that only signals can cut them off."""
    monkeypatch.setattr(access_watch, "CHECK_INTERVAL", NEVER)


@pytest.fixture
def checks_often(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access_watch, "CHECK_INTERVAL", 0.05)


@pytest.fixture
def logind(address: str) -> Iterator[FakeLogind]:
    """A fake logind that places this process in the DESKTOP login session."""
    logind = FakeLogind((DESKTOP, OTHER_SEAT), session_pids={os.getpid(): DESKTOP.id})
    with serving(address, logind):
        yield logind


def emit(logind: FakeLogind, path: str, interface: str, name: str, value: str) -> None:
    """Emit a signal with parameters in GVariant text format."""
    assert logind.bus is not None
    logind.bus.emit_signal(
        None, path, interface, name, GLib.Variant.parse(None, value, None, None)
    )


def lock(logind: FakeLogind, path: str) -> None:
    emit(logind, path, SESSION, "Lock", "@() ()")


def changed(name: str, value: str) -> Announce:
    def announce(logind: FakeLogind, path: str) -> None:
        values = f"('{SESSION}', {{'{name}': <{value}>}}, @as [])"
        emit(
            logind, path, "org.freedesktop.DBus.Properties", "PropertiesChanged", values
        )

    return announce


LOCKED = changed("LockedHint", "true")
UNLOCKED = changed("LockedHint", "false")


def removed(logind: FakeLogind, path: str) -> None:
    emit(logind, MANAGER_PATH, MANAGER, "SessionRemoved", f"('x', objectpath '{path}')")


def sleep(logind: FakeLogind, sleeping: bool) -> None:
    value = f"({str(sleeping).lower()},)"
    emit(logind, MANAGER_PATH, MANAGER, "PrepareForSleep", value)


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
@pytest.mark.parametrize(
    "announce",
    [changed("LockedHint", "true"), changed("Active", "false"), removed],
    ids=["locked", "inactive", "removed"],
)
def test_signals_cut_off_only_their_login_session(
    logind: FakeLogind, announce: Announce
) -> None:
    with peer() as (connection, child), running() as service:
        logind.session_pids[child.pid] = OTHER_SEAT.id
        reports, ended = service.attach()
        other = service.serve_silent(connection.dup())
        # logind still reports both login sessions as present.
        announce(logind, OTHER_SEAT.path)
        assert other.result(WAIT) == "The client ended the connection."
        assert isinstance(reports.read(), ReportSample)
        assert not ended.done()
        announce(logind, DESKTOP.path)
        assert ended.result(WAIT) == "The client ended the connection."
        assert isinstance(reports.read(), Unavailable)
        assert all(devices.closed.is_set() for devices in service.opened)
        # It may connect again, as logind reports its login session as present.
        service.attach()
        assert not service.lost


def attach_once_allowed(service: Service) -> None:
    deadline = time.monotonic() + WAIT
    while isinstance(service.connect()[0].read(), Unavailable):
        assert time.monotonic() < deadline


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
@pytest.mark.parametrize("cleared_by", [UNLOCKED, removed])
def test_lock_request_refuses_its_login_session_until_unlocked(
    logind: FakeLogind, cleared_by: Announce
) -> None:
    with peer() as (connection, child), running() as service:
        logind.session_pids[child.pid] = OTHER_SEAT.id
        other = service.serve_silent(connection.dup())
        _, ended = service.attach()
        # logind reports the login session as unlocked throughout.
        lock(logind, DESKTOP.path)
        ended.result(WAIT)
        assert "asked to lock" in service.refusal()
        assert not other.done()

        emit(logind, DESKTOP.path, SESSION, "Unlock", "@() ()")
        changed("Active", "true")(logind, DESKTOP.path)
        LOCKED(logind, DESKTOP.path)
        cleared_by(logind, OTHER_SEAT.path)
        # The service handles signals in order, so then it has handled those above.
        removed(logind, OTHER_SEAT.path)
        other.result(WAIT)
        assert "asked to lock" in service.refusal()

        cleared_by(logind, DESKTOP.path)
        attach_once_allowed(service)


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
@pytest.mark.parametrize(
    "before",
    [
        (lock,),
        # The unlock of an earlier lock is reported only after the next request.
        (LOCKED, lock),
        (lock, LOCKED, lock),
        # A repeated request, before the desktop locked.
        (lock, lock),
    ],
    ids=["unseen", "unrequested", "requested", "repeated"],
)
def test_unlock_reported_before_the_requested_lock_admits_no_one(
    logind: FakeLogind, before: tuple[Announce, ...]
) -> None:
    with peer() as (connection, child), running() as service:
        logind.session_pids[child.pid] = OTHER_SEAT.id
        other = service.serve_silent(connection.dup())
        for announce in (*before, UNLOCKED):
            announce(logind, DESKTOP.path)
        # The service handles signals in order, so then it has handled those above.
        removed(logind, OTHER_SEAT.path)
        other.result(WAIT)
        assert "asked to lock" in service.refusal()

        LOCKED(logind, DESKTOP.path)
        UNLOCKED(logind, DESKTOP.path)
        attach_once_allowed(service)


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
def test_logind_restart_refuses_only_older_login_sessions(logind: FakeLogind) -> None:
    logind.began = {DESKTOP.id: 999, OTHER_SEAT.id: 1001}
    with running() as service:
        assert "logind restarted" in service.refusal()
        logind.session_pids[os.getpid()] = OTHER_SEAT.id
        service.attach()


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
@pytest.mark.parametrize("unset", [0, 2**64 - 1])
def test_unknown_start_times_admit_no_one(logind: FakeLogind, unset: int) -> None:
    with running() as service:
        logind.began = {DESKTOP.id: unset}
        assert "no valid TimestampMonotonic" in service.refusal()
        logind.began = {}
        service.attach()
    logind.started = unset
    started = watch_access(lambda _: Unavailable(""), lambda _: None)
    assert isinstance(started, Unavailable)
    assert "no valid ExecMainStartTimestampMonotonic" in started.reason


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
def test_returning_signals_cut_off_no_one(logind: FakeLogind) -> None:
    with running() as service:
        reports, _ = service.attach()
        changed("Active", "true")(logind, DESKTOP.path)
        changed("LockedHint", "false")(logind, DESKTOP.path)
        changed("IdleHint", "true")(logind, DESKTOP.path)
        sleep(logind, False)
        for _ in range(20):
            time.sleep(0.01)
            assert isinstance(reports.read(), ReportSample)


# R-ACTIVITY-10
@pytest.mark.usefixtures("checks_often")
def test_login_session_that_is_closing_loses_access(logind: FakeLogind) -> None:
    with running() as service:
        _, ended = service.attach()
        logind.sessions = (replace(DESKTOP, state="closing"), OTHER_SEAT)
        ended.result(WAIT)
        assert "has ended" in service.refusal()


# R-ACTIVITY-10
@pytest.mark.usefixtures("checks_often")
def test_second_graphical_login_ends_access_through_the_service_manager(
    address: str,
) -> None:
    text = replace(OTHER_SEAT, type="tty")
    logind = FakeLogind((DESKTOP, text), user_pids={os.getpid(): UID})
    with serving(address, logind), running() as service:
        reports, ended = service.attach()
        time.sleep(0.2)
        assert isinstance(reports.read(), ReportSample)
        logind.sessions = (DESKTOP, OTHER_SEAT)
        ended.result(WAIT)
        assert "2 graphical login sessions" in service.refusal()


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
def test_sleep_ends_access_until_the_computer_wakes(logind: FakeLogind) -> None:
    with running() as service:
        _, ended = service.attach()
        sleep(logind, True)
        ended.result(WAIT)
        assert service.refusal() == "the computer is preparing to sleep"
        sleep(logind, False)
        attach_once_allowed(service)
        assert not service.lost


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
def test_starting_before_sleep_refuses_clients(logind: FakeLogind) -> None:
    logind.preparing_for_sleep = True
    with running() as service:
        assert service.refusal() == "the computer is preparing to sleep"


# R-ACTIVITY-10
def test_does_not_start_without_logind_or_bus(
    address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_: object) -> NoReturn:
        raise AssertionError

    assert isinstance(watch_access(refuse, refuse), Unavailable)
    monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", "unix:path=/nonexistent")
    assert isinstance(watch_access(refuse, refuse), Unavailable)


def release_name(logind: FakeLogind) -> None:
    """Leave the bus as logind does when it stops."""
    assert logind.bus is not None
    logind.bus.call(
        "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
        "ReleaseName", GLib.Variant("(s)", (LOGIND,)), None,
        Gio.DBusCallFlags.NONE, 5000, None, None, None,
    )  # fmt: skip


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
def test_losing_logind_ends_access_for_good(logind: FakeLogind) -> None:
    with running() as service:
        _, ended = service.attach()
        release_name(logind)
        ended.result(WAIT)
        assert service.was_lost.wait(WAIT)
        assert service.refusal() == "logind stopped."
        sleep(logind, False)
        assert service.refusal() == "logind stopped."
    assert service.lost == ["logind stopped."]


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
# The fake logind cannot close its lost connection either.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_losing_the_bus_ends_access_for_good(logind: FakeLogind) -> None:
    with running() as service:
        _, ended = service.attach()
        assert logind.bus is not None
        (daemon,) = logind.bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "GetConnectionUnixProcessID", GLib.Variant("(s)", ("org.freedesktop.DBus",)),
            None, Gio.DBusCallFlags.NONE, 5000, None,
        ).unpack()  # fmt: skip
        os.kill(daemon, signal.SIGKILL)
        ended.result(WAIT)
        assert service.was_lost.wait(WAIT)
        assert service.refusal() == "Lost the system bus."
    assert service.lost == ["Lost the system bus."]


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
@pytest.mark.parametrize("passed", [0, 1])
@pytest.mark.parametrize("cause", ["logind", "sleep", "lock", "stale unlock"])
def test_check_that_passes_after_access_ended_admits_no_one(
    logind: FakeLogind, monkeypatch: pytest.MonkeyPatch, passed: int, cause: str
) -> None:
    """End access while a connection's first or second check is in flight."""
    checking, answer = Event(), Event()
    # The checks of a client on another seat, then those of the connection.
    other = replace(ACCESS, login_session=OTHER_SEAT.path, seat=OTHER_SEAT.seat)
    results = [other, other, ACCESS, ACCESS]

    def check(_sock: socket.socket, _bus: object) -> Eligible | Ineligible:
        result = results.pop(0)
        if len(results) == 1 - passed:
            checking.set()
            assert answer.wait(WAIT)
        return result

    def start_time(_bus: object, owner: str, *_: str) -> int:
        return int(owner == LOGIND)

    monkeypatch.setattr(access_watch, "check_peer", check)
    # A logind that stopped could not answer this, which would refuse the connection.
    monkeypatch.setattr(access_watch, "start_time", start_time)
    with running() as service:
        _, other_ended = service.attach()
        _, ended = service.connect()
        assert checking.wait(WAIT)
        if cause == "logind":
            release_name(logind)
        elif cause == "sleep":
            sleep(logind, True)
        else:
            lock(logind, DESKTOP.path)
            if cause == "stale unlock":
                UNLOCKED(logind, DESKTOP.path)
            # Once this ends the other client, the service has handled those above.
            removed(logind, OTHER_SEAT.path)
        other_ended.result(WAIT)
        answer.set()
        ended.result(WAIT)
        assert len(service.opened) == 1


# R-ACTIVITY-10
@pytest.mark.usefixtures("checks_often")
def test_slow_logind_delays_neither_reports_nor_signals(logind: FakeLogind) -> None:
    with running() as service:
        reports, ended = service.attach()
        asked, answer = Event(), Event()

        def stall() -> None:
            asked.set()
            answer.wait(WAIT)

        logind.on_lookup = stall
        try:
            assert asked.wait(WAIT)
            for _ in range(20):
                start = time.monotonic()
                assert isinstance(reports.read(), ReportSample)
                assert time.monotonic() - start < 0.5
            lock(logind, DESKTOP.path)
            ended.result(WAIT / 2)
            assert not answer.is_set()
        finally:
            answer.set()


# R-ACTIVITY-10
@pytest.mark.usefixtures("checks_often")
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_failing_to_check_clients_ends_access_for_good(
    logind: FakeLogind, monkeypatch: pytest.MonkeyPatch
) -> None:
    with running() as service:
        _, ended = service.attach()

        def fail(_sock: socket.socket, _bus: object) -> Eligible | Ineligible:
            raise RuntimeError("bug")

        monkeypatch.setattr(access_watch, "check_peer", fail)
        ended.result(WAIT)
        assert service.was_lost.wait(WAIT)
        assert service.refusal() == service.lost[0]


# R-ACTIVITY-10
@pytest.mark.usefixtures("signals_only")
def test_closing_cuts_off_clients_without_reporting_a_loss(logind: FakeLogind) -> None:
    with running() as service:
        _, ended = service.attach()
        service.watch.close()
        ended.result(WAIT)
        assert service.refusal() == "the activity service is stopping"
    assert not service.lost
