"""End a desktop share when the user leaves its login session (R-ATTACH-13).

The share watches the login session whose desktop its runner serves, as
activity reports place a process (R-ACTIVITY-1). logind signals when that login
session is asked to lock, is reported locked, stops being the active one on its
seat or ends, and when the computer prepares to sleep. logind changes a login
session's State without a signal, so the watch also reads it every second.

Desktops that lock without telling logind go unnoticed, except COSMIC: its
locker keeps $XDG_RUNTIME_DIR/cosmic-greeter-$XDG_SESSION_ID.lock while it locks
or is locked (cosmic-greeter src/locker.rs). That file counts as locked; its
absence proves nothing.
"""

# pyright: reportMissingModuleSource=false

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import cast

from gi.repository import Gio, GLib

from framewisp.activity_access import (
    GRAPHICAL,
    LOGIND,
    MANAGER,
    MANAGER_PATH,
    SESSION,
    TIMEOUT,
    Away,
    Ineligible,
    away,
    get_all,
    place,
    served_login,
)

AWAY: dict[Away, str] = {
    "ended": "Your login session has ended.",
    "inactive": "Your login session is not the active one on its seat.",
    "locked": "Your login session is locked.",
}
LOCK_FILE = "Your login session is locked: {} exists."
# Milliseconds between reads of the login session's State, and between checks
# of COSMIC's lock file.
STATE_INTERVAL = 1000
LOCK_FILE_INTERVAL = 250


@dataclass(frozen=True)
class Unwatched:
    """The share cannot watch its login session, and why."""

    reason: str


class LoginSessionWatch:
    """Sets `stop` once the user leaves the watched login session."""

    def __init__(
        self, stop: Event, bus: Gio.DBusConnection, path: str, lock_file: Path
    ) -> None:
        self.stop = stop
        self.bus = bus
        self.path = path
        self.lock_file = lock_file
        # Why the watch set `stop`.
        self.left: str | None = None
        self.closed = False
        self.reading = False
        self.subscriptions = [
            bus.signal_subscribe(
                LOGIND, SESSION, "Lock", path, None, Gio.DBusSignalFlags.NONE,
                _on(self.locking), None,
            ),
            bus.signal_subscribe(
                LOGIND, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                path, SESSION, Gio.DBusSignalFlags.NONE, _on(self.changed), None,
            ),
            bus.signal_subscribe(
                LOGIND, MANAGER, "SessionRemoved", MANAGER_PATH, None,
                Gio.DBusSignalFlags.NONE, _on(self.removed), None,
            ),
            bus.signal_subscribe(
                LOGIND, MANAGER, "PrepareForSleep", MANAGER_PATH, None,
                Gio.DBusSignalFlags.NONE, _on(self.sleeping), None,
            ),
        ]  # fmt: skip
        self.closing = bus.connect("closed", self.disconnected)
        self.timers = [
            GLib.timeout_add(STATE_INTERVAL, self.read),
            GLib.timeout_add(LOCK_FILE_INTERVAL, self.check_lock_file),
        ]

    def leave(self, reason: str) -> None:
        if self.closed:
            return
        if self.left is None:
            self.left = reason
        self.stop.set()

    def locking(self, _parameters: GLib.Variant) -> None:
        self.leave("Your login session was asked to lock.")

    def changed(self, _parameters: GLib.Variant) -> None:
        self.read()

    def removed(self, parameters: GLib.Variant) -> None:
        _, path = parameters.unpack()
        if path == self.path:
            self.leave(AWAY["ended"])

    def sleeping(self, parameters: GLib.Variant) -> None:
        (sleeping,) = parameters.unpack()
        if sleeping:
            self.leave("The computer is preparing to sleep.")

    def disconnected(self, *_args: object) -> None:
        self.leave("Lost the system bus, so a lock could no longer end this share.")

    def check_lock_file(self) -> bool:
        if self.lock_file.exists():
            self.leave(LOCK_FILE.format(self.lock_file))
        return True

    def read(self) -> bool:
        """Read the login session's State and LockedHint, unless a read is pending."""
        if not self.reading and not self.bus.is_closed():
            self.reading = True
            self.bus.call(
                LOGIND,
                self.path,
                "org.freedesktop.DBus.Properties",
                "GetAll",
                GLib.Variant("(s)", (SESSION,)),
                GLib.VariantType("(a{sv})"),
                Gio.DBusCallFlags.NONE,
                TIMEOUT,
                None,
                self.answered,
                None,
            )
        return True

    def answered(
        self, bus: Gio.DBusConnection, result: Gio.AsyncResult, _data: object
    ) -> None:
        self.reading = False
        try:
            properties = bus.call_finish(result).get_child_value(0)
        except GLib.Error as error:
            self.leave(f"Cannot check your login session for locks: {error.message}")
            return
        reason = _away(properties)
        if reason is not None:
            self.leave(reason)

    def close(self) -> None:
        self.closed = True
        for timer in self.timers:
            GLib.source_remove(timer)
        for subscription in self.subscriptions:
            self.bus.signal_unsubscribe(subscription)
        self.bus.disconnect(self.closing)
        if not self.bus.is_closed():
            self.bus.close_sync(None)


