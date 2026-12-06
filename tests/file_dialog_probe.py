"""Print what the portal offers and, given a method, open a file dialog and print its answer."""

# pyright: reportMissingModuleSource=false
import json
import re
import sys

from gi.repository import Gio, GLib

PORTAL = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"

method = sys.argv[1] if len(sys.argv) > 1 else None
bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
loop = GLib.MainLoop.new(None, False)


def report(event: str, **values: object) -> None:
    print(json.dumps({"event": event} | values), flush=True)


def responded(
    connection: Gio.DBusConnection,
    sender: str | None,
    path: str,
    interface: str,
    signal: str,
    parameters: GLib.Variant,
) -> None:
    code, results = parameters.unpack()
    report("response", code=code, uris=results.get("uris", []))


def call(
    name: str, path: str, interface: str, member: str, arguments: GLib.Variant | None
) -> tuple[object, ...]:
    reply = bus.call_sync(
        name,
        path,
        interface,
        member,
        arguments,
        None,
        Gio.DBusCallFlags.NONE,
        20000,
        None,
    )
    result: tuple[object, ...] = reply.unpack()
    return result


bus.signal_subscribe(
    PORTAL,
    "org.freedesktop.portal.Request",
    "Response",
    None,
    None,
    Gio.DBusSignalFlags.NONE,
    responded,
)
activatable = call(
    "org.freedesktop.DBus",
    "/org/freedesktop/DBus",
    "org.freedesktop.DBus",
    "ListActivatableNames",
    None,
)[0]
if method is not None:
    options = (
        {"current_name": GLib.Variant("s", "chosen.txt")}
        if method == "SaveFile"
        else {}
    )
    call(
        PORTAL,
        PATH,
        "org.freedesktop.portal.FileChooser",
        method,
        GLib.Variant("(ssa{sv})", ("", "Probe dialog", options)),
    )
introspection = call(
    PORTAL, PATH, "org.freedesktop.DBus.Introspectable", "Introspect", None
)[0]
pids = [
    call(
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "GetConnectionUnixProcessID",
        GLib.Variant("(s)", (name,)),
    )[0]
    for name in (PORTAL, "org.freedesktop.impl.portal.desktop.gtk")
]
interfaces = re.findall(r'<interface name="([^"]+)"', str(introspection))
report("ready", activatable=activatable, interfaces=interfaces, pids=pids)
loop.run()  # type: ignore[no-untyped-call]
