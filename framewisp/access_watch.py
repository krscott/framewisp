"""Cut off activity service clients that lose access (R-ACTIVITY-10).

`AccessWatch` listens to logind before it admits any client. These signals cut
clients off at once, whatever logind reports by then:

- A login session's client, when that login session is asked to lock, is reported
  locked, stops being the active one on its seat or is removed.
- Every client, when the computer prepares to sleep, and when logind or the system
  bus goes away.

logind does not signal every change that matters, such as a login session that is
closing. A user's second graphical login also makes it unclear which desktop a
client in the user's service manager serves. So every client's access is checked
again each second, apart from the threads that answer clients and that receive
signals, since logind may answer slowly or not at all.

A login session that was asked to lock is refused until logind has reported it locked
and then unlocked, since the desktop may lock later or never report it. An unlock
reported before that lock may belong to an earlier one, so it changes nothing.

logind reports only changes. So if the login session is already locked when asked,
unlocking it is not enough: it must be locked and unlocked once more. If the desktop
never tells logind, only a new login or a service restart ends the refusal.

logind does not keep LockedHint when it restarts, and the desktop sets it only when
that changes. So login sessions that began before logind started are refused.

Locking without a request goes unnoticed on desktops that do not tell logind, such
as COSMIC. So does a request from before the service started.
"""

# pyright: reportMissingModuleSource=false

import socket
from collections.abc import Callable
from threading import Event, Lock, Thread
from typing import Literal

from gi.repository import Gio, GLib

from framewisp.activity_access import (
    LOGIND,
    MANAGER,
    MANAGER_PATH,
    SESSION,
    TIMEOUT,
    Eligible,
    Ineligible,
    check_peer,
    close_bus,
    get_all,
    open_system_bus,
)
from framewisp.physical_input import Unavailable
from framewisp.seat_clients import SeatClients, SeatSource

# Seconds between checks of every client's access.
CHECK_INTERVAL = 1.0
SYSTEMD = "org.freedesktop.systemd1"
LOGIND_UNIT = "/org/freedesktop/systemd1/unit/systemd_2dlogind_2eservice"
SERVICE = "org.freedesktop.systemd1.Service"
# What systemd gives for a time that is not set.
UNSET = (0, 2**64 - 1)


