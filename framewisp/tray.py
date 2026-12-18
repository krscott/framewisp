"""The sharing indicator: a StatusNotifierItem and its D-Bus menu.

An attached session's indicator also shows its action state and lets the user
suspend and resume actions. Each menu item does one thing, so a click on a
menu opened before the state changed cannot reverse the change.
"""

# pyright: reportMissingModuleSource=false

import sys
from pathlib import Path
from threading import Event

import gi
from gi.repository import Gio, GLib

from framewisp.takeover import ActionGate, ActionStateName

WATCHER = "org.kde.StatusNotifierWatcher"
ITEM = "org.kde.StatusNotifierItem"
MENU = "com.canonical.dbusmenu"
ITEM_PATH = "/StatusNotifierItem"
MENU_PATH = "/Menu"
LABEL = "framewisp desktop share is active"
# Menu item IDs. The root is 0.
STOP, STATE, SUSPEND, RESUME = 1, 2, 3, 4
STATES: dict[ActionStateName, str] = {
    "enabled": "Agent actions enabled",
    "paused": "Agent actions paused while you use the desktop",
    "suspended": "Agent actions suspended until you resume them",
    "resuming": "Agent actions resume once you stop using the desktop",
}
# Badges drawn over the logo, in its 128-unit view box, so each action state
# has its own icon.
BADGES: dict[ActionStateName, str] = {
    "enabled": "",
    "paused": (
        '<circle cx="96" cy="96" r="30" fill="#f5a623" stroke="#151932" stroke-width="4"/>'
        '<path d="M88 84V108M104 84V108" stroke="#151932" stroke-width="9"/>'
    ),
    "suspended": (
        '<circle cx="96" cy="96" r="30" fill="#d0312d" stroke="#151932" stroke-width="4"/>'
        '<path d="M80 96H112" stroke="#ffffff" stroke-width="10"/>'
    ),
    "resuming": (
        '<circle cx="96" cy="96" r="30" fill="#3366cc" stroke="#151932" stroke-width="4"/>'
        '<circle cx="80" cy="96" r="6" fill="#ffffff"/>'
        '<circle cx="96" cy="96" r="6" fill="#ffffff"/>'
        '<circle cx="112" cy="96" r="6" fill="#ffffff"/>'
    ),
}
# Theme icons for when the logo cannot be rendered.
FALLBACK_ICONS: dict[ActionStateName, str] = {
    "enabled": "camera-photo",
    "paused": "media-playback-pause",
    "suspended": "process-stop",
    "resuming": "appointment-soon",
}
UNAVAILABLE = (
    "Sharing indicator unavailable: no compatible tray host or registration failed. "
    "Stop with framewisp --stop-sharing (your configured shortcut) or Ctrl+C in this terminal."
)


def interface_xml(
    name: str,
    properties: dict[str, GLib.Variant],
    methods: dict[str, tuple[str, str]],
    signals: dict[str, str],
) -> str:
    """Describe the fixed interfaces without duplicating property signatures."""
    entries = [
        f'<property name="{key}" type="{value.get_type_string()}" access="read"/>'
        for key, value in properties.items()
    ]
    for method, (inputs, outputs) in methods.items():
        args: list[str] = []
        for direction, signature in [("in", inputs), ("out", outputs)]:
            for argument in signature.split():
                args.append(f'<arg type="{argument}" direction="{direction}"/>')
        entries.append(f'<method name="{method}">{"".join(args)}</method>')
    for signal, signature in signals.items():
        arguments = "".join(f'<arg type="{arg}"/>' for arg in signature.split())
        entries.append(f'<signal name="{signal}">{arguments}</signal>')
    return f'<node><interface name="{name}">{"".join(entries)}</interface></node>'


