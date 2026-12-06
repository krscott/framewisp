# The private session bus can activate only the private portal

Every headless session starts its own session bus and its own accessibility
bus, which keeps it apart from the user's desktop and from other sessions
(R-INSPECT-1). The accessibility bus activates nothing. The session bus can
activate exactly two services, the private portal and its file dialog backend,
because without them an app's portal file dialog fails as if the user had
cancelled it. No directory of desktop services is loaded, so no other service
can start inside a session.

## Considered options

- No activation at all: we did this and dropped it, because apps that open file
  dialogs through a portal could not be driven, and the failure was silent.
- Starting the portal with every session: rejected because apps that never
  contact the portal should not pay for it. Many do contact it at launch, GTK 4
  apps among them.
- An option to turn the portal on: rejected because a silent failure does not
  tell the caller that it needs the option.
- Enabling more of the portal, such as opening URIs, screenshots, or settings:
  rejected because they can reach outside the session or change app output.

## Consequences

Apps that prefer a portal, such as GTK 4 ones, now use its file dialog in place of
their own, as they do on a desktop.

A Flatpak app's dialog opens, but the app receives no file. Its sandbox needs the
document portal, which would add a FUSE mount to every such session's cleanup and
recovery.

An app that needs another activated service runs under its own nested
`dbus-run-session`, as the README describes. That bus replaces the session's, so
the private portal is not on it. Its services see the variables that an `env`
placed before `dbus-run-session` on the app command injects, and the bus is part
of the process tree that framewisp starts for the app command, so stopping the
session ends it.
