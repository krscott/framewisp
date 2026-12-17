"""Decide whether a local socket peer may receive activity reports (R-ACTIVITY-1).

The kernel identifies the peer: SO_PEERCRED gives the user it connected as, and
SO_PEERPIDFD (Linux 6.5 or later) a pidfd for its process. logind places that
process in a login session by its cgroup, which an unprivileged process cannot
leave. The pidfd is checked again after logind answers: while it still names
the same PID, that PID cannot have been reused by another process. logind takes
PIDs in its own PID namespace, so the checker must run in that namespace, as a
system or user service does.

Terminals and apps that a desktop starts through the user's service manager
(user@UID.service) are in no login session. Such a peer is placed in the user's
only login session with a seat or a graphical desktop, and refused when there
is none or more than one, since its seat is then unknown. Any process of the
user can start one there, for example with `systemd-run --user` from a remote
shell, so the user's own processes are not a boundary; other users, remote or
switched-away logins and a locked seat are.
"""

import errno
import os
import platform
import socket
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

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
# Milliseconds to wait for each logind reply before refusing the peer.
TIMEOUT = 5000


@dataclass(frozen=True)
class LoginSession:
    """What logind reports about one login session."""

    id: str
    uid: int
    seat: str
    type: str
    session_class: str
    remote: bool
    active: bool
    state: str
    locked: bool


@dataclass(frozen=True)
class InSession:
    """The peer process runs in this login session."""

    session: LoginSession


@dataclass(frozen=True)
class InServiceManager:
    """The peer process runs in a user's service manager, outside any login session."""

    uid: int
    sessions: tuple[LoginSession, ...]


Placement = InSession | InServiceManager


@dataclass(frozen=True)
class Eligible:
    """The peer may receive activity reports for this login session and seat."""

    uid: int
    session: str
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
        placement = _place(bus, pid)
        if _pidfd_pid(pidfd) != pid:
            return Ineligible("the peer process exited during the check")
    finally:
        os.close(pidfd)
    if isinstance(placement, Ineligible):
        return placement
    return decide(uid, placement)


def decide(uid: int, placement: Placement) -> Eligible | Ineligible:
    """Decide for a peer running as `uid` where logind placed its process."""
    if isinstance(placement, InSession):
        return _judge(uid, placement.session)
    if placement.uid != uid:
        return Ineligible("the peer runs as another user than its service manager")
    seated = [
        session
        for session in placement.sessions
        if session.state != "closing" and (session.seat or session.type in GRAPHICAL)
    ]
    if len(seated) != 1:
        return Ineligible(
            "cannot tell which seat the peer serves: its user has "
            f"{len(seated)} login sessions with a seat or a graphical desktop"
        )
    return _judge(uid, seated[0])


def _judge(uid: int, session: LoginSession) -> Eligible | Ineligible:
    if session.uid != uid:
        return Ineligible("the peer runs as another user than its login session")
    if session.session_class != "user":
        return Ineligible("the login session is not a user's login")
    if session.remote:
        return Ineligible("the login session is remote")
    if not session.seat:
        return Ineligible("the login session has no seat")
    if session.type not in GRAPHICAL:
        return Ineligible("the login session has no graphical desktop")
    if not session.active or session.state != "active":
        return Ineligible("the login session is not the active one on its seat")
    if session.locked:
        return Ineligible("the login session is locked")
    return Eligible(uid=uid, session=session.id, seat=session.seat)


def _pidfd_pid(pidfd: int) -> int:
    """Return the PID `pidfd` names, -1 once reaped, or 0 outside our namespace."""
    for line in Path(f"/proc/self/fdinfo/{pidfd}").read_text().splitlines():
        if line.startswith("Pid:"):
            return int(line.split()[1])
    return -1


class _Incomplete(Exception):
    """logind left out a property or gave it an unexpected type."""


def _place(bus: Gio.DBusConnection | None, pid: int) -> Placement | Ineligible:
    try:
        if bus is None:
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        try:
            (path,) = _call(bus, MANAGER_PATH, MANAGER, "GetSessionByPID", pid)
            return InSession(_session(bus, path))
        except GLib.Error as error:
            if Gio.dbus_error_get_remote_error(error) != f"{LOGIND}.NoSessionForPID":
                raise
        try:
            (path,) = _call(bus, MANAGER_PATH, MANAGER, "GetUserByPID", pid)
        except GLib.Error as error:
            if Gio.dbus_error_get_remote_error(error) != f"{LOGIND}.NoUserForPID":
                raise
            return Ineligible(
                "the peer process is in no login session or user's service manager"
            )
        user = _properties(bus, path, USER)
        sessions = tuple(
            _session(bus, session) for _, session in _value(user, "Sessions", "a(so)")
        )
        return InServiceManager(uid=_value(user, "UID", "u"), sessions=sessions)
    except GLib.Error as error:
        return Ineligible(f"cannot query logind: {error.message}")
    except _Incomplete as error:
        return Ineligible(f"logind gave no valid {error}")


def _session(bus: Gio.DBusConnection, path: str) -> LoginSession:
    properties = _properties(bus, path, SESSION)
    return LoginSession(
        id=_value(properties, "Id", "s"),
        uid=_value(properties, "User", "(uo)")[0],
        seat=_value(properties, "Seat", "(so)")[0],
        type=_value(properties, "Type", "s"),
        session_class=_value(properties, "Class", "s"),
        remote=_value(properties, "Remote", "b"),
        active=_value(properties, "Active", "b"),
        state=_value(properties, "State", "s"),
        locked=_value(properties, "LockedHint", "b"),
    )


def _call(
    bus: Gio.DBusConnection, path: str, interface: str, method: str, pid: int
) -> Any:
    return bus.call_sync(
        LOGIND,
        path,
        interface,
        method,
        GLib.Variant("(u)", (pid,)),
        GLib.VariantType("(o)"),
        Gio.DBusCallFlags.NONE,
        TIMEOUT,
        None,
    ).unpack()


def _properties(bus: Gio.DBusConnection, path: str, interface: str) -> GLib.Variant:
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
    # pygobject-stubs omit that this returns None for a missing or mistyped value.
    value = cast(
        GLib.Variant | None, properties.lookup_value(name, GLib.VariantType(signature))
    )
    if value is None:
        raise _Incomplete(name)
    return value.unpack()
