"""Share an existing desktop without managing its app or compositor processes."""

# pyright: reportMissingModuleSource=false
# `parse_desktop_request` validates required command fields before `perform`.
# pyright: reportTypedDictNotRequiredAccess=false

import json
import math
import os
import secrets
import select
import shlex
import signal
import socket
import stat
import subprocess
import sys
import time
import traceback
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import asdict
from pathlib import Path
from threading import Event, Lock, Thread
from types import FrameType
from typing import TypedDict, cast

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

from framewisp.actions import InputAction
from framewisp.connection import (
    TEACHING_COMMANDS,
    AttachedScreenshot,
    DesktopKind,
    DesktopSessionMetadata,
    SessionKind,
    parse_request_fields,
    receive_request,
    resolved_request_path,
    teaching_refusal,
)
from framewisp.desktop import STOP_SOCKET, lock_desktop, write_json
from framewisp.input_log import input_error
from framewisp.keys import physical_keys
from framewisp.portal import DesktopPortal, dispatch_events
from framewisp.recovery import refuse_unrecovered_session, session_lock
from framewisp.release_guard import (
    finish_release_guard,
    start_release_guard,
    x11_desktop,
)
from framewisp.sessions import create_session_dir
from framewisp.teaching import Teaching
from framewisp.tray import UNAVAILABLE, SharingIndicator


class InputParameters(TypedDict, total=False):
    geometry_generation: int
    x: int
    y: int
    x1: int
    y1: int
    x2: int
    y2: int
    button: str
    count: int
    modifier: list[str]
    modifier_lead: float
    duration: float
    direction: str
    ticks: int
    text: str
    interval: float
    chord: str
    hold: float


# Linux evdev keycodes for the tested desktop's US layout.
KEYCODES = {
    "esc": 1,
    "bsp": 14,
    "tab": 15,
    "enter": 28,
    "ctrl": 29,
    "shift": 42,
    "alt": 56,
    "space": 57,
    "up": 103,
    "left": 105,
    "right": 106,
    "down": 108,
    "delete": 111,
    "home": 102,
    "end": 107,
    "pgup": 104,
    "pgdn": 109,
    "-": 12,
    "=": 13,
    "[": 26,
    "]": 27,
    ";": 39,
    "'": 40,
    "`": 41,
    "\\": 43,
    ",": 51,
    ".": 52,
    "/": 53,
    "f11": 87,
    "f12": 88,
}
KEYCODES.update({f"f{number}": 58 + number for number in range(1, 11)})
for first, row in [
    (2, "1234567890"),
    (16, "qwertyuiop"),
    (30, "asdfghjkl"),
    (44, "zxcvbnm"),
]:
    KEYCODES.update({key: first + offset for offset, key in enumerate(row)})
BUTTONS = {"left": 272, "middle": 274, "right": 273}
COMMAND_CANCELLED = "Session stopped; command cancelled."
# How long a command that failed in the desktop portal waits for a stop that
# explains its failure.
STOP_GRACE = 0.2


def caller_gone(connection: socket.socket) -> bool:
    """Whether the caller closed its connection, not only its sending side."""
    poll = select.poll()
    # An empty mask still reports a hangup, but not a half-closed connection.
    poll.register(connection, 0)
    return bool(poll.poll(0))


