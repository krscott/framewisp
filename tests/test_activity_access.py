"""Check activity report eligibility against real peers and a fake logind."""

# pyright: reportMissingModuleSource=false

import os
import socket
import subprocess
import sys
import uuid
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Event, Thread

import pytest
from gi.repository import Gio, GLib

from framewisp.access_watch import LOGIND_UNIT, SERVICE, SYSTEMD
from framewisp.activity_access import (
    LOGIND,
    MANAGER,
    MANAGER_PATH,
    SESSION,
    SO_PEERPIDFD,
    USER,
    Eligible,
    Ineligible,
    InLoginSession,
    InServiceManager,
    LoginSession,
    Placement,
    check_peer,
    decide,
)


def session_path(id: str) -> str:
    return f"{MANAGER_PATH}/session/_3{id}"


def user_path(uid: int) -> str:
    return f"{MANAGER_PATH}/user/_{uid}"


UID = os.getuid()
DESKTOP = LoginSession(
    id="3",
    path=session_path("3"),
    uid=UID,
    seat="seat0",
    type="wayland",
    session_class="user",
    remote=False,
    vt=2,
    state="active",
    locked=False,
)
SERVICE_MANAGER = replace(
    DESKTOP,
    id="1",
    path=session_path("1"),
    seat="",
    type="unspecified",
    session_class="manager",
)
SSH = replace(DESKTOP, id="4", path=session_path("4"), seat="", type="tty", remote=True)
OTHER_SEAT = replace(DESKTOP, id="5", path=session_path("5"), seat="seat1")


# R-ACTIVITY-1
@pytest.mark.parametrize(
    "placement",
    [
        InLoginSession(DESKTOP),
        InServiceManager(UID, (SERVICE_MANAGER, DESKTOP, SSH)),
        InServiceManager(UID, (DESKTOP, replace(OTHER_SEAT, state="closing"))),
        # A text console on the same or another seat serves no desktop.
        InServiceManager(UID, (DESKTOP, replace(OTHER_SEAT, type="tty"))),
        InServiceManager(
            UID, (DESKTOP, replace(DESKTOP, id="6", path=session_path("6"), type="tty"))
        ),
    ],
)
def test_eligible(placement: Placement) -> None:
    assert decide(UID, placement) == Eligible(
        uid=UID, login_session=DESKTOP.path, seat="seat0"
    )


# R-ACTIVITY-1
@pytest.mark.parametrize(
    "placement",
    [
        InLoginSession(replace(DESKTOP, uid=UID + 1)),
        InLoginSession(replace(DESKTOP, session_class="greeter")),
        InLoginSession(SERVICE_MANAGER),
        InLoginSession(replace(DESKTOP, remote=True)),
        InLoginSession(replace(DESKTOP, seat="")),
        InLoginSession(replace(DESKTOP, type="tty")),
        InLoginSession(replace(DESKTOP, state="online")),
        InLoginSession(replace(DESKTOP, state="closing")),
        InLoginSession(replace(DESKTOP, locked=True)),
        InServiceManager(UID + 1, (DESKTOP,)),
        InServiceManager(UID, (SERVICE_MANAGER, SSH)),
        InServiceManager(UID, (DESKTOP, OTHER_SEAT)),
        InServiceManager(UID, (DESKTOP, replace(SSH, type="x11"))),
        InServiceManager(UID, (replace(DESKTOP, state="online"),)),
    ],
)
def test_ineligible(placement: Placement) -> None:
    assert isinstance(decide(UID, placement), Ineligible)


