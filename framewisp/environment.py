"""Keep the caller's app environment separate from framewisp's own."""

import os
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote_from_bytes

_caller_environment: dict[str, str] | None = None

# These match a sanitized prefix, but select installed binaries, not appearance.
_UNSANITIZED_PREFIXES = (
    "GDK_PIXBUF_",
    "QT_PLUGIN_PATH",
    "QT_QPA_PLATFORM_PLUGIN_PATH",
)
_SANITIZED_PREFIXES = ("LC_", "QT_", "GTK_", "GDK_", "XKB_")
_SANITIZED_NAMES = {
    "LANGUAGE",
    "DCONF_PROFILE",
    "XENVIRONMENT",
    "RESOURCE_MANAGER",
    "XCURSOR_PATH",
    # Toolkits choose palettes and fonts from these desktop identity signals.
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_DESKTOP",
    "DESKTOP_SESSION",
    "GNOME_DESKTOP_SESSION_ID",
    "KDE_FULL_SESSION",
    "KDE_SESSION_VERSION",
}
# These choose a graphics driver, device or EGL platform.
_DRIVER_PREFIXES = (
    "VK_LOADER_DRIVERS_",
    "LIBGL_",
    "MESA_",
    "GALLIUM_",
    "GBM_",
    "__EGL_",
    "__GLX_",
    "__NV_",
)
_DRIVER_NAMES = {
    "VK_DRIVER_FILES",
    "VK_ICD_FILENAMES",
    "VK_ADD_DRIVER_FILES",
    "VK_LOADER_DEVICE_SELECT",
    "VK_LOADER_DEVICE_ID_FILTER",
    "VK_LOADER_DRIVER_ID_FILTER",
    "VK_LOADER_VENDOR_ID_FILTER",
    "__VK_LAYER_NV_optimus",
    "DRI_PRIME",
    "EGL_PLATFORM",
}
_DRIVER_FILES = (
    "vulkan/lvp_icd.json",
    "egl/50_mesa.json",
    "glx/libGLX_mesa.so.0",
    "dri/swrast_dri.so",
)
_FONT_OVERRIDES = ("FONTCONFIG_PATH", "FONTCONFIG_SYSROOT", "FC_LANG")
GTK_SETTINGS = """\
[Settings]
gtk-theme-name=Adwaita
gtk-icon-theme-name=Adwaita
gtk-font-name=DejaVu Sans 11
gtk-xft-dpi=98304
gtk-application-prefer-dark-theme=false
gtk-enable-animations=false
"""


def unix_bus_address(path: Path) -> str:
    # D-Bus values escape filesystem bytes; unlike URI values, '~' must be escaped.
    escaped = quote_from_bytes(os.fsencode(path), safe="/").replace("~", "%7E")
    return f"unix:path={escaped}"


def initialize_environment() -> None:
    """Consume and close the launcher descriptor before starting any children."""
    global _caller_environment
    descriptor = os.environ.pop("FRAMEWISP_CALLER_ENV_FD", None)
    if descriptor is None:
        return
    with os.fdopen(int(descriptor), "rb") as snapshot:
        entries = snapshot.read().split(b"\0")
    _caller_environment = {}
    for entry in entries:
        if entry:
            key, value = entry.split(b"=", 1)
            _caller_environment[os.fsdecode(key)] = os.fsdecode(value)
    _caller_environment.pop("FRAMEWISP_CALLER_ENV_FD", None)


def caller_environment() -> dict[str, str]:
    """Editable installs have no wrapper, so their current environment is the caller's."""
    return dict(os.environ if _caller_environment is None else _caller_environment)


def configured_fonts(env: Mapping[str, str]) -> str | None:
    """Return an absolute path; Fontconfig ignores the working directory."""
    fonts = env.get("FRAMEWISP_FONTCONFIG_FILE")
    if not fonts or not Path(fonts).is_file():
        return None
    return str(Path(fonts).resolve())


def fixed_fonts(env: dict[str, str], *, fonts: str) -> dict[str, str]:
    """Make Fontconfig read only this file, whatever else the caller set."""
    result = {key: value for key, value in env.items() if key not in _FONT_OVERRIDES}
    result["FONTCONFIG_FILE"] = fonts
    return result


def configured_drivers(env: Mapping[str, str]) -> Path | None:
    """Return the absolute software driver directory, or None if it is incomplete."""
    value = env.get("FRAMEWISP_SOFTWARE_DRIVERS")
    if not value:
        return None
    drivers = Path(value).resolve()
    if all((drivers / name).is_file() for name in _DRIVER_FILES):
        return drivers
    return None


