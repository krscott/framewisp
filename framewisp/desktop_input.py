"""Observe physical input on the desktop an attached session shares, if possible."""

import os
import re
from collections.abc import Callable

from framewisp import activity_client
from framewisp.activity_access import (
    Ineligible,
    InLoginSession,
    LoginSession,
    decide,
)
from framewisp.activity_transport import RemoteReports
from framewisp.login_watch import LoginSessionWatch
from framewisp.physical_input import Unavailable
from framewisp.release_guard import x11_desktop
from framewisp.xorg_physical_input import XorgPhysicalInput

LOCAL_DISPLAY = re.compile(r"(?:unix)?:(\d+)(?:\.\d+)?")


def _current_desktop(name: str) -> bool:
    return name in os.environ.get("XDG_CURRENT_DESKTOP", "").split(":")


def gnome_xorg() -> bool:
    """Whether the runner's environment says its desktop is GNOME on Xorg."""
    return x11_desktop() and _current_desktop("GNOME")


def cosmic_wayland() -> bool:
    """Whether the runner's environment says its desktop is COSMIC on Wayland."""
    return not x11_desktop() and _current_desktop("COSMIC")


def observe_desktop(
    watch: LoginSessionWatch | None, interrupted: Callable[[], bool]
) -> XorgPhysicalInput | RemoteReports | Unavailable:
    """Start observing the desktop being shared, if framewisp can.

    Observe only if framewisp knows which login session is shared, as `watch`
    follows it, and that login session could receive activity reports.

    On COSMIC on Wayland, the activity service observes the seat. While waiting
    for it, this keeps calling `interrupted` and gives up once that returns True.

    On GNOME on Xorg, $DISPLAY can name another X server, such as a nested or
    forwarded one, or one the terminal kept from an earlier login. Observe it only
    if it is on this computer and shows on the virtual terminal of the login
    session.
    """
    if cosmic_wayland():
        login = _shared_login(watch)
        if isinstance(login, Unavailable):
            return login
        if login.type != "wayland":
            return Unavailable("The login session being shared is not a Wayland one.")
        return activity_client.connect(interrupted)
    if not gnome_xorg():
        return Unavailable(
            "Framewisp observes it only on GNOME on Xorg and COSMIC on Wayland."
        )
    display = LOCAL_DISPLAY.fullmatch(os.environ.get("DISPLAY", ""))
    if display is None:
        return Unavailable("DISPLAY does not name an X server on this computer.")
    login = _shared_login(watch)
    if isinstance(login, Unavailable):
        return login
    if login.vt is None:
        return Unavailable(
            "logind names no virtual terminal for the login session being shared."
        )
    # Without "unix", python-xlib falls back to TCP.
    return XorgPhysicalInput.open(f"unix:{display[1]}", vt=login.vt)


def _shared_login(watch: LoginSessionWatch | None) -> LoginSession | Unavailable:
    """Return the login session being shared, if it could receive activity reports."""
    if watch is None or watch.session is None:
        return Unavailable("Framewisp cannot tell which login session is shared.")
    login = watch.session.login
    eligible = decide(os.getuid(), InLoginSession(login))
    if isinstance(eligible, Ineligible):
        return Unavailable(f"Framewisp cannot observe it here: {eligible.reason}.")
    return login