class AttachedGeometry:
    """Latest verified mapping for this share. Access under the input lock."""

    def __init__(self, portal: DesktopPortal, log: Path):
        self.portal = portal
        self.log = log
        self.current: AttachedScreenshot | None = None

    def observe(self, pixels: tuple[int, int]) -> AttachedScreenshot:
        width, height = pixels
        if self.portal.layout_changed.is_set() or self.portal.size is None:
            self.current = AttachedScreenshot(width, height, None)
        elif self.current is None or pixels != (
            self.current.width,
            self.current.height,
        ):
            w, h = self.portal.size
            # Allow each logical dimension to round by a unit. A rotated or
            # cropped frame cannot safely be mapped by scaling alone.
            compatible = abs(width * h - height * w) <= width + height
            # Separate CLI invocations can address a replacement share. Keep
            # the identifier exactly representable by JSON readers.
            generation = secrets.randbelow(2**53 - 1) + 1 if compatible else None
            self.current = AttachedScreenshot(width, height, generation)
        return self.current

    def prepare(self, expected: int | None) -> AttachedScreenshot:
        if self.portal.size is None:
            raise ValueError(
                "The portal did not provide a usable monitor size. Cannot map pointer coordinates."
            )
        self.check_layout()
        # A stream can renegotiate its dimensions without a monitor event.
        # Read only the caps while the sample is borrowed from the pipeline.
        try:
            with capture_source(self.portal) as source:
                with latest_sample(source, self.portal.stop, self.log) as frame:
                    current = self.observe(frame_size(frame))
        except InterruptedError:
            raise
        except (GLib.Error, OSError) as error:
            raise CaptureError(str(error)) from error
        self.check_layout()
        if current.geometry_generation is None:
            raise ValueError(
                "Frame and portal dimensions disagree. Cannot safely scale pointer coordinates."
            )
        if expected is not None and expected != current.geometry_generation:
            raise ValueError(
                "Stale geometry generation. Take a new screenshot before sending pointer input."
            )
        return current

    def check_layout(self) -> None:
        if self.portal.layout_changed.is_set():
            raise ValueError(
                "Monitor layout changed or cannot be monitored. Attach again from the desktop terminal."
            )


class AttachedInput:
    """The input one command holds on the desktop while its caller waits."""

    def __init__(self, geometry: AttachedGeometry, gone: Callable[[], bool]) -> None:
        self.geometry = geometry
        self.portal = geometry.portal
        self.display: AttachedScreenshot | None = None
        self.stop = self.portal.stop
        self.gone = gone
        self.keys: list[int] = []
        self.buttons: set[int] = set()

    def wait(self, seconds: float = 0) -> None:
        deadline = time.monotonic() + seconds
        while True:
            remaining = max(0, deadline - time.monotonic())
            if self.stop.wait(min(remaining, 0.02)) or self.gone():
                raise InterruptedError(COMMAND_CANCELLED)
            if self.display is not None:
                self.geometry.check_layout()
            if not remaining:
                return

    def key(self, code: int, pressed: bool) -> None:
        self.wait()
        self.portal.input("NotifyKeyboardKeycode", "iu", code, int(pressed))
        if pressed:
            self.keys.append(code)
        else:
            self.keys.remove(code)

    def button(self, name: str, pressed: bool) -> None:
        self.wait()
        number = BUTTONS[name]
        self.portal.input("NotifyPointerButton", "iu", number, int(pressed))
        (self.buttons.add if pressed else self.buttons.discard)(number)

    def move(self, x: int, y: int) -> None:
        self.wait()
        assert self.display is not None and self.portal.size is not None
        portal_width, portal_height = self.portal.size
        self.portal.input(
            "NotifyPointerMotionAbsolute",
            "udd",
            self.portal.node,
            x * portal_width / self.display.width,
            y * portal_height / self.display.height,
        )

    def release(self) -> None:
        """Try to release everything held, then raise any failure.

        A failed release ends a share that is still active. Wayland compositors
        then remove its devices; on X11 the release guard frees them.
        """
        failure: GLib.Error | None = None
        for method, held in [
            ("NotifyPointerButton", tuple(self.buttons)),
            ("NotifyKeyboardKeycode", tuple(reversed(self.keys))),
        ]:
            for value in tuple(held):
                try:
                    self.portal.input(method, "iu", value, 0)
                except GLib.Error as error:
                    failure = error
        self.buttons.clear()
        self.keys.clear()
        if failure is not None:
            raise failure

    def perform(self, request: InputAction) -> None:
        action, p = request.action, cast(InputParameters, request.parameters)
        modifiers = request.modifiers
        # Reject a target outside the monitor before sending any input. Drag
        # steps stay between its endpoints, so checking both covers every step.
        parameters = cast(dict[str, int], request.parameters)
        targets = [
            (parameters[x], parameters[y])
            for x, y in (("x", "y"), ("x1", "y1"), ("x2", "y2"))
            if x in parameters
        ]
        if targets:
            self.display = self.geometry.prepare(p.get("geometry_generation"))
            width, height = self.display.width, self.display.height
            if any(not (0 <= x < width and 0 <= y < height) for x, y in targets):
                raise ValueError(
                    f"Coordinates must be inside the shared {width}x{height} monitor."
                )
        try:
            for modifier in modifiers:
                self.key(KEYCODES[modifier], True)
            if modifiers:
                self.wait(p["modifier_lead"])
            if action == "move":
                self.move(p["x"], p["y"])
            elif action == "click":
                self.move(p["x"], p["y"])
                # COSMIC can deliver the button before the absolute move settles.
                self.wait(0.05)
                for index in range(p["count"]):
                    if index:
                        self.wait(0.1)
                    self.button(p["button"], True)
                    self.button(p["button"], False)
            elif action == "drag":
                self.move(p["x1"], p["y1"])
                self.wait(0.05)
                self.button(p["button"], True)
                self.wait(0.05)
                count = max(1, math.ceil(p["duration"] * 60))
                for step in range(1, count + 1):
                    self.wait(p["duration"] / count)
                    self.move(
                        round(p["x1"] + (p["x2"] - p["x1"]) * step / count),
                        round(p["y1"] + (p["y2"] - p["y1"]) * step / count),
                    )
                self.wait(0.05)
                self.button(p["button"], False)
            elif action == "scroll":
                self.move(p["x"], p["y"])
                self.wait(0.05)
                direction = p["direction"]
                axis = 0 if direction in {"up", "down"} else 1
                sign = -1 if direction in {"up", "left"} else 1
                for _ in range(p["ticks"]):
                    self.wait()
                    self.portal.input("NotifyPointerAxisDiscrete", "ui", axis, sign)
            elif action == "type":
                for index, character in enumerate(p["text"]):
                    if index:
                        self.wait(p["interval"])
                    code = ord(character)
                    symbol = code if code <= 255 else 0x01000000 | code
                    self.wait()
                    self.portal.input("NotifyKeyboardKeysym", "iu", symbol, 1)
                    self.portal.input("NotifyKeyboardKeysym", "iu", symbol, 0)
            elif action == "key":
                chord = physical_keys(p["chord"])
                assert chord is not None
                keys = chord[1]
                for key in keys:
                    self.key(KEYCODES[key], True)
                self.wait(p["hold"])
                for key in reversed(keys):
                    self.key(KEYCODES[key], False)
            else:
                raise ValueError(f"Unsupported attached action: {action}")
            if modifiers:
                self.wait(p["modifier_lead"])
            for modifier in reversed(modifiers):
                self.key(KEYCODES[modifier], False)
        finally:
            self.release()