@dataclass
class FakeLogind:
    sessions: tuple[LoginSession, ...] = ()
    # Which session or user each PID is in.
    session_pids: dict[int, str] = field(default_factory=dict[int, str])
    user_pids: dict[int, int] = field(default_factory=dict[int, int])
    # The login session of every other PID, if any.
    elsewhere: str | None = None
    on_lookup: Callable[[], None] = lambda: None
    # Called before it answers whether the computer prepares to sleep.
    on_start: Callable[[], None] = lambda: None
    # The D-Bus type it gives VTNr, which is "u" in logind, or None to omit it.
    vt_type: str | None = "u"
    preparing_for_sleep: bool = False
    # When systemd started it, and when each login session began if not at 2000, in
    # CLOCK_MONOTONIC microseconds.
    started: int = 1000
    began: dict[str, int] = field(default_factory=dict[str, int])
    # IDs of login sessions it still lists but has removed.
    removed: frozenset[str] = frozenset()
    # The connection it serves on, for emitting signals.
    bus: Gio.DBusConnection | None = None

    def register(self, bus: Gio.DBusConnection) -> None:
        vt = (
            f'<property name="VTNr" type="{self.vt_type}" access="read"/>'
            if self.vt_type is not None
            else ""
        )
        node = Gio.DBusNodeInfo.new_for_xml(f"""<node>
            <interface name="{MANAGER}">
              <method name="GetSessionByPID">
                <arg type="u" direction="in"/><arg type="o" direction="out"/>
              </method>
              <method name="GetUserByPID">
                <arg type="u" direction="in"/><arg type="o" direction="out"/>
              </method>
              <property name="PreparingForSleep" type="b" access="read"/>
            </interface>
            <interface name="{SESSION}">
              <property name="Id" type="s" access="read"/>
              <property name="TimestampMonotonic" type="t" access="read"/>
              <property name="User" type="(uo)" access="read"/>
              <property name="Seat" type="(so)" access="read"/>
              <property name="Type" type="s" access="read"/>
              <property name="Class" type="s" access="read"/>
              <property name="Remote" type="b" access="read"/>
              {vt}
              <property name="State" type="s" access="read"/>
              <property name="LockedHint" type="b" access="read"/>
            </interface>
            <interface name="{USER}">
              <property name="UID" type="u" access="read"/>
              <property name="Sessions" type="a(so)" access="read"/>
            </interface>
            <interface name="{SERVICE}">
              <property name="ExecMainStartTimestampMonotonic" type="t" access="read"/>
            </interface>
            </node>""")
        manager, session, user, service = node.interfaces
        self.bus = bus
        bus.register_object(MANAGER_PATH, manager, self.method, self.property, None)
        for item in self.sessions:
            if item.id in self.removed:
                continue
            bus.register_object(item.path, session, None, self.property, None)
        bus.register_object(user_path(UID), user, None, self.property, None)
        bus.register_object(LOGIND_UNIT, service, None, self.property, None)

    def method(
        self,
        bus: Gio.DBusConnection,
        sender: str,
        path: str,
        interface: str,
        method: str,
        parameters: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        (pid,) = parameters.unpack()
        self.on_lookup()
        if method == "GetSessionByPID" and pid in self.session_pids:
            found = session_path(self.session_pids[pid])
        elif method == "GetSessionByPID" and self.elsewhere is not None:
            found = session_path(self.elsewhere)
        elif method == "GetUserByPID" and pid in self.user_pids:
            found = user_path(self.user_pids[pid])
        else:
            error = "NoSessionForPID" if method == "GetSessionByPID" else "NoUserForPID"
            invocation.return_dbus_error(f"{LOGIND}.{error}", "Not found")
            return
        invocation.return_value(GLib.Variant("(o)", (found,)))

    def property(
        self, bus: Gio.DBusConnection, sender: str, path: str, interface: str, name: str
    ) -> GLib.Variant:
        if interface == SERVICE:
            return GLib.Variant("t", self.started)
        if interface == MANAGER:
            self.on_start()
            return GLib.Variant("b", self.preparing_for_sleep)
        if interface == USER:
            sessions = [(item.id, item.path) for item in self.sessions]
            return {
                "UID": GLib.Variant("u", UID),
                "Sessions": GLib.Variant("a(so)", sessions),
            }[name]
        item = next(item for item in self.sessions if item.path == path)
        seat_path = f"{MANAGER_PATH}/seat/{item.seat}" if item.seat else "/"
        return {
            "Id": GLib.Variant("s", item.id),
            "TimestampMonotonic": GLib.Variant("t", self.began.get(item.id, 2000)),
            "User": GLib.Variant("(uo)", (item.uid, user_path(item.uid))),
            "Seat": GLib.Variant("(so)", (item.seat, seat_path)),
            "Type": GLib.Variant("s", item.type),
            "Class": GLib.Variant("s", item.session_class),
            "Remote": GLib.Variant("b", item.remote),
            "VTNr": GLib.Variant(self.vt_type or "u", item.vt or 0),
            "State": GLib.Variant("s", item.state),
            "LockedHint": GLib.Variant("b", item.locked),
        }[name]


FLAGS = (
    Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
    | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
)


@pytest.fixture
def address(tmp_path: Path) -> Iterator[str]:
    with system_bus(tmp_path) as address:
        yield address


@contextmanager
def system_bus(tmp_path: Path) -> Generator[str]:
    """Run a private bus with the system bus's type, and give its address."""
    config = tmp_path / "bus.conf"
    config.write_text(
        "<busconfig><type>system</type><listen>unix:tmpdir=/tmp</listen>"
        '<auth>EXTERNAL</auth><policy context="default">'
        '<allow send_destination="*"/><allow receive_sender="*"/>'
        '<allow own="*"/></policy></busconfig>'
    )
    daemon = subprocess.Popen(
        ["dbus-daemon", f"--config-file={config}", "--nofork", "--print-address"],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert daemon.stdout is not None
    try:
        yield daemon.stdout.readline().strip()
    finally:
        daemon.terminate()
        daemon.wait(timeout=5)
        daemon.stdout.close()


@pytest.fixture
def bus(address: str) -> Iterator[Gio.DBusConnection]:
    connection = Gio.DBusConnection.new_for_address_sync(address, FLAGS, None, None)
    yield connection
    connection.close_sync(None)


@contextmanager
def serving(address: str, logind: FakeLogind) -> Generator[None]:
    """Serve `logind` from its own thread, since `check_peer` blocks on replies.

    It also answers as systemd, for when logind started.
    """
    context = GLib.MainContext()
    ready = Event()
    stop = Event()

    def run() -> None:
        context.push_thread_default()
        bus = Gio.DBusConnection.new_for_address_sync(address, FLAGS, None, None)
        logind.register(bus)
        for name in (SYSTEMD, LOGIND):
            bus.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "RequestName",
                GLib.Variant("(su)", (name, 0)),
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
        ready.set()
        # A wakeup before the loop blocks still ends that wait.
        while not stop.is_set():
            context.iteration(True)
        bus.close_sync(None)
        context.pop_thread_default()

    thread = Thread(target=run)
    thread.start()
    try:
        assert ready.wait(5)
        yield
    finally:
        stop.set()
        context.wakeup()
        thread.join(5)
        assert not thread.is_alive()


def peer_pidfd_supported() -> bool:
    left, right = socket.socketpair()
    with left, right:
        try:
            os.close(left.getsockopt(socket.SOL_SOCKET, SO_PEERPIDFD or -1))
        except OSError:
            return False
    return True


needs_pidfd = pytest.mark.skipif(
    not peer_pidfd_supported(), reason="needs SO_PEERPIDFD (Linux 6.5 or later)"
)


@contextmanager
def peer() -> Generator[tuple[socket.socket, subprocess.Popen[bytes]]]:
    """Accept a connection from a child process that stays until its stdin closes."""
    name = f"framewisp-test-{uuid.uuid4()}"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(f"\0{name}")
        listener.listen()
        listener.settimeout(5)
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import socket, sys\n"
                "s = socket.socket(socket.AF_UNIX)\n"
                "s.connect('\\0' + sys.argv[1])\n"
                "sys.stdin.read()",
                name,
            ],
            stdin=subprocess.PIPE,
        )
        assert child.stdin is not None
        try:
            connection, _ = listener.accept()
            with connection:
                yield connection, child
        finally:
            child.stdin.close()
            child.wait(timeout=5)


