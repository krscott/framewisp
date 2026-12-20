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
checks that the server's `XFree86_VT` root window property names the virtual
terminal that logind gives for the login session being shared. Nested, virtual
and forwarded X servers are refused, as is a desktop without a virtual
terminal, such as one on a second seat.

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
- An Xorg server that shares the desktop's virtual terminal, started with
  `-sharevts`, cannot be told from the desktop's own if `DISPLAY` names it.
- Xwayland and other displays without XInput 2.2 report physical input as
  unavailable.

### Live checks

Run these yourself on a GNOME Xorg desktop, with a physical keyboard and mouse
and a scratch text editor on the shared monitor. Never automate user consent.
Record the GNOME, portal and framewisp versions with the results.

Anything you type or click on that desktop is physical input, including these
commands. Each takeover pauses actions for 5 seconds, and the third within a
minute suspends them. Paste commands, then keep your hands off until they end,
and resume actions first if they are suspended.

1. Configure and test both emergency stop shortcuts described in the README.
   In a terminal on the desktop, check that `XDG_SESSION_TYPE` is `x11`,
   `XDG_CURRENT_DESKTOP` includes `GNOME`, and
   `xprop -root XFree86_VT` and `loginctl show-session "$XDG_SESSION_ID" -p VTNr`
   give the same number. If `XDG_SESSION_ID` is unset, take the ID of your
   desktop from `loginctl`.
2. Run `framewisp SESSION attach`. Confirm the instructions explain that
   framewisp watches for your input. Type ATTACH, then hold Shift while you
   approve one monitor. Confirm the terminal prints `Attached:` without saying
   that your input "will not pause agent actions", and that actions stay
   resuming until a second after you release Shift.
3. Take a screenshot with `framewisp SESSION screenshot screen.png` and choose
   a point `X Y` inside the editor. Save this as a Bash script, run it and touch
   nothing until it ends. It records all input while it runs.

   ```sh
   sleep 10
   events=$(mktemp)
   xinput test-xi2 --root > "$events" & recorder=$!
   trap 'kill $recorder; echo "Recorded in $events"' EXIT
   sleep 1
   framewisp SESSION move X Y
   framewisp SESSION click X Y
   framewisp SESSION scroll X Y down
   framewisp SESSION drag X Y X2 Y2
   framewisp SESSION type hello
   framewisp SESSION key ctrl+a
   ```

   Confirm that every command succeeded and the attach terminal announced no
   pause after the first 10 seconds. In the recording, the source of each raw
   event is the number in parentheses, as in `device: 2 (4)`. Confirm that
   `xinput list` names each source as an XTEST device. If not, the portal sends
   actions another way and they will pause themselves. Delete the recording.
4. Run `sleep 10; framewisp SESSION drag X Y X2 Y2 --duration 20`. During the
   drag, move the mouse. Confirm the drag is cancelled, its button is released
   and the terminal announces a pause that ends 5 seconds after you stop. Wait
   a minute, then repeat with a key press, a click, a scroll, and a touchpad or
   touchscreen if there is one.
5. With actions enabled, hold a key for over 15 seconds. Confirm actions become
   suspended. Resume them with Enter in the attach terminal. Suspend them again
   and resume with the sharing indicator. Confirm neither gesture starts a
   pause.
6. Press each emergency stop shortcut on a separate share. Confirm the share
   ends and the attach command exits. On a new share, lock the screen and
   confirm the same.
7. Run `DISPLAY=:99 framewisp SESSION attach` with a nested server such as
   `Xephyr :99` running. If attach starts, confirm it says before `Attached:`
   that your input will not pause actions, and that Enter suspends them.

When all pass, update the GNOME (Xorg) row in
[sharing indicator verification](sharing-indicator.md) and remove the TODO
above.

## Linux input devices