def open_destination(destination: Path) -> int:
    """Open an empty regular file. Failing here fails only this command."""
    failure = f"Cannot save screenshot to {destination}"
    try:
        # Without O_NONBLOCK, a FIFO would hold the input lock until it has a reader.
        output = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK, 0o666)
    except OSError as error:
        raise ValueError(f"{failure}: {error}") from None
    try:
        if stat.S_ISREG(os.fstat(output).st_mode):
            os.ftruncate(output, 0)
            return output
        reason = "not a regular file."
    except OSError as error:
        reason = str(error)
    with suppress(OSError):
        os.close(output)
    raise ValueError(f"{failure}: {reason}")


@contextmanager
def capture_source(portal: DesktopPortal) -> Generator[str]:
    # Capture lives in the runner: even SIGKILL closes every capture FD.
    descriptor = portal.capture_fd()
    try:
        yield f"pipewiresrc fd={descriptor} path={portal.node}"
    finally:
        os.close(descriptor)


def save_screenshot(
    geometry: AttachedGeometry, destination: Path
) -> AttachedScreenshot:
    portal = geometry.portal
    output = open_destination(destination)
    try:
        with capture_source(portal) as source:
            frame = newest_frame(source, portal.stop, geometry.log)
        # Observe even if encoding or closing the destination later fails.
        info = geometry.observe(frame_size(frame))
        write_png(frame, output, portal.stop, geometry.log)
    except BaseException:
        # A close failure must not hide why the screenshot failed.
        with suppress(OSError):
            os.close(output)
        raise
    try:
        os.close(output)
    except OSError as error:
        # Network filesystems can report a failed write only here.
        raise ValueError(f"Could not write the screenshot: {error}") from None
    return info