# R-ACTIVITY-1
@needs_pidfd
@pytest.mark.parametrize("vt_type", ["u", None, "i"], ids=["vt", "no-vt", "bad-vt"])
def test_peer_in_login_session(
    address: str, bus: Gio.DBusConnection, vt_type: str | None
) -> None:
    with peer() as (connection, child):
        logind = FakeLogind((DESKTOP,), session_pids={child.pid: "3"}, vt_type=vt_type)
        with serving(address, logind):
            result = check_peer(connection, bus)
    assert result == Eligible(uid=UID, login_session=DESKTOP.path, seat="seat0")


# R-ACTIVITY-1
@needs_pidfd
def test_peer_in_service_manager(address: str, bus: Gio.DBusConnection) -> None:
    with peer() as (connection, child):
        logind = FakeLogind((SERVICE_MANAGER, DESKTOP, SSH), user_pids={child.pid: UID})
        with serving(address, logind):
            result = check_peer(connection, bus)
    assert result == Eligible(uid=UID, login_session=DESKTOP.path, seat="seat0")


# R-ACTIVITY-1
@needs_pidfd
@pytest.mark.parametrize("gone", [SSH, DESKTOP], ids=["other", "desktop"])
def test_login_session_removed_during_check(
    address: str, bus: Gio.DBusConnection, gone: LoginSession
) -> None:
    """logind can list a login session that is gone by the time it is read."""
    with peer() as (connection, child):
        logind = FakeLogind(
            (DESKTOP, SSH), user_pids={child.pid: UID}, removed=frozenset({gone.id})
        )
        with serving(address, logind):
            result = check_peer(connection, bus)
    if gone is SSH:
        assert result == Eligible(UID, login_session=DESKTOP.path, seat="seat0")
    else:
        assert isinstance(result, Ineligible)
        assert "0 graphical login sessions" in result.reason


