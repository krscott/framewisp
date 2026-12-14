"""Starting what a headless session's app needs: the compositor, buses and VNC input."""

import os
import shlex
import shutil
import sys
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event
from typing import cast

from framewisp.environment import unix_bus_address
from framewisp.errors import SessionError, log_failure
from framewisp.inputs import VNC
from framewisp.private_portal import (
    PortalPrograms,
    dialog_start_directory,
    write_portal_services,
)
from framewisp.processes import ManagedProcess, managed_process

SWAY_CONFIG = """\
xwayland disable
output HEADLESS-1 mode {width}x{height}@60Hz
output HEADLESS-1 scale 1
seat seat0 fallback true
input * xkb_layout us
default_border none
"""


def wait_for_socket(
    runtime_dir: Path,
    pattern: str,
    *,
    process: ManagedProcess,
    log: Path,
    stop: Event,
) -> Path | None:
    deadline = time.monotonic() + 10
    while not stop.is_set():
        if process.poll() is not None:
            raise log_failure(
                f"Process exited while starting display socket {runtime_dir / pattern}",
                log,
                display=True,
            )
        for path in runtime_dir.glob(pattern):
            if path.is_socket():
                return path
        if time.monotonic() >= deadline:
            raise log_failure(
                f"Waiting for display socket {runtime_dir / pattern} timed out",
                log,
                display=True,
            )
        stop.wait(0.05)
    return None


def start_bus(
    stack: ExitStack,
    name: str,
    runtime_dir: Path,
    session_dir: Path,
    env: dict[str, str],
    stop: Event,
    *,
    services: str = "",
    cwd: Path | None = None,
) -> tuple[ManagedProcess, str] | None:
    """Return the bus and its address, or None if startup is interrupted."""
    config = runtime_dir / (name + ".conf")
    config.write_text(
        "<busconfig><type>session</type><auth>EXTERNAL</auth><listen>unix:tmpdir=/tmp</listen>"
        '<policy context="default"><allow send_destination="*"/>'
        '<allow receive_sender="*"/><allow own="*"/></policy>'
        f'{services}<limit name="max_message_size">1048576</limit></busconfig>'
    )
    address = unix_bus_address(runtime_dir / (name + ".sock"))
    log = session_dir / (name + ".log")
    # Resolved here because the bus runs with the app's environment, whose PATH need
    # not contain dbus-daemon, and can run in another directory.
    daemon = shutil.which("dbus-daemon")
    process = stack.enter_context(
        managed_process(
            [
                str(Path(daemon).absolute()) if daemon else "dbus-daemon",
                "--nofork",
                f"--config-file={config}",
                f"--address={address}",
            ],
            log=log,
            env=env,
            cwd=cwd,
        )
    )
    socket_path = wait_for_socket(
        runtime_dir, name + ".sock", process=process, log=log, stop=stop
    )
    return (process, address) if socket_path is not None else None


def start_buses(
    stack: ExitStack,
    runtime_dir: Path,
    session_dir: Path,
    env: dict[str, str],
    app_env: dict[str, str],
    portal_env: dict[str, str],
    portal: PortalPrograms,
    stop: Event,
) -> dict[str, ManagedProcess] | None:
    """Start and manage both buses and the registry.

    The session bus hands its own environment to the private portal, so the display
    must be ready, and the accessibility bus starts first.
    """
    accessibility = start_bus(
        stack, "accessibility", runtime_dir, session_dir, app_env, stop
    )
    if accessibility is None:
        return None
    for process_env in (env, app_env, portal_env):
        process_env.update(
            AT_SPI_BUS_ADDRESS=accessibility[1],
            GTK_A11Y="atspi",
            QT_LINUX_ACCESSIBILITY_ALWAYS_ON="1",
        )
    dbus = start_bus(
        stack,
        "dbus",
        runtime_dir,
        session_dir,
        write_portal_services(runtime_dir / "portal", portal, portal_env),
        stop,
        # Relative to the configuration file.
        services="<servicedir>portal/services</servicedir>",
        cwd=dialog_start_directory(portal_env),
    )
    if dbus is None:
        return None
    for process_env in (env, app_env):
        process_env["DBUS_SESSION_BUS_ADDRESS"] = dbus[1]
    processes = {"accessibility": accessibility[0], "dbus": dbus[0]}
    registry = os.environ.get("FRAMEWISP_ATSPI_REGISTRY", "at-spi2-registryd")
    processes["registry"] = stack.enter_context(
        managed_process([registry], log=session_dir / "registry.log", env=env)
    )
    # Wait for the registry's bus name before launching apps that register with it.
    from framewisp.inspection import wait_for_registry

    wait_for_registry(env["AT_SPI_BUS_ADDRESS"], stop)
    return processes