# Mutter can hand a new PipeWire connection a frame left from an earlier one
# before its current frames, and sets no timestamps to tell them apart.
FRAME_SETTLE = 0.1
SCREENSHOT_TIMEOUT = 10


class CaptureError(RuntimeError):
    """Desktop capture failed, as closing the desktop portal can make it."""


def frame_size(frame: Gst.Sample) -> tuple[int, int]:
    caps = frame.get_caps()
    if caps is not None and not caps.is_empty():
        raw = caps.get_structure(0)
        has_width, width = raw.get_int("width")
        has_height, height = raw.get_int("height")
        if has_width and has_height and width > 0 and height > 0:
            return width, height
    raise CaptureError("Desktop frame has no usable dimensions.")


def write_png(frame: Gst.Sample, output: int, stop: Event, log: Path) -> None:
    """Write a captured frame to a descriptor."""
    encoder = Gst.parse_launch(
        "appsrc name=frame ! videoconvert ! pngenc snapshot=true ! fdsink name=sink"
    )
    assert isinstance(encoder, Gst.Bin)
    sink = encoder.get_by_name("sink")
    source_element = encoder.get_by_name("frame")
    assert sink is not None and source_element is not None
    sink.set_property("fd", output)
    with playing(encoder):
        source_element.emit("push-sample", frame)
        source_element.emit("end-of-stream")
        deadline = time.monotonic() + SCREENSHOT_TIMEOUT
        while not finished(encoder, sink, stop, log, deadline):
            pass


def newest_frame(source: str, stop: Event, log: Path) -> Gst.Sample:
    with latest_sample(source, stop, log) as frame:
        # Stopping the source may release the memory behind its buffers.
        buffer = frame.get_buffer()
        assert buffer is not None
        return Gst.Sample.new(buffer.copy_deep(), frame.get_caps(), None, None)


@contextmanager
def latest_sample(source: str, stop: Event, log: Path) -> Generator[Gst.Sample]:
    """Borrow the newest frame seen within FRAME_SETTLE of the first one."""
    Gst.init(None)
    pipeline = Gst.parse_launch(
        # Raw caps keep frames in system memory, as videoconvert needs.
        f"{source} ! appsink name=frames caps=video/x-raw sync=false"
        " max-buffers=1 drop=true"
    )
    assert isinstance(pipeline, Gst.Bin)
    sink = pipeline.get_by_name("frames")
    assert sink is not None
    with playing(pipeline):
        deadline = time.monotonic() + SCREENSHOT_TIMEOUT
        while (frame := sink.emit("try-pull-sample", 50 * Gst.MSECOND)) is None:
            if finished(pipeline, None, stop, log, deadline):
                frame = sink.emit("try-pull-sample", 0)
                if frame is None:
                    raise CaptureError("Desktop capture ended without a frame.")
                break
        if stop.wait(FRAME_SETTLE):
            raise InterruptedError(COMMAND_CANCELLED)
        frame = sink.emit("try-pull-sample", 0) or frame
        # A leftover frame is unsafe if the source failed while settling.
        finished(pipeline, None, stop, log, deadline)
        assert isinstance(frame, Gst.Sample)
        yield frame


@contextmanager
def playing(pipeline: Gst.Element) -> Generator[None]:
    try:
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise CaptureError("Could not start desktop capture.")
        yield
    finally:
        pipeline.set_state(Gst.State.NULL)


