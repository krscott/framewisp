"""End a desktop share when the user leaves its login session (R-ATTACH-13).

The share watches the login session whose desktop its runner serves, as
activity reports place a process (R-ACTIVITY-1). logind signals when that login
session is asked to lock, is reported locked, stops being the active one on its
seat or ends, and when the computer prepares to sleep. Sleep concerns every
login session, so the share watches for it whenever logind runs, even when it
cannot tell which login session to watch. logind advertises a login session's
State as emitting changes but never sends them, so the watch also reads it
every second.

Desktops that lock without telling logind go unnoticed, except COSMIC: its
locker keeps $XDG_RUNTIME_DIR/cosmic-greeter-$XDG_SESSION_ID.lock while it locks
or is locked (cosmic-greeter src/locker.rs). That file counts as locked; its
absence proves nothing.
"""

# pyright: reportMissingModuleSource=false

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
    LoginSession,
    away,
    get_all,
    place,
    served_login,
)
from framewisp.portal import dispatch_events

AWAY: dict[Away, str] = {
    "ended": "Your login session has ended.",
    "inactive": "Your login session is not the active one on its seat.",
    "locked": "Your login session is locked.",
}
ELSEWHERE = "run this from a terminal on the current desktop."
LOCK_FILE = "Your login session is locked: {} exists."
# Milliseconds between reads of the login session's State, and between checks
# of COSMIC's lock file.
STATE_INTERVAL = 1000
LOCK_FILE_INTERVAL = 250


@dataclass(frozen=True)
class WatchedSession:
    """The login session a watch follows, as it was when the watch started, and
    the file COSMIC's locker keeps while it locks or is locked."""

    login: LoginSession
    lock_file: Path


