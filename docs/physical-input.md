# Physical input

## Xorg

TODO: No desktop share observes physical input yet, and no live GNOME Xorg
desktop has been checked. Remove this note when an attached session on GNOME
Xorg applies takeovers from it and has been checked there.

`framewisp.xorg_physical_input` reduces an Xorg display's input to samples
that say only whether physical input occurred and whether a key, button or
touch is held (R-TAKEOVER-9 to R-TAKEOVER-11). They are not activity reports:
an attached session is to receive only the reports that `framewisp.activity`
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

## Linux input devices

TODO: Nothing opens input devices yet, and only simulated events have been
checked. Remove this note when a service observes a seat's devices and has been
checked with real ones.

`framewisp.evdev_physical_input` reduces the events of a seat's evdev devices to
the same samples (R-ACTIVITY-2 to R-ACTIVITY-4), for desktops where an ordinary
client cannot see all input. It is given open devices; choosing them, opening
them and noticing unplugged ones is up to its caller. When the kernel drops
events because they were read too slowly, it counts that as input and reads the
held keys again. If reading all devices takes longer than 1 second, physical
input becomes unavailable (R-ACTIVITY-3).

### Limitations

- A program that grabs a device, such as a key remapper, hides that device's
  input, and the kernel does not say so. Changes are noticed only while the
  device still holds a key, such as that key's release, within about 250 ms if
  the caller keeps reading (R-ACTIVITY-2). The caller must handle grabbed
  devices and also pass the virtual device the program types through.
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