def finished(
    pipeline: Gst.Element,
    sink: Gst.Element | None,
    stop: Event,
    log: Path,
    deadline: float,
) -> bool:
    """Check for end of stream. Raise on failure, timeout, or stop."""
    if stop.is_set():
        raise InterruptedError(COMMAND_CANCELLED)
    if time.monotonic() >= deadline:
        raise CaptureError("Desktop capture timed out.")
    bus = pipeline.get_bus()
    assert bus is not None
    # Capture already waits for samples. Only encoding waits on the bus.
    timeout = 0 if sink is None else 50 * Gst.MSECOND
    message = bus.timed_pop_filtered(
        timeout, Gst.MessageType.EOS | Gst.MessageType.ERROR
    )
    if message is None:
        return False
    if message.type == Gst.MessageType.ERROR:
        error, detail = message.parse_error()
        if sink is not None and message.src == sink:
            # A full disk fails this command, not the desktop share, and the log
            # may be on that disk.
            raise ValueError(f"Could not write the screenshot: {error.message}")
        try:
            log.write_text(f"{error}\n{detail}\n", encoding="utf-8")
        except OSError as write_error:
            reason = write_error.strerror or write_error
            raise CaptureError(
                f"Desktop capture failed: {error.message} (could not write {log}: {reason})"
            ) from None
        raise CaptureError(f"Desktop capture failed. See {log}")
    return True


def parse_desktop_request(
    line: bytes, share_token: str, kind: SessionKind
) -> InputAction | Path | str:
    """Validate a request: a screenshot destination, or an input action."""
    fields = parse_request_fields(line)
    # The token keeps a later desktop share at the same socket path from
    # accepting a command addressed to an earlier one. The sender's kind may
    # differ from this session's, and its session directory may differ too, so
    # the message names neither.
    if fields.get("share_token") != share_token:
        raise ValueError("The session this command was addressed to has ended.")
    command = fields.get("command")
    if not isinstance(command, str):
        raise ValueError("command must be a string.")
    if kind == "teaching" and command not in TEACHING_COMMANDS:
        raise ValueError(teaching_refusal(command))
    if command.startswith("record-"):
        raise ValueError(
            "Attached sessions cannot record; clips come from headless sessions only."
        )
    raw = fields.get("parameters")
    if not isinstance(raw, dict):
        raise ValueError("parameters must be an object.")
    parameters = cast(dict[str, object], raw)
    if command == "teach-note":
        if kind != "teaching":
            raise ValueError("teach-note requires a teaching session.")
        text = parameters.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
            raise ValueError(
                "teach-note requires nonblank text of at most 8000 characters."
            )
        return text
    if command != "screenshot":
        defaults: dict[str, object] = {"modifier": []}
        action = InputAction.parse(command, defaults | parameters)
        if "geometry_generation" in parameters:
            generation = parameters["geometry_generation"]
            if (
                command not in {"move", "click", "drag", "scroll"}
                or type(generation) is not int
                or generation <= 0
            ):
                raise ValueError(
                    "geometry_generation must be a positive integer for pointer input."
                )
            action.parameters["geometry_generation"] = generation
        return action
    path = parameters.get("path")
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValueError("screenshot requires an absolute path.")
    return resolved_request_path(Path(path), "path")


def foreground_terminal(descriptor: int) -> bool:
    try:
        return os.isatty(descriptor) and os.tcgetpgrp(descriptor) == os.getpgrp()
    except OSError:
        return False


def attach_session(
    session_dir: Path,
    *,
    teaching: Teaching | None = None,
) -> int:
    if (
        not sys.stdin.isatty()
        or not sys.stdout.isatty()
        or not foreground_terminal(sys.stdin.fileno())
    ):
        command = (
            f"teach {shlex.quote(str(teaching.directory))} --goal {shlex.quote(teaching.goal)}"
            if teaching is not None
            else "attach"
        )
        print(
            "A desktop share must be started by the user in a foreground interactive terminal.\n"
            "Agents: do not allocate a PTY or bypass this check. Ask the user to run:\n"
            f"  framewisp {shlex.quote(str(session_dir))} {command}\n"
            "in another desktop terminal, read the instructions, and approve sharing.",
            file=sys.stderr,
        )
        return 1
    # A word per kind keeps a user used to one share from granting the other.
    if teaching is not None:
        word, declined = "TEACH", "Teaching not started."
        prompt = "you understand and want to capture this lesson"
        print(
            "Teaching captures your selected monitor and cursor, without keyboard or pointer control.\n"
            "Video, sampled frames, and notes are saved unredacted, including any visible secrets.\n"
            f"Goal: {teaching.goal}\nLesson: {teaching.directory}\n"
            "Keep this terminal open and in the foreground. Stop with Ctrl+C here,\n"
            "the sharing indicator, or framewisp --stop-sharing. Your apps stay running.",
            flush=True,
        )
    else:
        word, declined = "ATTACH", "Not attached."
        prompt = "the bindings are configured and you understand this access"
        print(
            "This shares a monitor and gives agent commands keyboard and pointer control of your live desktop.\n"
            "Input can reach any focused app. Keep this terminal open; do not background or suspend this command.\n"
            "Before continuing, bind BOTH Ctrl+Alt+Escape and Ctrl+Alt+Shift+Escape to:\n"
            "  framewisp --stop-sharing\n"
            "The second binding is needed when the agent holds Shift. Test your bindings.\n"
            "Ctrl+C here also stops sharing. Stop sharing before detaching from tmux or screen.",
            flush=True,
        )
    if x11_desktop():
        print(
            "This is an X11 desktop: programs running as you can already read the desktop display\n"
            "and send input without the desktop dialog. Approving it does not limit them.",
            flush=True,
        )
    try:
        confirmation = input(f"Type {word} to confirm {prompt}: ")
    except (EOFError, KeyboardInterrupt):
        print(f"\n{declined}")
        return 1
    if confirmation != word:
        print(declined)
        return 1
    if not foreground_terminal(sys.stdin.fileno()):
        print(
            f"{declined} This command is no longer the terminal foreground job.",
            file=sys.stderr,
        )
        return 1
    return share_desktop(
        session_dir,
        sys.stdin.fileno(),
        teaching=teaching,
    )