@contextmanager
def start_sway(
    runtime_dir: Path,
    *,
    log: Path,
    env: dict[str, str],
    stop: Event,
    size: tuple[int, int],
    x11: bool = False,
) -> Generator[tuple[ManagedProcess, str] | None, None, None]:
    """Yield the process and display name, or None if startup is interrupted."""
    config = runtime_dir / "sway.conf"
    contents = SWAY_CONFIG.format(width=size[0], height=size[1])
    if x11:
        # Sway chooses a free X display. Read its environment from a child,
        # rather than guessing a number or inheriting the desktop's DISPLAY.
        probe = shlex.join(
            [
                sys.executable,
                "-I",
                "-c",
                "import os; from pathlib import Path; "
                f"Path({str(runtime_dir / 'x11-display')!r}).write_text(os.environ['DISPLAY'])",
            ]
        )
        contents = contents.replace("xwayland disable", "xwayland force")
        contents += f"exec {probe}\n"
    config.write_text(contents)
    with managed_process(["sway", "-c", str(config)], log=log, env=env) as process:
        display = wait_for_socket(
            runtime_dir, "wayland-*", process=process, log=log, stop=stop
        )
        yield (process, display.name) if display is not None else None


def wait_for_x11(
    runtime_dir: Path, *, process: ManagedProcess, log: Path, stop: Event
) -> str | None:
    deadline = time.monotonic() + 10
    path = runtime_dir / "x11-display"
    while not stop.is_set():
        if process.poll() is not None:
            raise log_failure("Compositor exited during X11 startup", log, display=True)
        if path.exists() and (display := path.read_text()):
            return display
        if time.monotonic() >= deadline:
            raise log_failure("Waiting for Xwayland timed out", log, display=True)
        stop.wait(0.05)
    return None


@contextmanager
def keep_input_devices(runtime_dir: Path, stop: Event) -> Generator[VNC, None, None]:
    """Hold one input connection. Connection loss stops access without replay.

    It lasts the whole session so the seat keeps its keyboard and pointer between
    commands (R-INPUT-1). Qt dismisses an open context menu when the last input
    client disconnects.
    """
    # Only the runner needs Twisted; loading it in every session command adds latency.
    from vncdotool import api
    from vncdotool.client import VNCDoToolFactory

    lost = Event()

    class Factory(VNCDoToolFactory):  # type: ignore[misc]
        def clientConnectionLost(self, connector: object, reason: object) -> None:
            if not stop.is_set():
                lost.set()
            stop.set()

    try:
        with api.connect(
            str(runtime_dir / "vnc.sock"), factory_class=Factory, timeout=10
        ) as connection:
            connection.pause(0.1)
            # A stalled reactor call must not hold up cancellation indefinitely.
            connection.timeout = 1
            yield cast(VNC, connection)
            if lost.is_set():
                raise SessionError(
                    "Persistent VNC connection lost. Session stopped without replaying input."
                )
    finally:
        api.shutdown()


@contextmanager
def start_wayvnc(
    runtime_dir: Path, *, log: Path, env: dict[str, str], stop: Event
) -> Generator[ManagedProcess | None, None, None]:
    """Yield the ready process, or None if startup is interrupted."""
    command = [
        "wayvnc",
        "--disable-clipboard",
        "-C",
        "/dev/null",
        "-k",
        "us",
        f"unix:{runtime_dir / 'vnc.sock'}",
    ]
    with managed_process(command, log=log, env=env) as process:
        socket = wait_for_socket(
            runtime_dir, "vnc.sock", process=process, log=log, stop=stop
        )
        yield process if socket is not None else None
