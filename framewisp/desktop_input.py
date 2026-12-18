"""Observe physical input on the desktop an attached session shares, if possible."""

import os
import socket

from framewisp.activity_access import Ineligible, InLoginSession, decide, place_peer
from framewisp.login_watch import LoginSessionWatch
from framewisp.physical_input import Unavailable
from framewisp.release_guard import x11_desktop
from framewisp.xorg_physical_input import XorgPhysicalInput


def gnome_xorg() -> bool:
    """Whether the runner's environment says its desktop is GNOME on Xorg."""
    desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").split(":")
    return x11_desktop() and "GNOME" in desktops


def observe_desktop(watch: LoginSessionWatch | None) -> XorgPhysicalInput | Unavailable:
    """Start observing $DISPLAY, if it is the GNOME Xorg desktop being shared.

    $DISPLAY can name another X server, such as a nested or forwarded one, or
    one the terminal kept from an earlier login. Observe it only if its process
    runs in the login session that `watch` follows, and check that before
    asking the server for any input. An X server in the user's service manager
    was started from the desktop, so it is not the desktop's own.
    """
    if not gnome_xorg():
        return Unavailable("Framewisp observes it only on GNOME on Xorg.")
    session = None if watch is None else watch.session
    if watch is None or session is None:
        return Unavailable("Framewisp cannot tell which login session is shared.")

    def refusal(server: socket.socket) -> str | None:
        placement = place_peer(server, watch.bus)
        if isinstance(placement, Ineligible):
            return f"Cannot check the X server: {placement.reason}."
        if (
            not isinstance(placement, InLoginSession)
            or placement.login_session.path != session.path
        ):
            return "$DISPLAY is not the X server of the login session being shared."
        # The X server may run as root, so judge the login session for this user.
        eligible = decide(os.getuid(), placement)
        if isinstance(eligible, Ineligible):
            return f"Cannot observe the X server: {eligible.reason}."
        if placement.login_session.type != "x11":
            return "The login session being shared does not run on Xorg."
        return None

    return XorgPhysicalInput.open(refusal=refusal)