def share_desktop(
    session_dir: Path,
    terminal: int | None,
    *,
    teaching: Teaching | None = None,
) -> int:
    """Reserve session metadata after the CLI completes interactive consent."""
    session_dir = session_dir.resolve()
    try:
        create_session_dir(session_dir)
        with session_lock(session_dir):
            refuse_unrecovered_session(session_dir)
            return _share_desktop(
                session_dir,
                terminal,
                teaching=teaching,
            )
    except (OSError, RuntimeError) as failure:
        print(f"Could not share the desktop: {failure}", file=sys.stderr)
        return 1


def _share_desktop(
    session_dir: Path,
    terminal: int | None,
    *,
    teaching: Teaching | None = None,
) -> int:
    """Hold the desktop share. The CLI must complete interactive consent first."""
    stop, ready = Event(), Event()
    lock = Lock()
    workers: list[Thread] = []
    failures: list[BaseException] = []
    portal: DesktopPortal | None = None
    indicator: SharingIndicator | None = None
    guard: subprocess.Popen[bytes] | None = None
    share_token = uuid.uuid4().hex
    kind: DesktopKind = "attached" if teaching is None else "teaching"
    metadata_path = session_dir / "session.json"
    wrote_metadata = False
    capture_descriptor: int | None = None
    shared = False
    # Why a started share ended, for the summary printed when it stops.
    reasons: list[str] = []

    def request_stop(signum: int, frame: FrameType | None) -> None:
        stop.set()

    def announce_ready() -> None:
        ready.set()
        label = "Teaching session ready" if teaching is not None else "Attached"
        print(
            f"{label}: {session_dir}. Press Ctrl+C here to stop; framewisp --stop-sharing is the emergency stop for whichever session is sharing.",
            flush=True,
        )

    previous = {
        sig: signal.signal(sig, request_stop)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGTSTP)
    }

    def handle(connection: socket.socket) -> None:
        assert portal is not None
        inputs = AttachedInput(geometry, lambda: caller_gone(connection))
        data: dict[str, object] | None = None
        with connection:

            def answer(status: int, error: str | None) -> None:
                try:
                    result = {"status": status, "error": error, "data": data}
                    connection.sendall((json.dumps(result) + "\n").encode())
                except OSError:
                    pass

            def parse(line: bytes) -> InputAction | Path | str:
                request = parse_desktop_request(line, share_token, kind)
                if not ready.is_set():
                    raise ValueError(
                        "The teaching session is waiting for desktop permission or its first frame."
                        if teaching is not None
                        else "The attached session is waiting for desktop permission."
                    )
                if (
                    teaching is not None
                    and isinstance(request, Path)
                    and request.is_relative_to(teaching.directory.resolve())
                ):
                    raise ValueError(
                        "Screenshots cannot overwrite the active lesson. Choose a path outside it."
                    )
                return request

            request = receive_request(
                connection, lambda failure: answer(1, failure), parse
            )
            if request is None:
                return
            command = (
                "screenshot"
                if isinstance(request, Path)
                else "teach-note" if isinstance(request, str) else request.action
            )

            def failed(failure: BaseException) -> str:
                """Classify a failure while holding the command's lock, if it took one.

                The input lock keeps queued input from reaching the desktop before
                a failure stops it; a lesson's lock keeps its final status from
                being chosen before a note's failure is recorded."""
                assert portal is not None
                if isinstance(failure, (ValueError, TimeoutError)):
                    return input_error(command, failure)
                # A stop closes the portal under a running command, which is then
                # cancelled rather than failed. The backend can fail the call
                # before the main thread's next dispatch runs the portal callback
                # that sets `stop`, so wait briefly for it. A lost bus ends the
                # share with its own failure.
                if isinstance(failure, InterruptedError) or (
                    isinstance(failure, (GLib.Error, CaptureError))
                    and stop.wait(STOP_GRACE)
                ):
                    return portal.lost or COMMAND_CANCELLED
                if isinstance(failure, CaptureError) and command != "screenshot":
                    # A failed pointer check leaves keyboard access available.
                    return f"Cannot verify pointer coordinates: {failure}"
                # Record the redacted error: the raw one can include typed text.
                error = input_error(command, failure)
                failures.append(RuntimeError(error))
                stop.set()
                portal.close()
                traceback.print_exception(
                    RuntimeError(error).with_traceback(failure.__traceback__)
                )
                return error

            # Notes reach only the lesson, so a screenshot must not delay them.
            # A note holds the lesson's lock until its failure is recorded, as
            # the lesson's final status is chosen under that lock.
            held = (
                teaching.lock
                if isinstance(request, str) and teaching is not None
                else lock
            )
            status, error, locked = 0, None, False
            try:
                while not (locked := held.acquire(timeout=0.05)):
                    inputs.wait()
                inputs.wait()
                if isinstance(request, str):
                    assert teaching is not None
                    teaching.note(request)
                elif isinstance(request, Path):
                    info = save_screenshot(geometry, request)
                    if teaching is None:
                        data = asdict(info)
                else:
                    inputs.perform(request)
            except BaseException as failure:
                status, error = 1, failed(failure)
            finally:
                if locked:
                    held.release()
            answer(status, error)

    def serve(listener: socket.socket, emergency: socket.socket) -> None:
        try:
            while not stop.is_set():
                readable, _, _ = select.select([listener, emergency], [], [], 0.05)
                for endpoint in readable:
                    connection, _ = endpoint.accept()
                    if endpoint is emergency:
                        connection.close()
                        continue
                    worker = Thread(target=handle, args=(connection,), daemon=True)
                    workers[:] = [thread for thread in workers if thread.is_alive()]
                    workers.append(worker)
                    worker.start()
        except BaseException as failure:
            failures.append(failure)
            stop.set()
            if portal is not None:
                portal.close()
            traceback.print_exc()

    try:
        with lock_desktop() as directory:
            try:
                session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                with (
                    socket.socket(socket.AF_UNIX) as listener,
                    socket.socket(socket.AF_UNIX) as emergency,
                ):
                    command_socket = directory / "command.sock"
                    listener.bind(str(command_socket))
                    emergency.bind(str(directory / STOP_SOCKET))
                    listener.listen(32)
                    emergency.listen(32)
                    write_json(
                        metadata_path,
                        DesktopSessionMetadata(
                            session_directory=session_dir,
                            kind=kind,
                            command_socket=command_socket,
                            share_token=share_token,
                        ).to_json(),
                    )
                    wrote_metadata = True
                    (session_dir / "app-exit.json").unlink(missing_ok=True)
                    (session_dir / "inputs.jsonl").write_text("", encoding="utf-8")
                    if teaching is None:
                        guard = start_release_guard(stop)
                    portal = DesktopPortal(stop)
                    geometry = AttachedGeometry(portal, session_dir / "capture.log")
                    server = Thread(
                        target=serve, args=(listener, emergency), daemon=True
                    )
                    server.start()
                    try:
                        portal.open(allow_input=teaching is None)
                        shared = True
                        if teaching is not None:
                            capture_descriptor = portal.capture_fd()
                            teaching.start(
                                f"pipewiresrc fd={capture_descriptor} path={portal.node}"
                            )
                        if stop.is_set():
                            raise portal.interruption("Stopped while starting.")
                        indicator = SharingIndicator(portal.bus, stop)
                        try:
                            indicator.start()
                        except GLib.Error:
                            indicator.close()
                            print(UNAVAILABLE, file=sys.stderr, flush=True)
                        if teaching is None:
                            announce_ready()
                        while not stop.wait(0.02):
                            if terminal is not None and not foreground_terminal(
                                terminal
                            ):
                                raise RuntimeError(
                                    "This session's terminal is no longer in the foreground; disconnecting."
                                )
                            if guard is not None and guard.poll() is not None:
                                raise RuntimeError(
                                    "The X11 input release helper exited; disconnecting."
                                )
                            dispatch_events()
                            if stop.is_set():
                                break
                            if teaching is not None:
                                source_stop = teaching.poll()
                                if source_stop is not None:
                                    # PipeWire EOS or a capture-source error can precede
                                    # the portal's stop callback.
                                    deadline = time.monotonic() + 0.25
                                    while True:
                                        dispatch_events()
                                        if (
                                            stop.is_set()
                                            or time.monotonic() >= deadline
                                        ):
                                            break
                                        stop.wait(0.01)
                                    if portal.revoked or stop.is_set():
                                        break
                                    raise RuntimeError(source_stop)
                                if not ready.is_set() and teaching.count:
                                    announce_ready()
                        if portal.lost is not None:
                            raise RuntimeError(portal.lost)
                    finally:
                        stop.set()
                        if indicator is not None:
                            indicator.close()
                        if teaching is not None:
                            failure = sys.exc_info()[1]
                            if isinstance(failure, InterruptedError):
                                # A user stop; `close` applies its normal rule.
                                failure = None
                            try:
                                # A note records its failure under this lock.
                                with teaching.lock:
                                    reason = (
                                        str(failure)
                                        if failure
                                        else str(failures[0]) if failures else None
                                    )
                                    lesson_error = teaching.close(
                                        reason, revoked=portal.revoked
                                    )
                                if lesson_error is not None:
                                    print(
                                        f"Partial lesson: {teaching.directory}",
                                        file=sys.stderr,
                                        flush=True,
                                    )
                                    if lesson_error != reason:
                                        failures.append(RuntimeError(lesson_error))
                                elif teaching.created:
                                    print(
                                        f"Lesson saved: {teaching.directory}",
                                        flush=True,
                                    )
                            except (OSError, RuntimeError, GLib.Error) as failure:
                                failures.append(failure)
                        portal.close()
                        server.join(timeout=0.2)
                        deadline = time.monotonic() + 0.2
                        for worker in workers:
                            worker.join(timeout=max(0, deadline - time.monotonic()))
            finally:
                stop.set()
                if portal is not None:
                    portal.close()
                if guard is not None:
                    finish_release_guard(guard)
                if wrote_metadata:
                    metadata_path.unlink(missing_ok=True)
                    wrote_metadata = False
    except InterruptedError as interruption:
        if not shared:
            print(interruption, file=sys.stderr)
    except (OSError, RuntimeError, ValueError, GLib.Error) as failure:
        if shared:
            reasons.append(str(failure))
        else:
            print(f"Could not share the desktop: {failure}", file=sys.stderr)
        return 1
    finally:
        stop.set()
        if portal is not None:
            portal.close()
        if capture_descriptor is not None:
            os.close(capture_descriptor)
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        reasons += [str(failure) for failure in failures]
        if shared and reasons:
            print(f"Stopped sharing: {'; '.join(reasons)}", file=sys.stderr, flush=True)
            print("Your apps and desktop are still running.", flush=True)
        elif shared:
            print(
                "Stopped sharing. Your apps and desktop are still running.", flush=True
            )
        else:
            for reason in reasons:
                print(reason, file=sys.stderr, flush=True)
    return int(bool(failures))
