"""Screenshots of a headless session's display."""

import json
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from framewisp.connection import HeadlessSessionMetadata, screenshot_path_error
from framewisp.errors import SessionError, display_command
from framewisp.recording import Recording


def session_environment(session: HeadlessSessionMetadata) -> dict[str, str]:
    return os.environ | {
        "XDG_RUNTIME_DIR": str(session.runtime_directory),
        "WAYLAND_DISPLAY": session.wayland_display,
    }


def screenshot(
    session: HeadlessSessionMetadata,
    destination: Path,
    *,
    region: tuple[int, int, int, int] | None = None,
    metadata: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> int:
    if metadata and str(destination) == "-":
        raise SessionError(
            "screenshot --json requires a file path; '-' writes PNG to stdout."
        )
    if str(destination) != "-":
        # Check the active clip destination from the parsed session metadata,
        # not from the runner: record-stop renders in the runner's command
        # loop, so asking the runner would wait for it.
        error = screenshot_path_error(destination, session.clip_destination)
        if error is not None:
            raise SessionError(error)
    selector = ["-o", "HEADLESS-1"]
    width = height = 0
    x = y = 0
    display_width = display_height = 0
    if region is not None or metadata:
        display_width, display_height = session.width, session.height
        x, y, width, height = region or (0, 0, display_width, display_height)
        if x < 0 or y < 0 or width <= 0 or height <= 0:
            raise SessionError(
                "--region requires nonnegative X and Y and positive WIDTH and HEIGHT."
            )
        if x + width > display_width or y + height > display_height:
            raise SessionError(
                f"--region {x} {y} {width} {height} exceeds the "
                f"{display_width}x{display_height} display."
            )
        if region is not None:
            selector = ["-g", f"{x},{y} {width}x{height}"]
    started = time.monotonic()
    # grim, not the VNC connection: framebuffer requests over VNC timed out
    # while input worked, for an unknown reason. That was seen with Sway 1.12,
    # wlroots 0.20.2, wayvnc 0.10.1 and vncdotool 1.2.0.
    result = display_command(
        session.session_directory,
        ["grim", "-t", "png", *selector, str(destination)],
        runtime_dir=session.runtime_directory,
        display=session.wayland_display,
        env=session_environment(session),
        timeout=10,
        cancelled=cancelled,
    )
    if metadata and result == 0:
        print(
            json.dumps(
                {
                    "path": str(destination.resolve()),
                    "x": x,
                    "y": y,
                    "width": width,
                    "height": height,
                    "display_width": display_width,
                    "display_height": display_height,
                    "screenshot_seconds": time.monotonic() - started,
                }
            )
        )
    return result


def batch_screenshot(
    session: HeadlessSessionMetadata,
    recording: Recording,
    destination: Path,
    cancelled: Callable[[], bool],
) -> int:
    """Publish only a complete PNG, without overwriting another client's artifact."""
    try:
        with tempfile.TemporaryDirectory(
            prefix=".framewisp-screenshot-", dir=destination.parent
        ) as directory:
            temporary = Path(directory) / "screenshot.png"
            screenshot(session, temporary, cancelled=cancelled)
            if cancelled():
                raise InterruptedError(
                    "Screenshot cancelled; caller disconnected or session stopped."
                )
            # A recording may have started since this batch was validated.
            error = screenshot_path_error(destination, recording.clip_destination)
            if error is not None:
                raise SessionError(error)
            destination.hardlink_to(temporary)
    except InterruptedError:
        raise
    except OSError as error:
        raise SessionError(
            f"Cannot save screenshot to {destination}: {error}"
        ) from None
    return 0