def icon_pixmaps() -> dict[ActionStateName, GLib.Variant]:
    """Render the icon of each action state, or no pixmaps without a loader."""
    pixmaps: dict[ActionStateName, GLib.Variant] = {}
    try:
        logo = Path(__file__).with_name("logo-monochrome.svg").read_text("utf-8")
        # Keep the menu available even without the icon loader.
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        for state, badge in BADGES.items():
            svg = logo.replace("</svg>", f"{badge}</svg>").encode()
            icon = GdkPixbuf.Pixbuf.new_from_stream_at_scale(
                Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(svg)),
                32,
                32,
                True,
                None,
            )
            if icon is None:
                raise ValueError("the image loader returned no image")
            # GdkPixbuf supplies RGBA. StatusNotifierItem expects network-order ARGB.
            rgba = icon.get_pixels()
            argb = bytearray(len(rgba))
            argb[0::4] = rgba[3::4]
            argb[1::4] = rgba[0::4]
            argb[2::4] = rgba[1::4]
            argb[3::4] = rgba[2::4]
            pixmaps[state] = GLib.Variant("a(iiay)", [(32, 32, bytes(argb))])
    except (ImportError, OSError, ValueError, GLib.Error) as error:
        print(f"Cannot load sharing indicator icon: {error}", file=sys.stderr)
        return {state: GLib.Variant("a(iiay)", []) for state in BADGES}
    return pixmaps


