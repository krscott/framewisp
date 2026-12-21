# Sharing indicator verification

The sharing indicator uses org.kde.StatusNotifierItem and com.canonical.dbusmenu through
Gio, already present in the Nix package and development environment. Normal use
requires the user's session bus and portal, without root access.

## Desktop setup

- KDE Plasma: enable the system tray and allow the framewisp indicator in its settings.
- COSMIC: include the status area applet in the panel or dock.
- GNOME: install and enable a compatible StatusNotifierItem/AppIndicator extension,
  such as AppIndicator and KStatusNotifierItem Support.

The desktop controls placement, overflow, panel auto-hide, and visibility.
A successful registration is not proof that the user can see the indicator.

## Verification status

Automated tests use an isolated real D-Bus daemon to check the active-sharing
properties, icon pixels, menu access, stop event, suspend and resume items,
action state icons and labels, input cancellation with held
Ctrl/Shift and pointer button release, object removal, missing-host diagnostic,
and registration after watcher restart. They also run the real runner of an attached session with
a stand-in portal and a fake watcher to check its indicator, stop menu, and missing-host
diagnostic. Desktop share tests cover `--stop-sharing`,
suspended runners, terminal loss, exit signals, and cancellation.

Do not treat protocol tests as desktop acceptance. Record desktop, portal, and
GNOME extension versions when running the following checks on each desktop.

| Desktop | Desktop version | Extension version | Visual and live portal checks |
| --- | --- | --- | --- |
| KDE Plasma | Not tested | Not applicable | Pending |
| COSMIC | Not recorded | Not applicable | Visual check passed; the indicator's stop button works. Other live checks pending |
| GNOME (Xorg) | 42.9 on Ubuntu 22.04; xdg-desktop-portal 1.14.4, -gnome 42.1 | Ubuntu AppIndicators 42 | Visual check passed; the indicator's stop works. Every input command and screenshot freshness passed. Held Shift and button released after an emergency stop, SIGKILL of a suspended runner, and terminal loss. Shortcuts and installed package pending |
| GNOME (Wayland) | Not tested | Not tested | Pending |

## Live checks

Configure and test both emergency stop shortcuts described in the README.
Start `framewisp SESSION attach` yourself in a foreground desktop terminal,
type ATTACH, and approve sharing for one monitor. Never automate user consent.

On GNOME on Xorg, and on COSMIC with the [activity service](activity-service.md)
installed, your own input on the desktop, including typing a command, pauses
actions and cancels the one in progress. Start agent commands with `sleep 10;`.
To check a stop during input, start both with one command, then keep your hands
off:
`(sleep 15; framewisp --stop-sharing) & sleep 10; framewisp SESSION drag X Y X2 Y2 --duration 20`.
On GNOME on Xorg, also run the [physical input live checks](physical-input.md#live-checks).

1. Confirm the indicator, active-sharing label or tooltip, and "Stop sharing" menu.
2. Choose "Stop sharing" while idle. Verify screenshot and input requests fail and
   the user's apps stay open and usable.
3. Reattach with fresh approval. Start a long drag with Ctrl and Shift held,
   then choose "Stop sharing". Confirm cancellation and release of the pointer
   button and modifiers. Confirm later screenshot/input requests fail.
4. Reattach separately for `--stop-sharing`, Ctrl+C, terminal closure, runner exit,
   forced runner death, and portal revocation. Confirm each removes the indicator.
5. Verify `--stop-sharing` during held-modifier input and after suspending the
   runner with SIGSTOP. Confirm the desktop share ends and the indicator disappears.
   On X11, one second after each stop in steps 3 to 5, check that
   `xinput query-state "Virtual core XTEST keyboard"` and the matching
   `pointer` device report nothing `down`.
6. Disable the compatible tray host, then attach again. Confirm the terminal
   diagnostic explains `framewisp --stop-sharing` and Ctrl+C, and both still work.
7. Repeat with the installed Nix package and with `nix develop`. Record the package
   revision and required desktop setup alongside the version results.
8. Drag a window with `framewisp SESSION drag`, then take a screenshot at once.
   Confirm it shows the new position (R-ATTACH-7). Repeat a few times.
9. On a Wayland desktop, run an X11 app such as `GDK_BACKEND=x11 framewisp-demo`.
   Confirm screenshots show it and input reaches it through Xwayland. Not yet
   checked on any desktop.
10. At 100%, 150% and 200% scale, share the monitor showing `framewisp-demo`
    (R-ATTACH-8, R-ATTACH-9). Run `framewisp SESSION screenshot --json screen.png`.
    Check the first generation is non-null and the dimensions match the PNG.
    Use its native pixels and
    `--geometry-generation NUMBER` on each pointer command. Move to a corner,
    click the checkbox, scroll the list and drag the slider. Confirm each result
    in a fresh screenshot. Try a click at X equal to the PNG width and one with
    a different generation. Both must fail without moving the pointer.
11. Change the scale or resolution while sharing. Check that a new screenshot
    reports a null generation, pointer commands fail and typing into a focused
    demo field still works. Reattach with fresh approval and repeat step 10.
12. On COSMIC, then GNOME and KDE where available, repeat step 10 at fractional
    scale with two Python readers using [Client.stream()](../README.md#observe-a-headless-or-attached-session).
    Check the consent text mentions continuous viewing before confirming.
    Confirm the first frame matches the selected monitor, including the cursor,
    and its dimensions match a PNG. Leave one reader idle. Verify the other
    sees intermediate positions during a long drag. Change resolution and
    check the new frame dimensions and rejection of the old click generation.
13. With a reader waiting in `after()`, revoke permission from the desktop.
    Check that both readers stop, a retained view is still readable, and
    neither subscription follows a new share. Repeat with the emergency
    shortcut and terminal closure. Check capture ends after the last reader
    closes while screenshot and keyboard commands still work.
14. Press Enter in the attach terminal. Confirm the terminal announces the
    suspension and the indicator shows the suspended icon, label and "Resume
    actions". Check that a click fails without moving the pointer while a
    screenshot works. Press Enter at once, then hold Enter for 3 seconds:
    actions stay suspended. Choose "Resume actions", then "Suspend actions"
    during a long drag. Confirm the drag is cancelled and its button released.
    Wait 2 seconds, then resume with Enter on an empty line. Check "Stop
    sharing", Ctrl+C and the emergency shortcut while suspended.
