"""GTK test app that reports the input it actually receives."""

# pyright: reportMissingModuleSource=false

import argparse
import json
import time
from functools import partial

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")

from gi.repository import Gdk, GLib, Gtk  # isort: skip


def log(event: str, **values: str | float | bool) -> None:
    print(json.dumps({"event": event, "time": time.monotonic(), **values}), flush=True)


def modifier_state(state: Gdk.ModifierType) -> dict[str, bool]:
    return {
        "ctrl": bool(state & Gdk.ModifierType.CONTROL_MASK),
        "shift": bool(state & Gdk.ModifierType.SHIFT_MASK),
        "alt": bool(state & Gdk.ModifierType.ALT_MASK),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keys-only", action="store_true")
    args = parser.parse_args()
    Gtk.init()
    loop = GLib.MainLoop()
    window = Gtk.Window(title="Input probe")
    window.connect("close-request", lambda *_: loop.quit())
    seat = window.get_display().get_default_seat()
    assert seat is not None

    def log_devices(event: str) -> None:
        log(
            event,
            pointer=seat.get_pointer() is not None,
            keyboard=seat.get_keyboard() is not None,
        )

    window.connect("map", lambda *_: log_devices("ready"))
    seat.connect("device-removed", lambda *_: log_devices("device-removed"))
    keyboard = Gtk.EventControllerKey()
    keyboard.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

    def on_key(
        event: str,
        controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        log(
            event,
            key=Gdk.keyval_name(keyval) or "unknown",
            # The display server's milliseconds, unaffected by a slow probe.
            event_time=controller.get_current_event_time(),
            **modifier_state(state),
        )
        return False

    keyboard.connect("key-pressed", partial(on_key, "key-press"))
    keyboard.connect("key-released", partial(on_key, "key-release"))
    window.add_controller(keyboard)
    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    area = Gtk.DrawingArea()
    area.set_size_request(640, 400)
    if args.keys_only:
        area.set_focusable(True)
    area.set_has_tooltip(True)

    def on_tooltip(
        _widget: Gtk.Widget, x: int, y: int, keyboard: bool, tooltip: Gtk.Tooltip
    ) -> bool:
        tooltip.set_text("Pointer hover feedback")
        log("tooltip", x=x, y=y, keyboard=keyboard)
        return True

    area.connect("query-tooltip", on_tooltip)
    content.append(area)
    motion = Gtk.EventControllerMotion()

    def on_motion(controller: Gtk.EventControllerMotion, x: float, y: float) -> None:
        state = controller.get_current_event_state()
        log(
            "motion",
            x=x,
            y=y,
            pressed=bool(
                state
                & (
                    Gdk.ModifierType.BUTTON1_MASK
                    | Gdk.ModifierType.BUTTON2_MASK
                    | Gdk.ModifierType.BUTTON3_MASK
                )
            ),
            middle=bool(state & Gdk.ModifierType.BUTTON2_MASK),
            right=bool(state & Gdk.ModifierType.BUTTON3_MASK),
            **modifier_state(state),
        )

    motion.connect("motion", on_motion)
    area.add_controller(motion)
    click = Gtk.GestureClick()
    click.set_button(0)

    def on_button(
        event: str, gesture: Gtk.GestureClick, count: int, x: float, y: float
    ) -> None:
        log(
            event,
            x=x,
            y=y,
            button=gesture.get_current_button(),
            count=count,
            **modifier_state(gesture.get_current_event_state()),
        )

    click.connect("pressed", partial(on_button, "press"))
    click.connect("released", partial(on_button, "release"))
    area.add_controller(click)
    entry = Gtk.Entry()
    entry.set_size_request(640, 48)
    entry.connect("changed", lambda *_: log("text", text=entry.get_text()))
    if not args.keys_only:
        content.append(entry)
    window.set_child(content)
    window.present()
    if args.keys_only:
        area.grab_focus()
    loop.run()  # type: ignore[no-untyped-call]


if __name__ == "__main__":
    main()