TODO: No real devices have been checked, nor whether actions sent through COSMIC's
portal stay out of the seat's devices, as they would otherwise pause themselves.
Remove this note when an attached session on COSMIC has been checked with the
activity service and real devices.

`framewisp.evdev_physical_input` reduces the events of a seat's evdev devices to
the same samples (R-ACTIVITY-2 to R-ACTIVITY-4), for desktops where an ordinary
client cannot see all input. `framewisp.seat_devices` finds the devices
(R-ACTIVITY-5): it follows udev's list of the seat's devices through pyudev and
reports each one that joins or leaves the seat, without opening any.
`framewisp.seat_physical_input` connects the two. It opens each device only for
reading, then checks with udev that it is still the same device at the same seat
before using it (R-ACTIVITY-6). Its caller must be allowed to open the seat's
devices and must first check that it may observe the seat.

`python -m framewisp.activity_service` is that caller: the activity service, which
systemd starts with a socket (R-ACTIVITY-11).

On COSMIC on Wayland, an attached session uses the service if an administrator has
installed it (R-TAKEOVER-14). Nothing else turns it on. Once the user has approved
the share, `framewisp.activity_client` connects to `/run/framewisp-activity.sock`.
It first checks that root owns the socket and `/run`, that no one else can write to
`/run`, and that root, as systemd, listens on the socket. The service itself may run
as another user.

The service can take up to 10 seconds to give its first answer, as it may have to
start. If it refuses the session or does not answer by then, the share starts
without pauses and the terminal says so. The service does not say why it refused;
one reason is that another program of the user's already uses it for the seat.

The caller reads once at the start, then whenever the source's descriptor is
readable. While input is held, it also reads about every 250 ms, because a grab
can hide the release.

When the kernel drops events because they were read too slowly, the detector
counts that as input and reads the held keys again. If following the seat's
device changes and reading all devices takes longer than 1 second in total,
physical input becomes unavailable (R-ACTIVITY-3).

### Trust boundary

The activity service checks which user and login session a client belongs to, not
that the user agreed to a desktop share. Any process of the user that passes the
check (R-ACTIVITY-1) can connect by itself, even without an attached session. It
learns roughly when there is input and whether a key or button is held, never which
one.

The service refuses a login session that logind reports as locked. Stock COSMIC
does not tell logind when it locks. A lock request through logind still ends the
current connection, but a process of the user can connect again and receive activity
reports while the screen is locked (R-ACTIVITY-10).

So an attached session's runner:

- connects only after the user approved the desktop share;
- ends the share when the login session locks, which includes COSMIC's lock file, or
  when it can no longer watch for that (R-ATTACH-13);
- ends the share when it loses the service (R-TAKEOVER-13), and never reconnects by
  itself. The user must attach again, which asks for approval again.

### Limitations

- A program that grabs a device, such as a key remapper, hides that device's
  input, and the kernel does not say so. While the device holds a key or button,
  the next read still notices changes to what it holds, such as that key's
  release (R-ACTIVITY-2). Other input shows only on the virtual device the
  program types through, which is observed too.
- A virtual device counts as physical even if software makes up its input, as
  `ydotool` does, because it looks the same as a key remapper's.
- Once the seat's last device is unplugged, physical input stays unavailable, so
  the activity service ends the connection. A new one works once another device is
  plugged in.
- Relative motion is measured in device counts, so a high-resolution mouse
  counts after a shorter movement.
- A finger or palm resting on a touchpad counts as a held button.
- A still finger on a touchscreen or touchpad that does not report `BTN_TOUCH`
  looks idle, so physical input is unavailable on a seat that has one. The same
  goes for a pen tablet.
- Observation can fail to start, or end, while an input device is being plugged in
  or unplugged, at any seat. The activity service then ends the connection, but a
  new one shortly afterwards can work.
- A pen near its tablet counts only when it moves, touches or presses a button.
  Other axes than pointer position and wheels, such as joysticks, hats and touch
  rings, do not count.
