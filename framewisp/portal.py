"""A user-approved desktop portal connection held by an attached or teaching session's runner."""

# pyright: reportMissingModuleSource=false

import uuid
from collections.abc import Iterable
from threading import Event
from typing import cast

import gi
from gi.repository import Gio, GLib

PORTAL = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
REMOTE = "org.freedesktop.portal.RemoteDesktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"


def dispatch_events() -> None:
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)


def watch_layout(changed: Event) -> None:
    """Invalidate the portal's one-time Start result on any monitor change."""
    # Initializing GTK connects to the desktop. Only do so for attached input.
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, Gtk

    Gtk.init_check()
    display = Gdk.Display.get_default()
    if display is None or not display.get_monitors().get_n_items():
        changed.set()
        return

    def invalidate(*_args: object) -> None:
        changed.set()

    # The portal need not identify a particular GDK monitor. Never use GDK
    # dimensions to guess the coordinate space of the shared stream.
    monitors = display.get_monitors()
    monitors.connect("items-changed", invalidate)
    for index in range(monitors.get_n_items()):
        monitor = monitors.get_item(index)
        assert isinstance(monitor, Gdk.Monitor)
        for prop in ("geometry", "scale", "scale-factor"):
            monitor.connect(f"notify::{prop}", invalidate)


