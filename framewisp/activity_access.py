"""Decide whether a local socket peer may receive activity reports (R-ACTIVITY-1).

The kernel identifies the peer: SO_PEERCRED gives the user it connected as, and
SO_PEERPIDFD (Linux 6.5 or later) a pidfd for its process. logind places that
process in a login session by its cgroup, which an unprivileged process cannot
leave. The pidfd is checked again after logind answers: while it still names
the same PID, that PID cannot have been reused by another process. logind takes
PIDs in its own PID namespace, so a checker whose PID the bus reports
differently than /proc shows it is refused.

Terminals and apps that a desktop starts through the user's service manager
(user@UID.service) are in no login session. Such a peer is placed in the user's
only graphical login session that has not ended, and refused when there is
none or more than one, since the desktop it serves is then unknown. Any process
of the user can start one there, for example with `systemd-run --user` from a
remote shell, so the user's own processes are not a boundary. Other users are,
and no one qualifies while the user's seat is switched away or locked. A seat
counts as locked only when the desktop tells logind (LockedHint).
"""

# pyright: reportMissingModuleSource=false

import errno
import os
import platform
import socket
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from gi.repository import Gio, GLib

# Python may lack the constant. 77 is its asm-generic value, which these use.
ASM_GENERIC = frozenset({"x86_64", "i686", "aarch64", "armv7l", "riscv64"})
SO_PEERPIDFD: int | None = getattr(
    socket, "SO_PEERPIDFD", 77 if platform.machine() in ASM_GENERIC else None
)
LOGIND = "org.freedesktop.login1"
MANAGER_PATH = "/org/freedesktop/login1"
MANAGER = "org.freedesktop.login1.Manager"
SESSION = "org.freedesktop.login1.Session"
USER = "org.freedesktop.login1.User"
GRAPHICAL = frozenset({"x11", "wayland", "mir"})
# What a D-Bus service answers for an object that does not exist: systemd's the
# first and GDBus's the second.
NO_OBJECT = frozenset(
    f"org.freedesktop.DBus.Error.{name}" for name in ("UnknownObject", "UnknownMethod")
)
# Milliseconds to wait for each logind reply before refusing the peer.
TIMEOUT = 5000


@dataclass(frozen=True)
class LoginSession:
    """What logind reports about one login session."""

    id: str
    # Its object path on logind's bus.
    path: str
    uid: int
    seat: str
    type: str
    session_class: str
    remote: bool
    # The number of its virtual terminal, or None if logind names none. Placing
    # or watching a login session does not need it.
    vt: int | None
    # For a login session at a seat, "active" only while it is the active one there.
    state: str
    locked: bool


@dataclass(frozen=True)
class InLoginSession:
    """The peer process runs in this login session."""

    login_session: LoginSession


@dataclass(frozen=True)
class InServiceManager:
    """The peer process runs in a user's service manager, outside any login session."""

    uid: int
    login_sessions: tuple[LoginSession, ...]


Placement = InLoginSession | InServiceManager
# Why a login session's user cannot be at its desktop now.
Away = Literal["ended", "inactive", "locked"]
AWAY_REASONS: dict[Away, str] = {
    "ended": "the login session has ended; start the client from the current desktop",
    "inactive": "the login session is not the active one on its seat",
    "locked": "the login session is locked",
}


@dataclass(frozen=True)
class Eligible:
    """The peer may receive activity reports for this login session and seat."""

    uid: int
    # The login session's object path on logind's bus.
    login_session: str
    seat: str


@dataclass(frozen=True)
class Ineligible:
    """The peer may not receive activity reports, and why."""

    reason: str