class LoginSessionWatch:
    """Sets `stop` once the user leaves the watched login session, if any, or
    the computer prepares to sleep."""

    def __init__(
        self, stop: Event, bus: Gio.DBusConnection, session: WatchedSession | None
    ) -> None:
        self.stop = stop
        self.bus = bus
        self.session = session
        # Why the watch set `stop`.
        self.left: str | None = None
        self.closed = False
        self.reading = False
        self.subscriptions = [
            bus.signal_subscribe(
                LOGIND, MANAGER, "PrepareForSleep", MANAGER_PATH, None,
                Gio.DBusSignalFlags.NONE, _on(self.sleeping), None,
            ),
        ]  # fmt: skip
        self.timers: list[int] = []
        if session is not None:
            path = session.login.path
            self.subscriptions += [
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
                    Gio.DBusSignalFlags.NONE,
                    _on(lambda parameters: self.removed(path, parameters)), None,
                ),
            ]  # fmt: skip
            self.timers = [
                GLib.timeout_add(STATE_INTERVAL, lambda: self.read(path)),
                GLib.timeout_add(
                    LOCK_FILE_INTERVAL, lambda: self.check_lock_file(session.lock_file)
                ),
            ]
        self.closing = bus.connect("closed", self.disconnected)

    def leave(self, reason: str) -> None:
        if self.closed:
            return
        # Something else that already stopped the share keeps the blame.
        if self.left is None and not self.stop.is_set():
            self.left = reason
        self.stop.set()

    def locking(self, _parameters: GLib.Variant) -> None:
        self.leave("Your login session was asked to lock.")

    def changed(self, parameters: GLib.Variant) -> None:
        # Act on the values the signal carries, since a read could find the
        # user already back.
        _, values, _ = parameters.unpack()
        if values.get("Active") is False:
            self.leave(AWAY["inactive"])
        elif values.get("LockedHint") is True:
            self.leave(AWAY["locked"])

    def removed(self, watched: str, parameters: GLib.Variant) -> None:
        _, path = parameters.unpack()
        if path == watched:
            self.leave(AWAY["ended"])

    def sleeping(self, parameters: GLib.Variant) -> None:
        (sleeping,) = parameters.unpack()
        if sleeping:
            self.leave("The computer is preparing to sleep.")

    def disconnected(self, *_args: object) -> None:
        self.leave("Lost the system bus, so framewisp can no longer hear from logind.")

    def check(self) -> None:
        """Check the watched login session now, not when the next timer is due.

        Also dispatch the events that arrived while logind answered.
        """
        if self.session is None or self.stop.is_set():
            return
        reason = _away_now(self.bus, self.session, AWAY)
        # An event may stop the share for a more precise reason, which `leave`
        # then keeps.
        dispatch_events()
        if reason is not None:
            self.leave(reason)

    def check_lock_file(self, lock_file: Path) -> bool:
        if lock_file.exists():
            self.leave(LOCK_FILE.format(lock_file))
        return True

    def read(self, path: str) -> bool:
        """Read the login session's State and LockedHint, unless a read is pending."""
        if not self.reading and not self.bus.is_closed():
            self.reading = True
            self.bus.call(
                LOGIND,
                path,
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
        reason = _check(properties, AWAY)
        if reason is not None:
            self.leave(reason)

    def close(self) -> None:
        self.closed = True
        for timer in self.timers:
            GLib.source_remove(timer)
        for subscription in self.subscriptions:
            self.bus.signal_unsubscribe(subscription)
        self.bus.disconnect(self.closing)
        _close(self.bus)


@dataclass(frozen=True)
class Unwatched:
    """The share cannot watch its login session, and why.

    `sleep` still ends the share when the computer prepares to sleep or the
    system bus drops; it is None without a system bus or logind.
    """

    reason: str
    sleep: LoginSessionWatch | None


def watch_login_session(
    stop: Event, runtime_dir: Path
) -> LoginSessionWatch | Unwatched:
    """Watch the login session whose desktop this process serves.

    Signals and timers run on the default main context. Raise RuntimeError when
    that login session is already locked, inactive or ended, or cannot be
    checked. When it cannot tell which login session that is, watch only for
    sleep.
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
        return Unwatched(f"cannot connect to the system bus: {error.message}", None)
    # Our PID as /proc shows it, which `place` requires logind to see too.
    placement = place(bus, int(Path("/proc/self").readlink().name))
    login = placement if isinstance(placement, Ineligible) else served_login(placement)
    if isinstance(login, Ineligible):
        return _sleep_only(stop, bus, login.reason)
    if not login.seat and login.type not in GRAPHICAL:
        return _sleep_only(
            stop,
            bus,
            "the terminal's login session, such as an ssh login, has no desktop",
        )
    session = WatchedSession(login, runtime_dir / f"cosmic-greeter-{login.id}.lock")
    watch = LoginSessionWatch(stop, bus, session)
    # The bus registers the watch's subscriptions before it routes this later
    # call to logind, so no change after the read goes unnoticed.
    # The login session may be the terminal's or the desktop's.
    refusals: dict[Away, str] = {
        "ended": f"Login session {login.id} has ended; {ELSEWHERE}",
        "inactive": f"Login session {login.id} is not the active one on its "
        f"seat; {ELSEWHERE}",
        "locked": AWAY["locked"],
    }
    reason = _away_now(bus, session, refusals)
    if reason is not None:
        watch.close()
        raise RuntimeError(reason)
    return watch


def _sleep_only(stop: Event, bus: Gio.DBusConnection, reason: str) -> Unwatched:
    """Watch `bus` for sleep alone, unless logind is not running there."""
    watch = LoginSessionWatch(stop, bus, None)
    # Ask after subscribing, so the bus has added the subscription by the time
    # the reply arrives.
    try:
        (running,) = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "NameHasOwner",
            GLib.Variant("(s)", (LOGIND,)),
            GLib.VariantType("(b)"),
            Gio.DBusCallFlags.NONE,
            TIMEOUT,
            None,
        ).unpack()
    except GLib.Error:
        running = False
    if not running:
        watch.close()
        return Unwatched(reason, None)
    return Unwatched(reason, watch)


def _close(bus: Gio.DBusConnection) -> None:
    try:
        bus.close_sync(None)
    except GLib.Error:
        pass  # Already closed.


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


def _away_now(
    bus: Gio.DBusConnection, session: WatchedSession, messages: dict[Away, str]
) -> str | None:
    """Return why the user is away from `session` or it cannot be checked, or
    None while present. Block until logind answers or TIMEOUT passes."""
    try:
        reason = _check(get_all(bus, session.login.path, SESSION), messages)
    except GLib.Error as error:
        return f"Cannot check your login session for locks: {error.message}"
    if reason is None and session.lock_file.exists():
        return LOCK_FILE.format(session.lock_file)
    return reason


def _check(properties: GLib.Variant, messages: dict[Away, str]) -> str | None:
    """Return the message for why the user is away, or None while present."""
    # pygobject-stubs omit that lookup_value returns None for a missing value.
    state, locked = (
        cast(GLib.Variant | None, properties.lookup_value(name, GLib.VariantType(type)))
        for name, type in (("State", "s"), ("LockedHint", "b"))
    )
    if state is None or locked is None:
        return "Cannot check your login session for locks: logind gave no state."
    reason = away(state.unpack(), locked.unpack())
    return None if reason is None else messages[reason]