class DesktopPortal:
    def __init__(self, stop: Event):
        # Why `stop` was set, when the portal set it: the user revoked the share
        # from the desktop, or the bus connection was lost (a failure).
        self.revoked = False
        self.lost: str | None = None
        self.stop = stop
        address = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
        self.bus = Gio.DBusConnection.new_for_address_sync(
            address,
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
            | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None,
            None,
        )
        self.bus.set_exit_on_close(False)
        self.bus.connect("closed", self.connection_closed)
        self.session: str | None = None
        self.subscription: int | None = None
        self.node = 0
        self.size: tuple[int, int] | None = None
        self.layout_changed = Event()

    def request(
        self,
        interface: str,
        method: str,
        signature: str,
        arguments: Iterable[object],
        options: dict[str, GLib.Variant],
    ) -> dict[str, object]:
        token = "framewisp_" + uuid.uuid4().hex
        sender = self.bus.get_unique_name()
        assert sender is not None
        path = (
            "/org/freedesktop/portal/desktop/request/"
            + sender[1:].replace(".", "_")
            + "/"
            + token
        )
        response: list[tuple[int, dict[str, object]]] = []

        def received(
            connection: Gio.DBusConnection,
            sender: str,
            path: str,
            interface: str,
            signal: str,
            parameters: GLib.Variant,
            data: object,
        ) -> None:
            response.append(parameters.unpack())

        subscription = self.bus.signal_subscribe(
            PORTAL,
            "org.freedesktop.portal.Request",
            "Response",
            path,
            None,
            Gio.DBusSignalFlags.NONE,
            received,
            None,
        )
        try:
            self.call(
                interface,
                method,
                signature,
                (*arguments, options | {"handle_token": GLib.Variant("s", token)}),
            )
            while not response:
                dispatch_events()
                if self.stop.wait(0.02):
                    self.close()
                    raise self.interruption(
                        "Stopped while waiting for desktop permission."
                    )
            code, result = response[0]
            if code:
                raise RuntimeError(
                    f"Desktop permission request {method} was cancelled or denied."
                )
            return result
        finally:
            self.bus.signal_unsubscribe(subscription)

    def call(
        self, interface: str, method: str, signature: str, arguments: object
    ) -> GLib.Variant:
        return self.bus.call_sync(
            PORTAL,
            PATH,
            interface,
            method,
            GLib.Variant(signature, arguments),
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )

    def open(self, *, allow_input: bool) -> None:
        interface = REMOTE if allow_input else SCREENCAST
        result = self.request(
            interface,
            "CreateSession",
            "(a{sv})",
            (),
            {
                "session_handle_token": GLib.Variant(
                    "s", "framewisp_" + uuid.uuid4().hex
                ),
            },
        )
        self.session = cast(str, result["session_handle"])

        def closed(
            connection: Gio.DBusConnection,
            sender: str,
            path: str,
            interface: str,
            signal: str,
            parameters: GLib.Variant,
            data: object,
        ) -> None:
            self.revoked = True
            self.stop.set()

        self.subscription = self.bus.signal_subscribe(
            PORTAL,
            "org.freedesktop.portal.Session",
            "Closed",
            self.session,
            None,
            Gio.DBusSignalFlags.NONE,
            closed,
            None,
        )
        if allow_input:
            self.request(
                REMOTE,
                "SelectDevices",
                "(oa{sv})",
                (self.session,),
                {
                    "types": GLib.Variant("u", 3),
                    "persist_mode": GLib.Variant("u", 0),
                },
            )
        self.request(
            SCREENCAST,
            "SelectSources",
            "(oa{sv})",
            (self.session,),
            {
                "types": GLib.Variant("u", 1),
                "multiple": GLib.Variant("b", False),
                "cursor_mode": GLib.Variant("u", 2),
            },
        )
        print(
            (
                "Approve keyboard/pointer access and select one monitor in the desktop dialog."
                if allow_input
                else "Select one monitor to record in the desktop dialog."
            ),
            flush=True,
        )
        if allow_input:
            watch_layout(self.layout_changed)
        result = self.request(interface, "Start", "(osa{sv})", (self.session, ""), {})
        if allow_input and result.get("devices") != 3:
            raise RuntimeError(
                "Attach requires both keyboard and pointer permission. "
                "Allow remote interaction in the desktop dialog and attach again."
            )
        streams = cast(list[tuple[int, dict[str, object]]], result.get("streams", []))
        if len(streams) != 1:
            raise RuntimeError("Share exactly one monitor in the desktop dialog.")
        self.node, properties = streams[0]
        match properties.get("size"):
            case (int(w), int(h)) if (
                type(w) is int and type(h) is int and w > 0 and h > 0
            ):
                self.size = (w, h)
            case _:
                self.size = None
        # COSMIC creates its EI devices on the first Notify call. Zero motion
        # starts that handshake without changing the pointer's position.
        if allow_input:
            self.input("NotifyPointerMotion", "dd", 0.0, 0.0)
        if allow_input and self.stop.wait(0.1):
            raise self.interruption("Attach stopped during input setup.")

    def input(self, method: str, signature: str, *values: object) -> None:
        options: dict[str, GLib.Variant] = {}
        self.call(
            REMOTE,
            method,
            "(oa{sv}" + signature + ")",
            (self.session, options, *values),
        )

    def capture_fd(self) -> int:
        result, descriptors = self.bus.call_with_unix_fd_list_sync(
            PORTAL,
            PATH,
            SCREENCAST,
            "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (self.session, {})),
            GLib.VariantType.new("(h)"),
            Gio.DBusCallFlags.NONE,
            2000,
            None,
            None,
        )
        assert descriptors is not None
        return descriptors.get(result.unpack()[0])

    def interruption(self, message: str) -> Exception:
        """A lost bus fails the share; any other stop cancels what was waiting."""
        return RuntimeError(self.lost) if self.lost else InterruptedError(message)

    def connection_closed(
        self, connection: Gio.DBusConnection, remote: bool, error: GLib.Error | None
    ) -> None:
        # `close` also emits this signal, with neither flag set.
        if remote or error is not None:
            self.lost = "The session bus connection closed" + (
                f": {error.message}" if error is not None else "."
            )
        self.stop.set()

    def close(self) -> None:
        # Losing this private bus connection revokes all its portal sessions.
        # Close locally before waiting for workers; a stuck RPC must not delay revocation.
        if not self.bus.is_closed():
            try:
                self.bus.close_sync(None)
            except GLib.Error:
                pass