def check_peer(
    sock: socket.socket, bus: Gio.DBusConnection | None = None
) -> Eligible | Ineligible:
    """Check the process connected to `sock` against logind on `bus`.

    `bus` defaults to the system bus. Eligibility holds at the time of the
    check; the caller must check again when login sessions change.
    """
    if sock.family != socket.AF_UNIX:
        return Ineligible("the peer is not connected through a local Unix socket")
    if SO_PEERPIDFD is None:
        return Ineligible("cannot identify the peer process on this architecture")
    try:
        pidfd = sock.getsockopt(socket.SOL_SOCKET, SO_PEERPIDFD)
    except OSError as error:
        hint = " (needs Linux 6.5 or later)" if error.errno == errno.ENOPROTOOPT else ""
        return Ineligible(f"cannot identify the peer process: {error.strerror}{hint}")
    try:
        _, uid, _ = struct.unpack(
            "iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        pid = _pidfd_pid(pidfd)
        if pid <= 0:
            return Ineligible(
                "the peer process has exited or is in another PID namespace"
            )
        placement = place(bus, pid)
        if _pidfd_pid(pidfd) != pid:
            return Ineligible("the peer process exited during the check")
    except OSError as error:
        return Ineligible(f"cannot identify the peer process: {error.strerror}")
    finally:
        os.close(pidfd)
    if isinstance(placement, Ineligible):
        return placement
    return decide(uid, placement)


def decide(uid: int, placement: Placement) -> Eligible | Ineligible:
    """Decide for a peer running as `uid` where logind placed its process."""
    if isinstance(placement, InServiceManager) and placement.uid != uid:
        return Ineligible("the peer runs as another user than its service manager")
    login = served_login(placement)
    if isinstance(login, Ineligible):
        return login
    return _judge(uid, login)


def served_login(placement: Placement) -> LoginSession | Ineligible:
    """Return the login session whose desktop a process at `placement` serves.

    A process in the service manager serves its user's only graphical login
    session that has not ended.
    """
    if isinstance(placement, InLoginSession):
        return placement.login_session
    graphical = [
        login
        for login in placement.login_sessions
        if login.state != "closing" and login.type in GRAPHICAL
    ]
    if len(graphical) != 1:
        return Ineligible(
            "cannot tell which desktop the process serves: its user has "
            f"{len(graphical)} graphical login sessions"
        )
    return graphical[0]


def away(state: str, locked: bool) -> Away | None:
    """Why the user of a login session with this State and LockedHint is away."""
    if state == "closing":
        return "ended"
    if state != "active":
        return "inactive"
    return "locked" if locked else None


def _judge(uid: int, login: LoginSession) -> Eligible | Ineligible:
    if login.uid != uid:
        return Ineligible("the peer runs as another user than its login session")
    if login.session_class != "user":
        return Ineligible("the login session is not a user's login")
    if login.remote:
        return Ineligible("the login session is remote")
    if not login.seat:
        return Ineligible("the login session has no seat")
    if login.type not in GRAPHICAL:
        return Ineligible("the login session has no graphical desktop")
    reason = away(login.state, login.locked)
    if reason is not None:
        return Ineligible(AWAY_REASONS[reason])
    return Eligible(uid=uid, login_session=login.path, seat=login.seat)


def _pidfd_pid(pidfd: int) -> int:
    """Return the PID `pidfd` names, -1 once reaped, or 0 outside our namespace."""
    for line in Path(f"/proc/self/fdinfo/{pidfd}").read_text().splitlines():
        if line.startswith("Pid:"):
            return int(line.split()[1])
    return -1


class _Incomplete(Exception):
    """logind left out a property or gave it an unexpected type."""


def place(bus: Gio.DBusConnection | None, pid: int) -> Placement | Ineligible:
    """Ask logind on `bus`, by default the system bus, where process `pid` runs."""
    try:
        if bus is None:
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        # Peer PIDs come from /proc/self/fdinfo, in the namespace /proc shows.
        if _bus_pid(bus) != int(Path("/proc/self").readlink().name):
            return Ineligible("the checker is in another PID namespace than the bus")
        try:
            path = _lookup(bus, "GetSessionByPID", pid)
        except GLib.Error as error:
            if Gio.dbus_error_get_remote_error(error) != f"{LOGIND}.NoSessionForPID":
                raise
        else:
            return InLoginSession(_login_session(bus, path))
        try:
            path = _lookup(bus, "GetUserByPID", pid)
        except GLib.Error as error:
            if Gio.dbus_error_get_remote_error(error) != f"{LOGIND}.NoUserForPID":
                raise
            return Ineligible(
                "the process is in no login session or user's service manager"
            )
        user = get_all(bus, path, USER)
        logins: list[LoginSession] = []
        for _, path in _value(user, "Sessions", "a(so)"):
            try:
                logins.append(_login_session(bus, path))
            except GLib.Error as error:
                # One that was removed after logind listed it serves no desktop.
                if Gio.dbus_error_get_remote_error(error) not in NO_OBJECT:
                    raise
        return InServiceManager(_value(user, "UID", "u"), tuple(logins))
    except GLib.Error as error:
        return Ineligible(f"cannot query logind: {error.message}")
    except _Incomplete as error:
        return Ineligible(f"logind gave no valid {error}")


def open_system_bus() -> Gio.DBusConnection:
    """Open a connection to the system bus that only the caller uses."""
    return Gio.DBusConnection.new_for_address_sync(
        Gio.dbus_address_get_for_bus_sync(Gio.BusType.SYSTEM, None),
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
        | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
        None,
        None,
    )


def close_bus(bus: Gio.DBusConnection) -> None:
    try:
        bus.close_sync(None)
    except GLib.Error:
        pass  # Already closed.


def _bus_pid(bus: Gio.DBusConnection) -> int:
    """Return our PID as the bus, and so logind, sees it, or -1 without a bus name."""
    name = bus.get_unique_name()
    if name is None:
        return -1
    (pid,) = bus.call_sync(
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "GetConnectionUnixProcessID",
        GLib.Variant("(s)", (name,)),
        GLib.VariantType("(u)"),
        Gio.DBusCallFlags.NONE,
        TIMEOUT,
        None,
    ).unpack()
    return int(pid)


def _login_session(bus: Gio.DBusConnection, path: str) -> LoginSession:
    properties = get_all(bus, path, SESSION)
    return LoginSession(
        id=_value(properties, "Id", "s"),
        path=path,
        uid=_value(properties, "User", "(uo)")[0],
        seat=_value(properties, "Seat", "(so)")[0],
        type=_value(properties, "Type", "s"),
        session_class=_value(properties, "Class", "s"),
        remote=_value(properties, "Remote", "b"),
        # logind gives 0 for a login session without a virtual terminal.
        vt=_optional(properties, "VTNr", "u") or None,
        state=_value(properties, "State", "s"),
        locked=_value(properties, "LockedHint", "b"),
    )


def _lookup(bus: Gio.DBusConnection, method: str, pid: int) -> str:
    """Return the object path logind's `method` gives for `pid`."""
    (path,) = bus.call_sync(
        LOGIND,
        MANAGER_PATH,
        MANAGER,
        method,
        GLib.Variant("(u)", (pid,)),
        GLib.VariantType("(o)"),
        Gio.DBusCallFlags.NONE,
        TIMEOUT,
        None,
    ).unpack()
    return str(path)


def get_all(bus: Gio.DBusConnection, path: str, interface: str) -> GLib.Variant:
    """Return the properties logind gives for `interface` at `path`."""
    return bus.call_sync(
        LOGIND,
        path,
        "org.freedesktop.DBus.Properties",
        "GetAll",
        GLib.Variant("(s)", (interface,)),
        GLib.VariantType("(a{sv})"),
        Gio.DBusCallFlags.NONE,
        TIMEOUT,
        None,
    ).get_child_value(0)


def _value(properties: GLib.Variant, name: str, signature: str) -> Any:
    value = _optional(properties, name, signature)
    if value is None:
        raise _Incomplete(name)
    return value


def _optional(properties: GLib.Variant, name: str, signature: str) -> Any | None:
    """Return a property, or None if it is missing or has another type."""
    # pygobject-stubs omit that lookup_value returns None then.
    value = cast(
        GLib.Variant | None, properties.lookup_value(name, GLib.VariantType(signature))
    )
    return None if value is None else value.unpack()