class SharingIndicator:
    """Offer the sharing indicator to the desktop's tray when it has a host.

    Every call to the watcher is asynchronous, so an unresponsive watcher cannot
    block input cancellation or the foreground-terminal check. With a gate, the
    indicator offers suspend and resume; `show` displays the action state.
    """

    def __init__(
        self, bus: Gio.DBusConnection, stop: Event, gate: ActionGate | None = None
    ):
        self.bus = bus
        self.stop = stop
        self.gate = gate
        self.objects: list[int] = []
        self.watch = 0
        self.proxy: Gio.DBusProxy | None = None
        self.closed = False
        self.registered = False
        self.registering = False
        self.generation = 0
        self.available: bool | None = None
        self.icons = icon_pixmaps()
        self.revision = 1
        self.properties = {
            ITEM: {
                "Category": GLib.Variant("s", "SystemServices"),
                "Id": GLib.Variant("s", "framewisp-sharing"),
                "Title": GLib.Variant("s", LABEL),
                "Status": GLib.Variant("s", "Active"),
                "WindowId": GLib.Variant("u", 0),
                "IconName": GLib.Variant("s", ""),
                "IconPixmap": self.icons["enabled"],
                "OverlayIconName": GLib.Variant("s", ""),
                "OverlayIconPixmap": GLib.Variant("a(iiay)", []),
                "AttentionIconName": GLib.Variant("s", ""),
                "AttentionIconPixmap": GLib.Variant("a(iiay)", []),
                "AttentionMovieName": GLib.Variant("s", ""),
                "ToolTip": GLib.Variant("(sa(iiay)ss)", ("", [], "", "")),
                "ItemIsMenu": GLib.Variant("b", True),
                "Menu": GLib.Variant("o", MENU_PATH),
            },
            MENU: {
                "Version": GLib.Variant("u", 3),
                "TextDirection": GLib.Variant("s", "ltr"),
                "Status": GLib.Variant("s", "normal"),
                "IconThemePath": GLib.Variant("as", []),
            },
        }

        def item(label: str, enabled: bool = True) -> dict[str, GLib.Variant]:
            return {
                "label": GLib.Variant("s", label),
                "enabled": GLib.Variant("b", enabled),
                "visible": GLib.Variant("b", True),
            }

        # Menu items in display order. Only an attached session has actions.
        self.items = {STOP: item("Stop sharing")}
        if gate is not None:
            self.items = {
                STATE: item("", enabled=False),
                SUSPEND: item("Suspend actions"),
                RESUME: item("Resume actions"),
                **self.items,
            }
        self.display("enabled" if gate is None else gate.state())

    def display(self, state: ActionStateName) -> None:
        """Set the properties that show the action state, without signals."""
        icon = self.icons[state]
        name = "" if icon.n_children() else FALLBACK_ICONS[state]
        item = self.properties[ITEM]
        item["IconPixmap"] = icon
        item["IconName"] = GLib.Variant("s", name)
        title, hint = LABEL, "Open the menu to stop sharing."
        if self.gate is not None:
            title = f"{LABEL}: {STATES[state].lower()}"
            action = "resume" if state == "suspended" else "suspend"
            hint = f"Open the menu to {action} agent actions or stop sharing."
            self.items[STATE]["label"] = GLib.Variant("s", STATES[state])
            self.items[SUSPEND]["visible"] = GLib.Variant("b", state != "suspended")
            self.items[RESUME]["visible"] = GLib.Variant("b", state == "suspended")
        item["Title"] = GLib.Variant("s", title)
        item["ToolTip"] = GLib.Variant(
            "(sa(iiay)ss)", (name, icon.unpack(), title, hint)
        )

    def show(self, state: ActionStateName) -> None:
        """Display a new action state and tell the host to refresh it."""
        self.display(state)
        if not self.objects:
            return
        self.revision += 1
        try:
            for signal in ("NewIcon", "NewTitle", "NewToolTip"):
                self.bus.emit_signal(None, ITEM_PATH, ITEM, signal, None)
            self.bus.emit_signal(
                None,
                MENU_PATH,
                MENU,
                "LayoutUpdated",
                GLib.Variant("(ui)", (self.revision, 0)),
            )
        except GLib.Error as error:
            # The share is ending; the terminal still announces the state.
            print(f"Cannot update the sharing indicator: {error}", file=sys.stderr)

    def start(self) -> None:
        methods = {
            ITEM: {
                "ContextMenu": ("i i", ""),
                "Activate": ("i i", ""),
                "SecondaryActivate": ("i i", ""),
                "Scroll": ("i s", ""),
            },
            MENU: {
                "GetLayout": ("i i as", "u (ia{sv}av)"),
                "GetGroupProperties": ("ai as", "a(ia{sv})"),
                "GetProperty": ("i s", "v"),
                "Event": ("i s v u", ""),
                "EventGroup": ("a(isvu)", "ai"),
                "AboutToShow": ("i", "b"),
                "AboutToShowGroup": ("ai", "ai ai"),
            },
        }
        signals = {
            ITEM: {"NewIcon": "", "NewTitle": "", "NewToolTip": ""},
            MENU: {"LayoutUpdated": "u i"},
        }
        for name, path in [(ITEM, ITEM_PATH), (MENU, MENU_PATH)]:
            info = Gio.DBusNodeInfo.new_for_xml(
                interface_xml(name, self.properties[name], methods[name], signals[name])
            ).interfaces[0]
            self.objects.append(
                self.bus.register_object(path, info, self.method, self.property, None)
            )
        self.watch = Gio.bus_watch_name_on_connection(
            self.bus,
            WATCHER,
            Gio.BusNameWatcherFlags.NONE,
            self.appeared,
            self.vanished,
        )

    def report(self, available: bool) -> None:
        if self.available != available:
            print(
                (
                    "Sharing indicator registered; the desktop controls its visibility and placement."
                    if available
                    else UNAVAILABLE
                ),
                file=sys.stderr,
                flush=True,
            )
            self.available = available

    def appeared(self, bus: Gio.DBusConnection, name: str, unique_name: str) -> None:
        generation = self.generation

        def created(source: object, result: Gio.AsyncResult, data: object) -> None:
            if self.closed or generation != self.generation:
                return
            try:
                self.proxy = Gio.DBusProxy.new_finish(result)
                self.proxy.connect(
                    "g-properties-changed", lambda *args: self.check_host()
                )
                self.proxy.connect("g-signal", lambda *args: self.refresh_host())
                self.check_host()
            except GLib.Error:
                self.report(False)

        Gio.DBusProxy.new(
            bus,
            Gio.DBusProxyFlags.DO_NOT_AUTO_START,
            None,
            unique_name,
            "/StatusNotifierWatcher",
            WATCHER,
            None,
            created,
            None,
        )

    def vanished(self, bus: Gio.DBusConnection, name: str) -> None:
        self.generation += 1
        self.proxy = None
        self.registered = False
        self.registering = False
        if not self.closed:
            self.report(False)

    def check_host(self) -> None:
        proxy = self.proxy
        if self.closed or proxy is None:
            return
        host = proxy.get_cached_property("IsStatusNotifierHostRegistered")
        if host is None or not host.unpack():
            self.report(False)
            return
        if self.registered:
            self.report(True)
            return
        if self.registering:
            return
        self.registering = True
        generation = self.generation

        def completed(source: object, result: Gio.AsyncResult, data: object) -> None:
            if self.closed or generation != self.generation:
                return
            self.registering = False
            try:
                proxy.call_finish(result)
                self.registered = True
                self.check_host()
            except GLib.Error:
                self.registered = False
                self.report(False)

        proxy.call(
            "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (ITEM_PATH,)),
            Gio.DBusCallFlags.NONE,
            2000,
            None,
            completed,
            None,
        )

    def refresh_host(self) -> None:
        # Watchers can announce hosts without emitting PropertiesChanged.
        proxy = self.proxy
        generation = self.generation
        if self.closed or proxy is None:
            return

        def completed(source: object, result: Gio.AsyncResult, data: object) -> None:
            if self.closed or generation != self.generation:
                return
            try:
                value = proxy.call_finish(result).get_child_value(0).get_variant()
                proxy.set_cached_property("IsStatusNotifierHostRegistered", value)
                self.check_host()
            except GLib.Error:
                self.report(False)

        proxy.call(
            "org.freedesktop.DBus.Properties.Get",
            GLib.Variant("(ss)", (WATCHER, "IsStatusNotifierHostRegistered")),
            Gio.DBusCallFlags.NONE,
            2000,
            None,
            completed,
            None,
        )

    def property(
        self, bus: Gio.DBusConnection, sender: str, path: str, interface: str, name: str
    ) -> GLib.Variant:
        return self.properties[interface][name]

    def node_properties(self, node: int, names: list[str]) -> dict[str, GLib.Variant]:
        properties = (
            {"children-display": GLib.Variant("s", "submenu")}
            if node == 0
            else self.items[node]
        )
        return {
            key: value for key, value in properties.items() if not names or key in names
        }

    def known(self, node: int) -> bool:
        return node == 0 or node in self.items

    def event(self, node: int, event: str) -> None:
        if event != "clicked":
            return
        if node == STOP:
            self.stop.set()
        elif self.gate is not None and node == SUSPEND:
            self.gate.suspend()
        elif self.gate is not None and node == RESUME:
            self.gate.resume()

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
        args = parameters.unpack()
        if interface == ITEM:
            invocation.return_value(None)
            return
        result: GLib.Variant | None = None
        if method == "GetLayout":
            parent, depth, names = args
            if not self.known(parent):
                invocation.return_dbus_error(
                    "com.canonical.dbusmenu.Error.InvalidMenuItem", "Unknown menu item"
                )
                return
            children = (
                [
                    GLib.Variant(
                        "(ia{sv}av)", (node, self.node_properties(node, names), [])
                    )
                    for node, properties in self.items.items()
                    # Hosts that ignore "visible" must not show hidden items.
                    if properties["visible"].unpack()
                ]
                if parent == 0 and depth != 0
                else []
            )
            result = GLib.Variant(
                "(u(ia{sv}av))",
                (
                    self.revision,
                    (parent, self.node_properties(parent, names), children),
                ),
            )
        elif method == "GetGroupProperties":
            nodes, names = args
            result = GLib.Variant(
                "(a(ia{sv}))",
                (
                    [
                        (node, self.node_properties(node, names))
                        for node in (nodes or [0, *self.items])
                        if self.known(node)
                    ],
                ),
            )
        elif method == "GetProperty":
            node, name = args
            properties = self.node_properties(node, []) if self.known(node) else {}
            if name not in properties:
                invocation.return_dbus_error(
                    "com.canonical.dbusmenu.Error.InvalidProperty",
                    "Unknown menu property",
                )
                return
            result = GLib.Variant("(v)", (properties[name],))
        elif method == "Event":
            self.event(args[0], args[1])
        elif method == "EventGroup":
            errors: list[int] = []
            for node, event, _data, _timestamp in args[0]:
                if not self.known(node):
                    errors.append(node)
                else:
                    self.event(node, event)
            result = GLib.Variant("(ai)", (errors,))
        elif method == "AboutToShow":
            result = GLib.Variant("(b)", (False,))
        elif method == "AboutToShowGroup":
            result = GLib.Variant(
                "(aiai)", ([], [node for node in args[0] if not self.known(node)])
            )
        invocation.return_value(result)

    def close(self) -> None:
        self.closed = True
        if self.watch:
            Gio.bus_unwatch_name(self.watch)
            self.watch = 0
        for registration in self.objects:
            self.bus.unregister_object(registration)
        self.objects.clear()
        self.proxy = None