class AccessWatch:
    """`clients`, whose access it enforces until `close`. Make it with
    `watch_access`."""

    def __init__(
        self,
        open_source: Callable[[str], SeatSource | Unavailable],
        on_lost: Callable[[str], None],
        bus: Gio.DBusConnection,
        context: GLib.MainContext,
    ) -> None:
        self.clients = SeatClients(open_source, check=self._check)
        self._on_lost = on_lost
        self._bus = bus
        self._context = context
        self._lock = Lock()
        # Why no client is admitted any more.
        self._ended: str | None = None
        # The login sessions, by object path, that were asked to lock and have not
        # been reported locked and then unlocked since, and which of the two they
        # wait for.
        self._asked_to_lock: dict[str, Literal["locked", "unlocked"]] = {}
        self._stop = Event()
        bus.connect("closed", lambda *_: self._lose("Lost the system bus."))
        for sender, name, arg0 in (
            (LOGIND, None, None),
            ("org.freedesktop.DBus", "NameOwnerChanged", LOGIND),
        ):
            bus.signal_subscribe(
                sender, None, name, None, arg0, Gio.DBusSignalFlags.NONE,
                self._signal, None,
            )  # fmt: skip
        # The bus adds the subscriptions before it routes this call to logind, so
        # no change after the reply goes unnoticed.
        manager = get_all(bus, MANAGER_PATH, MANAGER).unpack()
        self._sleeping: bool = manager["PreparingForSleep"]
        # If logind restarts before systemd replies, `_signal` ends all access.
        self._logind_started = start_time(
            bus, SYSTEMD, LOGIND_UNIT, SERVICE, "ExecMainStartTimestampMonotonic"
        )
        self._threads = [
            Thread(target=target, daemon=True)
            for target in (self._receive_signals, self._recheck)
        ]
        for thread in self._threads:
            thread.start()

    def close(self) -> None:
        """Cut off every client and stop watching. Do not call it from `on_lost`."""
        self._end("the activity service is stopping")
        # Checks that still wait for logind fail at once.
        close_bus(self._bus)
        for thread in self._threads:
            thread.join()

    def _check(self, sock: socket.socket) -> Eligible | Ineligible:
        if self._ended is not None:
            return Ineligible(self._ended)
        if self._sleeping:
            return Ineligible("the computer is preparing to sleep")
        access = check_peer(sock, self._bus)
        if isinstance(access, Ineligible):
            return access
        path = access.login_session
        try:
            began = start_time(self._bus, LOGIND, path, SESSION, "TimestampMonotonic")
        except GLib.Error as error:
            return Ineligible(
                f"cannot tell when the login session began: {error.message}"
            )
        if began <= self._logind_started:
            return Ineligible(
                "logind restarted during the login session and may have forgotten "
                "that it is locked; log out and in again"
            )
        # Look last, to notice a request that arrived while logind answered.
        if path in self._asked_to_lock:
            return Ineligible(
                "the login session was asked to lock and logind has not reported it "
                "locked and then unlocked since; lock and unlock it, or log out and "
                "in again"
            )
        return access

    def _end(self, reason: str) -> bool:
        """Refuse and cut off every client, or return False if that was done."""
        with self._lock:
            if self._ended is not None:
                return False
            # A connection that passed `_check` before this already has its seat or
            # is checked again once it does, so `revoke_all` misses none.
            self._ended = reason
        self.clients.revoke_all()
        self._stop.set()
        self._context.wakeup()
        return True

    def _lose(self, reason: str) -> None:
        if self._end(reason):
            self._on_lost(reason)

    def _receive_signals(self) -> None:
        while not self._stop.is_set():
            self._context.iteration(True)

    def _recheck(self) -> None:
        try:
            while not self._stop.wait(CHECK_INTERVAL):
                self.clients.recheck()
        finally:
            self._lose("framewisp stopped checking its clients' access.")

    def _signal(
        self,
        _bus: Gio.DBusConnection,
        _sender: str | None,
        path: str,
        _interface: str,
        name: str,
        parameters: GLib.Variant,
        _data: object,
    ) -> None:
        # Act on the values the signal carries, since a check could find the user
        # already back.
        match name, parameters.unpack():
            case "Lock", _:
                # Refuse new clients before cutting off the others, as in `_end`.
                self._asked_to_lock[path] = "locked"
                self.clients.revoke(path)
            case "PropertiesChanged", (_, changed, _):
                match self._asked_to_lock.get(path), changed.get("LockedHint"):
                    case "locked", True:
                        self._asked_to_lock[path] = "unlocked"
                    case "unlocked", False:
                        del self._asked_to_lock[path]
                    case _:
                        pass
                if changed.get("LockedHint") or changed.get("Active") is False:
                    self.clients.revoke(path)
            case "SessionRemoved", (_, removed):
                self._asked_to_lock.pop(removed, None)
                self.clients.revoke(removed)
            case "PrepareForSleep", (sleeping,):
                # Refuse new clients before cutting off the others, as in `_end`.
                self._sleeping = sleeping
                if sleeping:
                    self.clients.revoke_all()
            # Without a previous owner, logind only started.
            case "NameOwnerChanged", (_, previous, _) if previous:
                self._lose("logind stopped.")
            case _:
                pass


def start_time(
    bus: Gio.DBusConnection, owner: str, path: str, interface: str, name: str
) -> int:
    """Return a property that holds a CLOCK_MONOTONIC time in microseconds.

    Raises GLib.Error when the property is missing or not set.
    """
    value = (
        bus.call_sync(
            owner, path, "org.freedesktop.DBus.Properties", "Get",
            GLib.Variant("(ss)", (interface, name)), GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE, TIMEOUT, None,
        )
        .get_child_value(0)
        .get_variant()
    )  # fmt: skip
    if not value.is_of_type(GLib.VariantType("t")) or value.get_uint64() in UNSET:
        raise GLib.Error(f"{owner} gave no valid {name}")
    return value.get_uint64()


def watch_access(
    open_source: Callable[[str], SeatSource | Unavailable],
    on_lost: Callable[[str], None],
) -> AccessWatch | Unavailable:
    """Watch logind and return the seats' clients, or why it cannot be watched.

    `open_source` opens a seat's devices for `SeatClients`. Once logind can no
    longer be watched, every client is cut off and refused for good. Then
    `on_lost` is called once, from another thread, with the reason. Restart the
    service to recover.
    """
    context = GLib.MainContext()
    # The connection's signals arrive on the context it is made with.
    context.push_thread_default()
    try:
        bus = open_system_bus()
        try:
            return AccessWatch(open_source, on_lost, bus, context)
        except GLib.Error:
            close_bus(bus)
            raise
    except GLib.Error as error:
        return Unavailable(f"Cannot watch logind: {error.message}")
    finally:
        context.pop_thread_default()
