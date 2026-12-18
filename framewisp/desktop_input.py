"""Observe physical input on the desktop an attached session shares, if possible."""

import os
import re

from framewisp.activity_access import Ineligible, InLoginSession, decide
from framewisp.login_watch import LoginSessionWatch
from framewisp.physical_input import Unavailable
from framewisp.release_guard import x11_desktop
from framewisp.xorg_physical_input import XorgPhysicalInput

LOCAL_DISPLAY = re.compile(r"(?:unix)?:(\d+)(?:\.\d+)?")


def gnome_xorg() -> bool:
    """Whether the runner's environment says its desktop is GNOME on Xorg."""
    desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").split(":")
    return x11_desktop() and "GNOME" in desktops


def observe_desktop(watch: LoginSessionWatch | None) -> XorgPhysicalInput | Unavailable:
    """Start observing $DISPLAY, if it is the GNOME Xorg desktop being shared.

    $DISPLAY can name another X server, such as a nested or forwarded one, or
    one the terminal kept from an earlier login. Observe it only if it is on
    this computer and shows on the virtual terminal of the login session that
    `watch` follows, and that login session could receive activity reports.
    """
    if not gnome_xorg():
        return Unavailable("Framewisp observes it only on GNOME on Xorg.")
    display = LOCAL_DISPLAY.fullmatch(os.environ.get("DISPLAY", ""))
    if display is None:
        return Unavailable("DISPLAY does not name an X server on this computer.")
    if watch is None or watch.session is None:
        return Unavailable("Framewisp cannot tell which login session is shared.")
    login = watch.session.login
    eligible = decide(os.getuid(), InLoginSession(login))
    if isinstance(eligible, Ineligible):
        return Unavailable(f"Framewisp cannot observe it here: {eligible.reason}.")
    if login.vt is None:
        return Unavailable(
            "logind names no virtual terminal for the login session being shared."
        )
    # Without "unix", python-xlib falls back to TCP.
    return XorgPhysicalInput.open(f"unix:{display[1]}", vt=login.vt)
