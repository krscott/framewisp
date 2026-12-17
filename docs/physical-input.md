# Physical input on Xorg

TODO: No desktop share observes physical input yet. Remove this note when an
attached session on GNOME Xorg applies takeovers from it.

`framewisp.xorg_physical_input` reduces an Xorg display's input to the samples
the takeover policy observes (R-TAKEOVER-5 to R-TAKEOVER-7). It runs as an
ordinary X client, without root access or extra permissions.

It listens for XInput 2.2 raw events on the root window from every device,
which the server delivers even while another client grabs input. It keeps the
copy of each event from the device that produced it and reads which keys and
buttons each device already holds. It ignores devices with the server's
`XTEST Device` property, which carry the portal's actions on GNOME Xorg.

## Limitations

- Any XTEST input is ignored, including xdotool, remote-control tools and
  on-screen keyboards that type through XTEST.
- A touch that began before observation counts once it moves or ends. The
  server reports held keys and buttons, but not touches.
- Motion slower than 5 pixels per 250 ms does not count. Relative motion is
  measured in accelerated pointer units; absolute motion is scaled from the
  device's range to the screen. Other axes than position and scrolling, such
  as pen pressure, do not count.
- A device the server cannot describe counts as physical, so takeovers may
  start from it but are never missed.
- Xwayland and other displays without XInput 2.2 report observation as
  unavailable.

## Verification status

Unit tests cover the event rules with synthetic events. Tests on a private
Xvfb server check XTEST input, held state, device hotplug and a lost server
against real X replies. Xvfb has no physical devices that can produce input,
so no test sees physical input arrive from the server. A test starts a private
Xwayland session to check its refusal.

No live GNOME Xorg desktop has been checked yet.