def software_rendering(
    env: dict[str, str], *, drivers: Path, x11: bool
) -> dict[str, str]:
    """Make Vulkan and OpenGL use only these drivers, whatever the caller set.

    The host's drivers are not a fallback. When two Vulkan drivers load, their order
    decides which one the app draws with, so output would depend on the host.
    """
    result = {
        key: value
        for key, value in env.items()
        if not (key.startswith(_DRIVER_PREFIXES) or key in _DRIVER_NAMES)
    }
    result.update(
        # VK_DRIVER_FILES and __EGL_VENDOR_LIBRARY_FILENAMES override these two, so the
        # app command can use either name (R-ENV-5).
        VK_ICD_FILENAMES=str(drivers / "vulkan/lvp_icd.json"),
        __EGL_VENDOR_LIBRARY_DIRS=str(drivers / "egl"),
        __GLX_VENDOR_LIBRARY_NAME="mesa",
        LIBGL_ALWAYS_SOFTWARE="1",
        # GBM is for GPUs. A host GBM driver crashes EGL from another Mesa version, as in
        # Chromium, and Mesa's own would open the GPU, so let GBM find no driver.
        GBM_BACKENDS_PATH="/dev/null",
        # The host's implicit layers, such as overlays, also load into the app.
        # VK_LOADER_LAYERS_DISABLE would send the app a warning for each of them.
        VK_IMPLICIT_LAYER_PATH="/dev/null",
    )
    if x11:
        # GLX finds its driver only by library name, so a caller's path to the host's
        # drivers must not come first. This directory holds nothing else, so it cannot
        # replace the app's other libraries.
        paths = [str(drivers / "glx"), result.get("LD_LIBRARY_PATH")]
        result["LD_LIBRARY_PATH"] = ":".join(path for path in paths if path)
    return result


def compositor_rendering(env: dict[str, str], *, drivers: Path) -> dict[str, str]:
    """Keep the host's drivers out of the compositor and Xwayland."""
    result = software_rendering(env, drivers=drivers, x11=False)
    # Xwayland offers GLX only after loading swrast_dri.so itself. The app must not get
    # this path: Flatpak passes it on, and an older Mesa would look only there.
    result["LIBGL_DRIVERS_PATH"] = str(drivers / "dri")
    return result


def sanitized_environment(
    runtime_dir: Path, env: dict[str, str], *, fonts: str
) -> dict[str, str]:
    """Fix the settings known to change app output, keeping everything else.

    Creates private app directories under the runtime directory, so call this before
    starting any children.
    """
    root = runtime_dir / "app"
    temporary = runtime_dir / "tmp"
    temporary.mkdir(mode=0o700)
    for name in ("home", "config", "cache", "data", "state"):
        (root / name).mkdir(parents=True, mode=0o700)
    result = {
        key: value
        for key, value in env.items()
        if key.startswith(_UNSANITIZED_PREFIXES)
        or not (key.startswith(_SANITIZED_PREFIXES) or key in _SANITIZED_NAMES)
    }
    result.update(
        HOME=str(root / "home"),
        XDG_CONFIG_HOME=str(root / "config"),
        XDG_CACHE_HOME=str(root / "cache"),
        XDG_DATA_HOME=str(root / "data"),
        XDG_STATE_HOME=str(root / "state"),
        XDG_CONFIG_DIRS=str(root / "config"),
        TMPDIR=str(temporary),
        LANG="C.UTF-8",
        LC_ALL="C.UTF-8",
        TZ="UTC",
        GSETTINGS_BACKEND="keyfile",
        GTK_THEME="Adwaita",
        GDK_SCALE="1",
        GDK_DPI_SCALE="1",
        GTK_IM_MODULE="gtk-im-context-simple",
        GTK_OVERLAY_SCROLLING="0",
        QT_STYLE_OVERRIDE="Fusion",
        QT_QUICK_BACKEND="software",
        QT_FONT_DPI="96",
        QT_SCALE_FACTOR="1",
        QT_AUTO_SCREEN_SCALE_FACTOR="0",
        QT_ENABLE_HIGHDPI_SCALING="0",
        QT_IM_MODULE="",
        XMODIFIERS="",
        XCURSOR_THEME="Adwaita",
        XCURSOR_SIZE="24",
    )
    for version in ("3.0", "4.0"):
        directory = root / "config" / f"gtk-{version}"
        directory.mkdir(mode=0o700)
        (directory / "settings.ini").write_text(GTK_SETTINGS)
    return fixed_fonts(result, fonts=fonts)


def session_environment_for_run(
    runtime_dir: Path, source: dict[str, str]
) -> dict[str, str]:
    env = source.copy()
    for key in (
        "DISPLAY",
        "XAUTHORITY",
        "WAYLAND_DISPLAY",
        "SWAYSOCK",
        "DBUS_SESSION_BUS_ADDRESS",
        "DBUS_STARTER_ADDRESS",
        "DBUS_STARTER_BUS_TYPE",
        "AT_SPI_BUS_ADDRESS",
        "GTK_A11Y",
        "NO_AT_BRIDGE",
    ):
        env.pop(key, None)
    env.update(
        XDG_RUNTIME_DIR=str(runtime_dir),
        WLR_BACKENDS="headless",
        WLR_RENDERER="pixman",
        WLR_LIBINPUT_NO_DEVICES="1",
        GDK_BACKEND="wayland",
        QT_QPA_PLATFORM="wayland",
        GSK_RENDERER="cairo",
    )
    # Lets Chromium connect to the session's accessibility bus on a headless
    # host. A caller's own value, such as 0, wins.
    env.setdefault("ACCESSIBILITY_ENABLED", "1")
    return env
