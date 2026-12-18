# Physical input

## Xorg

TODO: No live GNOME Xorg desktop has been checked, including whether its portal
sends actions through XTEST devices. Remove this note when the
[live checks](#live-checks) have passed there. Until then, do not rely on
pauses instead of the emergency shortcuts.

`framewisp.xorg_physical_input` reduces an Xorg display's input to samples
that say only whether physical input occurred and whether a key, button or
touch is held (R-TAKEOVER-9 to R-TAKEOVER-11). They are not activity reports:
an attached session receives only the reports that `framewisp.activity`
coalesces from them (R-TAKEOVER-8). The detector runs as an ordinary X client,
without root access or extra permissions.

It listens for XInput 2.2 raw events on the root window from every device,
which the server delivers even while another client grabs input. It keeps the
copy of each event from the device that produced it and reads which keys and
buttons each device already holds. It ignores devices with the server's
`XTEST Device` property, which carry the portal's actions on GNOME Xorg.

Each read waits for the X server to answer, so it covers all input handled
before it. If a read takes longer than 1 second, physical input becomes
unavailable (R-TAKEOVER-10).

`framewisp.desktop_input` opens the detector once the user has approved an
attached session (R-TAKEOVER-14). Before asking the X server for input, it
checks that logind places the server's process in the login session being
shared. An X server started by a display manager outside that login session, or
from a terminal in the user's service manager, is refused. The check needs
Linux 6.5 or later.

### Limitations

- Input from XTEST devices is ignored, including xdotool, remote-control
  tools and on-screen keyboards that type through XTEST. XTEST input aimed at
  another device counts as that device's input.
- Any X client can hide a device's input, by disabling the device or marking
  it as an XTEST device. X does not isolate clients on the same display.
- A touch that began before framewisp started observing counts once it moves
  or ends. The server reports held keys and buttons, but not touches.
- Motion slower than 5 pixels per 250 ms does not count. Relative motion is
  measured in accelerated pointer units; absolute motion is scaled from the
  device's range to the screen. Other axes than position and scrolling, such
  as pen pressure, do not count.
- A device the server cannot describe counts as physical, so takeovers may
  start from it but its input is never missed.
- An X server that does not answer for over 1 second, because it stalls or
  another client grabs it, ends observation even if it then recovers. So does
  a backlog of events that takes that long to read, such as after many seconds
  of fast pointer motion without a read.
- Xwayland and other displays without XInput 2.2 report physical input as
  unavailable.

### Live checks

Run these yourself on a GNOME Xorg desktop, with a physical keyboard and mouse
and a scratch text editor on the shared monitor. Never automate user consent.
Record the GNOME, portal and framewisp versions with the results.

1. Configure and test both emergency stop shortcuts described in the README.
   In a terminal on the desktop, check that `XDG_SESSION_TYPE` is `x11` and
   `XDG_CURRENT_DESKTOP` includes `GNOME`.
2. Run `framewisp SESSION attach`. Confirm the instructions explain that
   framewisp watches for your input. Type ATTACH and approve one monitor while
   holding Shift. Confirm the terminal does not say that your input "will not
   pause agent actions", that it prints `Attached:`, and that actions stay
   resuming until a second after you release Shift.
3. Find the XTEST devices with `xinput list`. In another terminal, run
   `xinput test-xi2 --root > events.txt`, which records everything typed until
   you stop it, so type nothing private. Without touching any device, run from
   a third terminal, each after `sleep 5`: `framewisp SESSION move`, `click`,
   `scroll`, `drag`, `type` and `key`. Stop the recording, confirm that every
   raw event's source device is an XTEST device, then delete `events.txt`.
4. Confirm that none of the commands in step 3 paused actions. If one did, stop:
   the portal does not send that input through an XTEST device.
5. Start `sleep 5; framewisp SESSION drag 100 100 600 400 --duration 20` and let
   go of all devices. During the drag, move the mouse. Confirm the drag is
   cancelled, its button is released and the terminal announces a pause that
   ends 5 seconds after you stop. Repeat with a key press, a click, a scroll,
   and a touchpad or touchscreen if there is one. Wait a minute between tries,
   since the third takeover within a minute suspends actions.
6. Hold a key for 15 seconds. Confirm actions become suspended. Resume them with
   Enter in the attach terminal, then with the sharing indicator. Confirm that
   neither gesture starts a pause.
7. During a drag, press each emergency stop shortcut. Confirm the share ends.
   On a new share, lock the screen. Confirm that also ends the share, and that
   the attach command exits each time.
8. Run `DISPLAY=:99 framewisp SESSION attach` against a nested server, such as
   `Xephyr :99`. If attach starts, confirm it says before `Attached:` that your
   input will not pause actions, and that Enter suspends them.

When all pass, update the GNOME (Xorg) row in
[sharing indicator verification](sharing-indicator.md) and remove the TODO
above.

## Linux input devices

TODO: Nothing opens input devices yet, and only simulated events have been
checked. Remove this note when a service observes a seat's devices and has been
checked with real ones.

`framewisp.evdev_physical_input` reduces the events of a seat's evdev devices to
the same samples (R-ACTIVITY-2 to R-ACTIVITY-4), for desktops where an ordinary
client cannot see all input. It is given open devices; choosing them, opening
them and noticing unplugged ones is up to its caller. When the kernel drops
events because they were read too slowly, it counts that as input and reads the
held keys again.

### Limitations

- A program that grabs a device, such as a key remapper, hides that device's
  input, and the kernel does not say so. A key held at that moment counts as
  held until the device is removed. The caller must handle grabbed devices and
  also pass the virtual device the program types through.
- Every device passed counts as physical, so the caller must leave out devices
  that replay software input.
- Unplugging a device and losing access to it look the same when reading it. The
  caller must confirm an unplug, or physical input becomes unavailable.
- Relative motion is measured in device counts, so a high-resolution mouse
  counts after a shorter movement.
- A finger or palm resting on a touchpad counts as a held button.
- A still finger on a touchscreen or touchpad that does not report `BTN_TOUCH`
  looks idle, so the caller must not observe a seat that has one.
- A pen near its tablet counts only when it moves, touches or presses a button.
  Other axes than pointer position and wheels, such as joysticks, hats and touch
  rings, do not count.
