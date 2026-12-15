"""Full-screen GTK click counter for benchmark_control_loop.py."""

# pyright: reportMissingModuleSource=false

import sys

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # isort: skip


def main() -> None:
    value = int(sys.argv[1])
    Gtk.init()
    loop = GLib.MainLoop()
    window = Gtk.Window(title="Framewisp latency target")
    window.connect("close-request", lambda *_: loop.quit())
    colors = Gtk.CssProvider()
    # pygobject-stubs lacks annotations for the GTK 4.10 loader.
    colors.load_from_data(  # type: ignore[no-untyped-call]
        b".zero { background: #202020; } .one { background: #dedede; }"
    )
    Gtk.StyleContext.add_provider_for_display(
        window.get_display(), colors, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    strip = Gtk.Box(homogeneous=True)
    strip.set_direction(Gtk.TextDirection.LTR)
    strip.set_valign(Gtk.Align.CENTER)
    strip.set_size_request(-1, 96)
    cells = [Gtk.Box() for _ in range(16)]
    for cell in cells:
        strip.append(cell)
    window.set_child(strip)

    def paint() -> None:
        for index, cell in enumerate(cells):
            cell.set_css_classes(["one" if value & (1 << index) else "zero"])

    def increment(_click: Gtk.GestureClick, _count: int, _x: float, _y: float) -> None:
        nonlocal value
        value += 1
        paint()

    click = Gtk.GestureClick()
    click.set_button(1)
    click.connect("released", increment)
    window.add_controller(click)
    paint()
    window.fullscreen()
    window.present()
    # pygobject-stubs omits the return type of MainLoop.run.
    loop.run()  # type: ignore[no-untyped-call]


if __name__ == "__main__":
    main()