# R-ACTIVITY-1
@needs_pidfd
def test_refuses_peer_outside_logins(address: str, bus: Gio.DBusConnection) -> None:
    with peer() as (connection, _), serving(address, FakeLogind((DESKTOP,))):
        result = check_peer(connection, bus)
    assert isinstance(result, Ineligible)
    assert "no login session" in result.reason


# R-ACTIVITY-1
@needs_pidfd
def test_refuses_peer_that_exits_during_check(
    address: str, bus: Gio.DBusConnection
) -> None:
    """Its PID could name another process by the time logind answers."""
    with peer() as (connection, child):

        def exit_child() -> None:
            child.kill()
            child.wait(timeout=5)

        logind = FakeLogind(
            (DESKTOP,), session_pids={child.pid: "3"}, on_lookup=exit_child
        )
        with serving(address, logind):
            result = check_peer(connection, bus)
    assert result == Ineligible("the peer process exited during the check")


# R-ACTIVITY-1
@needs_pidfd
def test_refuses_peer_that_exited(address: str, bus: Gio.DBusConnection) -> None:
    with peer() as (connection, child):
        child.kill()
        child.wait(timeout=5)
        logind = FakeLogind((DESKTOP,), session_pids={child.pid: "3"})
        with serving(address, logind):
            result = check_peer(connection, bus)
    # Older kernels give no pidfd for a reaped peer.
    assert isinstance(result, Ineligible)
    assert result.reason.startswith(
        ("the peer process has exited", "cannot identify the peer process")
    )


# R-ACTIVITY-1
@needs_pidfd
def test_refuses_without_logind(bus: Gio.DBusConnection) -> None:
    with peer() as (connection, _):
        result = check_peer(connection, bus)
    assert isinstance(result, Ineligible)
    assert result.reason.startswith("cannot query logind")


# R-ACTIVITY-1
def test_refuses_non_unix_socket(bus: Gio.DBusConnection) -> None:
    with socket.socket(socket.AF_INET) as connection:
        assert isinstance(check_peer(connection, bus), Ineligible)
