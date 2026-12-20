"""Share an existing desktop without managing its app or compositor processes."""

# pyright: reportMissingModuleSource=false
# `parse_desktop_request` validates required command fields before `perform`.
# pyright: reportTypedDictNotRequiredAccess=false

import json
import math
import os
import select
import shlex
import signal
import socket
import subprocess
import sys
import termios
import time
import traceback
import uuid
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from threading import Event, Lock, Thread
from types import FrameType
from typing import TypedDict, cast

from gi.repository import GLib

from framewisp.actions import InputAction
from framewisp.activity import QUIET, ActivityReporter
from framewisp.activity_transport import RemoteReports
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
from framewisp.desktop_capture import (
    COMMAND_CANCELLED,
    AttachedGeometry,
    CaptureError,
    save_screenshot,
)
from framewisp.desktop_input import cosmic_wayland, gnome_xorg, observe_desktop
from framewisp.input_log import input_error
from framewisp.keys import physical_keys
from framewisp.login_watch import LoginSessionWatch, Unwatched, watch_login_session
from framewisp.physical_input import Unavailable
from framewisp.portal import DesktopPortal, dispatch_events
from framewisp.recovery import refuse_unrecovered_session, session_lock
from framewisp.release_guard import (
    finish_release_guard,
    start_release_guard,
    x11_desktop,
)
from framewisp.sessions import create_session_dir
from framewisp.stream_server import StreamServer
from framewisp.takeover import PAUSE_IDLE, ActionGate, ActionStateName, Blocked
from framewisp.teaching import Teaching
from framewisp.tray import UNAVAILABLE, SharingIndicator
from framewisp.xorg_physical_input import XorgPhysicalInput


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
# How long a command that failed in the desktop portal waits for a stop that
# explains its failure.
STOP_GRACE = 0.2


def caller_gone(connection: socket.socket) -> bool:
    """Whether the caller closed its connection, not only its sending side."""
    poll = select.poll()
    # An empty mask still reports a hangup, but not a half-closed connection.
    poll.register(connection, 0)
    return bool(poll.poll(0))


class ActionBlocked(Exception):
    """The action state refuses further input from a command."""

    def __init__(self, blocked: Blocked) -> None:
        super().__init__(blocked)
        self.blocked = blocked


def unblocked() -> None:
    """The action state never refuses a command that sends no input."""


