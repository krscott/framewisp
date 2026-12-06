"""The private portal: file dialogs for the app on a headless session's display."""

import os
import shlex
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from framewisp.environment import GTK_SETTINGS

# GTK 3 counts the shadow it draws around a Wayland window as part of that window,
# so without this `inspect` cannot place the dialog's controls on the display.
_DIALOG_CSS = "decoration { box-shadow: none; margin: 0; border: none; }\n"
# Open in the working directory, not in GTK's list of recent files.
_DIALOG_GSETTINGS = "[org/gtk/settings/file-chooser]\nstartup-mode='cwd'\n"
_DIALOG_SERVICE = "org.freedesktop.impl.portal.desktop.gtk"
_FILE_CHOOSER = "org.freedesktop.impl.portal.FileChooser"


@dataclass(frozen=True, kw_only=True)
class PortalPrograms:
    portal: Path
    dialogs: Path


def configured_portal(env: Mapping[str, str]) -> PortalPrograms | None:
    """Return absolute paths; the programs start in another working directory."""
    portal = shutil.which(env.get("FRAMEWISP_PORTAL", "xdg-desktop-portal"))
    dialogs = shutil.which(env.get("FRAMEWISP_PORTAL_GTK", "xdg-desktop-portal-gtk"))
    if portal is None or dialogs is None:
        return None
    return PortalPrograms(
        portal=Path(portal).absolute(), dialogs=Path(dialogs).absolute()
    )


def write_portal_services(
    directory: Path, programs: PortalPrograms, env: dict[str, str]
) -> dict[str, str]:
    """Write the only services the session bus can activate; return the bus's environment.

    Activated services inherit the environment and working directory of the bus.
    """
    services = directory / "services"
    config = directory / "config"
    gtk = config / "gtk-3.0"
    gsettings = config / "glib-2.0" / "settings"
    for path in (services, gtk, gsettings):
        path.mkdir(parents=True, mode=0o700)
    for name, program in (
        ("org.freedesktop.portal.Desktop", programs.portal),
        (_DIALOG_SERVICE, programs.dialogs),
    ):
        (services / f"{name}.service").write_text(
            f"[D-BUS Service]\nName={name}\nExec={shlex.quote(str(program))}\n"
        )
    (directory / "gtk.portal").write_text(
        f"[portal]\nDBusName={_DIALOG_SERVICE}\nInterfaces={_FILE_CHOOSER};\n"
    )
    (directory / "portals.conf").write_text(
        f"[preferred]\ndefault=none\n{_FILE_CHOOSER}=gtk\n"
    )
    (gtk / "settings.ini").write_text(GTK_SETTINGS)
    (gsettings / "keyfile").write_text(_DIALOG_GSETTINGS)
    (gtk / "gtk.css").write_text(_DIALOG_CSS)
    return env | {
        "XDG_DESKTOP_PORTAL_DIR": str(directory),
        "XDG_CONFIG_HOME": str(config),
    }


def dialog_start_directory(env: Mapping[str, str]) -> Path | None:
    """The app's home, where a dialog opens unless the app names a folder."""
    home = Path(env.get("HOME", ""))
    usable = home.is_absolute() and home.is_dir() and os.access(home, os.X_OK)
    return home if usable else None