def watch_login_session(
    stop: Event, runtime_dir: Path
) -> LoginSessionWatch | Unwatched:
    """Watch the login session whose desktop this process serves.

    Signals and timers run on the default main context. Raise RuntimeError when
    that login session is already locked, inactive or ended.
    """
    try:
        address = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SYSTEM, None)
        bus = Gio.DBusConnection.new_for_address_sync(
            address,
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
            | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None,
            None,
        )
    except GLib.Error as error:
        return Unwatched(f"cannot connect to the system bus: {error.message}")
    placement = place(bus, os.getpid())
    login = placement if isinstance(placement, Ineligible) else served_login(placement)
    if isinstance(login, Ineligible):
        bus.close_sync(None)
        return Unwatched(login.reason)
    if login.type not in GRAPHICAL:
        bus.close_sync(None)
        return Unwatched("the login session has no graphical desktop")
    try:
        (path,) = bus.call_sync(
            LOGIND,
            MANAGER_PATH,
            MANAGER,
            "GetSession",
            GLib.Variant("(s)", (login.id,)),
            GLib.VariantType("(o)"),
            Gio.DBusCallFlags.NONE,
            TIMEOUT,
            None,
        ).unpack()
    except GLib.Error as error:
        bus.close_sync(None)
        return Unwatched(f"cannot query logind: {error.message}")
    lock_file = runtime_dir / f"cosmic-greeter-{login.id}.lock"
    watch = LoginSessionWatch(stop, bus, str(path), lock_file)
    # The bus applies the watch's signal subscriptions before answering this
    # later call, so no change after it goes unnoticed.
    try:
        reason = _away(get_all(bus, str(path), SESSION))
    except GLib.Error as error:
        reason = f"Cannot check your login session for locks: {error.message}"
    if reason is None and lock_file.exists():
        reason = LOCK_FILE.format(lock_file)
    if reason is not None:
        watch.close()
        raise RuntimeError(reason)
    return watch


def _on(handle: Callable[[GLib.Variant], None]) -> Callable[..., None]:
    """Adapt `handle` to a D-Bus signal handler that gives it the parameters."""

    def handler(
        _bus: Gio.DBusConnection,
        _sender: str | None,
        _path: str,
        _interface: str,
        _signal: str,
        parameters: GLib.Variant,
        _data: object,
    ) -> None:
        handle(parameters)

    return handler


def _away(properties: GLib.Variant) -> str | None:
    # pygobject-stubs omit that lookup_value returns None for a missing value.
    state, locked = (
        cast(GLib.Variant | None, properties.lookup_value(name, GLib.VariantType(type)))
        for name, type in (("State", "s"), ("LockedHint", "b"))
    )
    if state is None or locked is None:
        return "Cannot check your login session for locks: logind gave no state."
    reason = away(state.unpack(), locked.unpack())
    return None if reason is None else AWAY[reason]