class AttachedInput:
    """The input one command holds on the desktop while its caller waits."""

    def __init__(
        self,
        geometry: AttachedGeometry,
        gone: Callable[[], bool],
        blocked: Callable[[], Blocked | None],
    ) -> None:
        self.geometry = geometry
        self.portal = geometry.portal
        self.display: AttachedScreenshot | None = None
        self.stop = self.portal.stop
        self.gone = gone
        # Checked before each input and while waiting, so a pause or
        # suspension cancels the command and `perform` releases what it holds.
        self.blocked = blocked
        # Whether any input may have reached the desktop.
        self.sent = False
        self.keys: list[int] = []
        self.buttons: set[int] = set()

    def wait(self, seconds: float = 0) -> None:
        deadline = time.monotonic() + seconds
        while True:
            remaining = max(0, deadline - time.monotonic())
            if self.stop.wait(min(remaining, 0.02)) or self.gone():
                raise InterruptedError(COMMAND_CANCELLED)
            blocked = self.blocked()
            if blocked is not None:
                raise ActionBlocked(blocked)
            if self.display is not None:
                self.geometry.check_current(self.display)
            if not remaining:
                return

    def send(self, method: str, signature: str, *values: object) -> None:
        self.wait()
        self.sent = True
        self.portal.input(method, signature, *values)

    def key(self, code: int, pressed: bool) -> None:
        self.send("NotifyKeyboardKeycode", "iu", code, int(pressed))
        if pressed:
            self.keys.append(code)
        else:
            self.keys.remove(code)

    def button(self, name: str, pressed: bool) -> None:
        number = BUTTONS[name]
        self.send("NotifyPointerButton", "iu", number, int(pressed))
        (self.buttons.add if pressed else self.buttons.discard)(number)

    def move(self, x: int, y: int) -> None:
        assert self.display is not None and self.portal.size is not None
        portal_width, portal_height = self.portal.size
        self.send(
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
                self.wait(0.005 if self.geometry.low_latency else 0.05)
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
                    self.send("NotifyPointerAxisDiscrete", "ui", axis, sign)
            elif action == "type":
                for index, character in enumerate(p["text"]):
                    if index:
                        self.wait(p["interval"])
                    code = ord(character)
                    symbol = code if code <= 255 else 0x01000000 | code
                    self.send("NotifyKeyboardKeysym", "iu", symbol, 1)
                    # Release at once: a block must not leave the keysym held.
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


class Subscribe:
    """A stream handshake, distinct from any text in a teaching note."""


def parse_desktop_request(
    line: bytes, share_token: str, kind: SessionKind
) -> InputAction | Path | str | Subscribe:
    """Check share identity and permission before dispatching a desktop command."""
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
    if command == "stream":
        if parameters:
            raise ValueError("A subscription takes no parameters.")
        return Subscribe()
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


# Seconds without a line typed in the terminal, after actions become suspended,
# before Enter can resume them. A line or Ctrl+D sooner, such as a repeated or
# held Enter or input still arriving from a cancelled action, restarts the
# delay. It exceeds common key-repeat delays, so a held Enter keeps restarting
# it.
RESUME_DELAY = 2.0
ANNOUNCEMENTS: dict[ActionStateName, str] = {
    "enabled": (
        "Actions enabled: agents can send input. Press Enter here or choose "
        '"Suspend actions" in the sharing indicator to suspend them.'
    ),
    "paused": (
        "Actions paused while you use the desktop; they resume "
        f"{PAUSE_IDLE:g} seconds after you stop. Press Enter here or choose "
        '"Suspend actions" in the sharing indicator to suspend them.'
    ),
    "suspended": (
        "Actions suspended: agents can still view the desktop but cannot send input. "
        f"To resume, stop typing here for {RESUME_DELAY:g} seconds, then press Enter "
        'on an empty line, or choose "Resume actions" in the sharing indicator.'
    ),
    "resuming": (
        "Actions resuming: they are enabled once you release every key and button "
        f"and stop using the desktop for {QUIET:g} second. Press Enter here or choose "
        '"Suspend actions" in the sharing indicator to suspend them.'
    ),
}


# Printed before `Attached:` when physical input cannot pause actions.
UNOBSERVED = (
    "Your own keyboard, mouse and touch input will not pause agent actions. Once "
    'attached, press Enter here or choose "Suspend actions" in the sharing indicator '
    "before you use the desktop yourself. Reason: {}"
)


class TerminalControl:
    """Enter in the attach terminal suspends actions, or resumes a suspension.

    Any line suspends actions. Only a lone empty line resumes them, and only
    after RESUME_DELAY seconds without another line or Ctrl+D since they
    became suspended. It turns off XON/XOFF flow control until close().
    """

    def __init__(
        self,
        terminal: int,
        gate: ActionGate,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.terminal = terminal
        self.gate = gate
        self.clock = clock
        # When Enter may resume a suspension, or None while not suspended.
        self.resumable: float | None = None
        # Whether close() turns XON/XOFF flow control back on.
        self.ixon = False
        try:
            # Input typed before the desktop share started is not a request.
            termios.tcflush(terminal, termios.TCIFLUSH)
            # Without XON/XOFF flow control, Ctrl+S cannot stop output, and so
            # cannot block the loop that runs the controls when it prints.
            # Turning it off also restarts output already stopped.
            mode = termios.tcgetattr(terminal)
            self.ixon = bool(mode[0] & termios.IXON)
            mode[0] &= ~termios.IXON
            termios.tcsetattr(terminal, termios.TCSANOW, mode)
        except termios.error:
            pass  # The foreground check reports a lost terminal.

    def close(self) -> None:
        # Another foreground job owns the terminal's settings.
        if not (self.ixon and foreground_terminal(self.terminal)):
            return
        try:
            mode = termios.tcgetattr(self.terminal)
            mode[0] |= termios.IXON
            termios.tcsetattr(self.terminal, termios.TCSANOW, mode)
        except termios.error:
            pass

    def readable(self) -> bool:
        return bool(select.select([self.terminal], [], [], 0)[0])

    def poll(self, state: ActionStateName) -> None:
        """Act on lines typed since the last poll; `state` is `gate.state()`."""
        now = self.clock()
        if state != "suspended":
            self.resumable = None
        elif self.resumable is None:
            self.resumable = now + RESUME_DELAY
        # The terminal is in canonical mode, so each read returns one complete
        # line, or nothing for Ctrl+D; unfinished lines are not seen. Read
        # every pending line, so none is left to act after a later change.
        lines: list[bytes] = []
        try:
            while len(lines) < 64 and self.readable():
                lines.append(os.read(self.terminal, 4096))
        except OSError:
            return  # The foreground check reports a lost terminal.
        if not lines:
            return
        if self.resumable is None:
            if any(b"\n" in line for line in lines):
                self.gate.suspend()
                self.resumable = now + RESUME_DELAY
        elif now >= self.resumable and lines == [b"\n"]:
            self.gate.resume()
            self.resumable = None
        else:
            self.resumable = now + RESUME_DELAY


def attach_session(
    session_dir: Path,
    *,
    teaching: Teaching | None = None,
    low_latency: bool = False,
) -> int:
    if (
        not sys.stdin.isatty()
        or not sys.stdout.isatty()
        or not foreground_terminal(sys.stdin.fileno())
    ):
        if teaching is None:
            command = "attach --low-latency" if low_latency else "attach"
        else:
            command = f"teach {shlex.quote(str(teaching.directory))} --goal {shlex.quote(teaching.goal)}"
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
            "Agents can continuously view the selected monitor and cursor and keep frames after sharing ends.\n"
            "Input can reach any focused app. Keep this terminal open; do not background or suspend this command.\n"
            "Before continuing, bind BOTH Ctrl+Alt+Escape and Ctrl+Alt+Shift+Escape to:\n"
            "  framewisp --stop-sharing\n"
            "The second binding is needed when the agent holds Shift. Test your bindings.\n"
            "Ctrl+C here also stops sharing. Stop sharing before detaching from tmux or screen.",
            flush=True,
        )
        if gnome_xorg():
            print(
                "While sharing, framewisp watches this desktop for your own keyboard, mouse and touch input\n"
                "and pauses agent actions while you use it. It ignores slow pointer motion and input sent\n"
                "by programs, such as on-screen keyboards."
            )
        elif cosmic_wayland():
            print(
                "While sharing, framewisp watches your seat's keyboards, mice and touch devices through the\n"
                "activity service, if it is installed, and pauses agent actions while you use them.\n"
                "It ignores slow pointer motion."
            )
        if gnome_xorg() or cosmic_wayland():
            print(
                "It does not log which keys or buttons you use, or where you point. If it cannot watch,\n"
                "this terminal says so before it says Attached. This does not replace the stop shortcuts above.",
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
        low_latency=low_latency,
    )


def share_desktop(
    session_dir: Path,
    terminal: int | None,
    *,
    teaching: Teaching | None = None,
    low_latency: bool = False,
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
                low_latency=low_latency,
            )
    except (OSError, RuntimeError) as failure:
        print(f"Could not share the desktop: {failure}", file=sys.stderr)
        return 1


def _share_desktop(
    session_dir: Path,
    terminal: int | None,
    *,
    teaching: Teaching | None = None,
    low_latency: bool = False,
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
    gate = ActionGate()
    kind: DesktopKind = "attached" if teaching is None else "teaching"
    metadata_path = session_dir / "session.json"
    wrote_metadata = False
    watch: LoginSessionWatch | None = None
    physical_input: XorgPhysicalInput | RemoteReports | None = None
    # Why an attached session does not observe physical input.
    unobserved: str | None = None
    capture_descriptor: int | None = None
    shared = False
    # Why a started share ended, for the summary printed when it stops.
    reasons: list[str] = []
    control: TerminalControl | None = None
    # The action state the loop last read, or None before the first read.
    state: ActionStateName | None = None

    def request_stop(signum: int, frame: FrameType | None) -> None:
        stop.set()

    def check_terminal() -> None:
        if terminal is not None and not foreground_terminal(terminal):
            raise RuntimeError(
                "This session's terminal is no longer in the foreground; disconnecting."
            )

    def check_observing() -> None:
        lost = gate.lost()
        if lost is None:
            return
        # The activity service also ends the connection when the user leaves the
        # login session, which must end the share as a stop does.
        if watch is not None:
            watch.check()
        if stop.is_set():
            assert portal is not None
            raise portal.interruption("Stopped sharing.")
        raise RuntimeError(
            "Physical input can no longer be observed, so actions cannot "
            f"pause for you: {lost}"
        )

    def interrupted() -> bool:
        dispatch_events()
        return stop.is_set()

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
    # A background read of the terminal then fails, and a flush proceeds,
    # instead of stopping the runner; the foreground check ends the share.
    previous |= {
        sig: signal.signal(sig, signal.SIG_IGN)
        for sig in (signal.SIGTTIN, signal.SIGTTOU)
    }

    def handle(
        connection: socket.socket, admitted: Callable[[], Blocked | None]
    ) -> None:
        assert portal is not None
        data: dict[str, object] | None = None
        with connection:

            def answer(
                status: int, error: str | None, blocked: Blocked | None = None
            ) -> None:
                try:
                    result = {
                        "status": status,
                        "error": error,
                        "data": data,
                        "blocked": None if blocked is None else asdict(blocked),
                    }
                    connection.sendall((json.dumps(result) + "\n").encode())
                except OSError:
                    pass

            def parse(line: bytes) -> InputAction | Path | str | Subscribe:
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
            if isinstance(request, Subscribe):
                assert streams is not None
                streams.subscribe(connection.dup())
                return
            command = (
                "screenshot"
                if isinstance(request, Path)
                else "teach-note" if isinstance(request, str) else request.action
            )
            inputs = AttachedInput(
                geometry,
                lambda: caller_gone(connection),
                admitted if isinstance(request, InputAction) else unblocked,
            )

            def failed(failure: BaseException) -> str:
                """Classify a failure while holding the command's lock, if it took one.

                The input lock keeps queued input from reaching the desktop before
                a failure stops it; a lesson's lock keeps its final status from
                being chosen before a note's failure is recorded."""
                assert portal is not None
                if isinstance(failure, ActionBlocked):
                    return failure.blocked.message(command, sent=inputs.sent)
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
            status, error, blocked, locked = 0, None, None, False
            try:
                inputs.wait()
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
                if isinstance(failure, ActionBlocked):
                    blocked = failure.blocked
            finally:
                if locked:
                    held.release()
            answer(status, error, blocked)

    def serve(listener: socket.socket, emergency: socket.socket) -> None:
        try:
            while not stop.is_set():
                readable, _, _ = select.select([listener, emergency], [], [], 0.05)
                for endpoint in readable:
                    connection, _ = endpoint.accept()
                    if endpoint is emergency:
                        connection.close()
                        continue
                    # Admit on arrival, so a pause or suspension while the
                    # request is read or waits for the input lock refuses it.
                    worker = Thread(
                        target=handle, args=(connection, gate.admit()), daemon=True
                    )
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
                # The desktop directory is in the validated XDG_RUNTIME_DIR.
                login = watch_login_session(stop, directory.parent)
                if isinstance(login, Unwatched):
                    watch = login.sleep
                    unseen = (
                        "Locking the screen, switching users or sleeping"
                        if watch is None
                        else "Locking the screen or switching users"
                    )
                    print(
                        f"{unseen} will not stop this desktop share: {login.reason}.",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    watch = login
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
                    geometry = AttachedGeometry(
                        portal, session_dir / "capture.log", low_latency=low_latency
                    )
                    streams = (
                        StreamServer(geometry.stream, stop)
                        if teaching is None
                        else None
                    )
                    server = Thread(
                        target=serve, args=(listener, emergency), daemon=True
                    )
                    server.start()
                    try:
                        portal.open(allow_input=teaching is None)
                        shared = True
                        if teaching is not None:
                            capture_descriptor = portal.capture_fd()
                        # A stop that arrived while the portal answered, such
                        # as a lock, ends the share before a lesson begins or
                        # actions resume. COSMIC's lock file, a login session
                        # that is closing and the loss of logind send no event,
                        # so also check for them.
                        dispatch_events()
                        if watch is not None:
                            watch.check()
                        if stop.is_set():
                            raise portal.interruption("Stopped while starting.")
                        if teaching is not None:
                            teaching.start(
                                f"pipewiresrc fd={capture_descriptor} path={portal.node}"
                            )
                        else:
                            # Open it only now: during approval nothing would
                            # read it, and the input would pile up.
                            opened = observe_desktop(watch, interrupted)
                            if isinstance(opened, Unavailable):
                                unobserved = opened.reason
                            else:
                                physical_input = opened
                                gate.start_observing(
                                    # The service already coalesced its reports.
                                    physical_input
                                    if isinstance(physical_input, RemoteReports)
                                    else ActivityReporter(physical_input)
                                )
                            # Physical input during approval is not a takeover.
                            # The indicator then starts by showing the
                            # resumption.
                            gate.resume()
                        indicator = SharingIndicator(
                            portal.bus, stop, gate if teaching is None else None
                        )
                        if teaching is None:
                            # Opening the source, resuming and building the
                            # indicator can take a while. Check for its
                            # loss and for a stop, such as a lock, before
                            # registering the indicator.
                            check_observing()
                            dispatch_events()
                            if watch is not None:
                                watch.check()
                            if stop.is_set():
                                raise portal.interruption("Stopped while starting.")
                        try:
                            indicator.start()
                        except GLib.Error:
                            indicator.close()
                            print(UNAVAILABLE, file=sys.stderr, flush=True)
                        # Neither admit actions nor flush input once the
                        # terminal belongs to another job.
                        check_terminal()
                        if teaching is None:
                            if terminal is not None:
                                control = TerminalControl(terminal, gate)
                            # Only now can Ctrl+S not block this output.
                            if unobserved is not None:
                                print(UNOBSERVED.format(unobserved), flush=True)
                            announce_ready()
                        while not stop.wait(0.02):
                            check_terminal()
                            if guard is not None and guard.poll() is not None:
                                raise RuntimeError(
                                    "The X11 input release helper exited; disconnecting."
                                )
                            dispatch_events()
                            if stop.is_set():
                                break
                            if teaching is None:
                                polled, state = state, gate.state()
                                check_observing()
                                if state != polled:
                                    print(ANNOUNCEMENTS[state], flush=True)
                                    indicator.show(state)
                                if control is not None:
                                    control.poll(state)
                            else:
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
                        if streams is not None:
                            streams.close(timeout=0.2)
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
        if control is not None:
            control.close()
        if physical_input is not None:
            # A command's thread may still be reading it.
            gate.stop_observing()
            physical_input.close()
        if watch is not None:
            watch.close()
            if watch.left is not None:
                reasons.insert(0, watch.left)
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
