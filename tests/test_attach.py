"""Cancellation tests replace portal I/O; live consent is tested on the desktop."""

# pyright: reportMissingModuleSource=false

import errno
import json
import os
import pty
import select
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import time
from ast import literal_eval
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from threading import Event, Thread, Timer
from typing import cast
from unittest.mock import Mock

import pytest
from gi.repository import GLib

from framewisp import attach, desktop_capture
from framewisp.actions import InputAction
from framewisp.activity import ActivityReporter
from framewisp.attach import (
    BUTTONS,
    KEYCODES,
    ActionBlocked,
    AttachedInput,
    attach_session,
    share_desktop,
    unblocked,
)
from framewisp.client import Client
from framewisp.connection import (
    DesktopKind,
    DesktopSessionMetadata,
    read_session_metadata,
    request_desktop,
)
from framewisp.desktop_capture import (
    COMMAND_CANCELLED,
    AttachedGeometry,
    CaptureError,
    newest_frame,
    open_destination,
    write_png,
)
from framewisp.keys import CLICK_BUTTONS


def desktop_session(session_dir: Path) -> DesktopSessionMetadata:
    session = read_session_metadata(session_dir)
    assert isinstance(session, DesktopSessionMetadata), session
    return session


from test_stop_event import INTERRUPT_NEXT_WAIT

from framewisp.desktop import lock_desktop, stop_sharing
from framewisp.errors import SessionError
from framewisp.physical_input import InputSample
from framewisp.portal import DesktopPortal
from framewisp.recovery import (
    recover_session,
    runtime_dir_path,
    session_lock,
    write_journal,
)
from framewisp.release_guard import (
    LATE_PRESS,
    RELEASE,
    finish_release_guard,
    start_release_guard,
)
from framewisp.takeover import ActionGate, ActionStateName, Blocked
from framewisp.teaching import Teaching


def stub_portal(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, tuple[object, ...]]]:
    calls: list[tuple[str, tuple[object, ...]]] = []

    def send(self: DesktopPortal, method: str, signature: str, *values: object) -> None:
        calls.append((method, values))

    @contextmanager
    def source(_portal: DesktopPortal) -> Generator[str]:
        yield "videotestsrc num-buffers=1 ! video/x-raw,width=800,height=600"

    monkeypatch.setattr(DesktopPortal, "input", send)
    monkeypatch.setattr(desktop_capture, "capture_source", source)
    return calls


@pytest.fixture
def portal_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, tuple[object, ...]]]:
    return stub_portal(monkeypatch)


def request(action: str, parameters: dict[str, object]) -> InputAction:
    """Parse an attached input request with the runner's defaults."""
    defaults: dict[str, object] = {"modifier": []}
    return InputAction.parse(action, defaults | parameters)


def input_without_bus(
    stop: Event,
    *,
    low_latency: bool = False,
    blocked: Callable[[], Blocked | None] = unblocked,
) -> AttachedInput:
    portal = object.__new__(DesktopPortal)
    portal.size = (800, 600)
    portal.layout_changed = Event()
    portal.node = 1
    geometry = AttachedGeometry(portal, Path("unused"), low_latency=low_latency)
    portal.stop = stop
    return AttachedInput(geometry, lambda: False, blocked)


@pytest.mark.parametrize(
    "chord,code,modifiers",
    [
        ("Ctrl+comma", 51, (29,)),
        ("Ctrl+,", 51, (29,)),
        ("Ctrl+slash", 53, (29,)),
        ("Ctrl+backslash", 43, (29,)),
        ("Ctrl+Shift+comma", 51, (29, 42)),
        ("Ctrl+less", 51, (29, 42)),
        ("Ctrl++", 13, (29, 42)),
        ("Shift+plus", 13, (42,)),
        ("Home", 102, ()),
        ("End", 107, ()),
        ("Page_Up", 104, ()),
        ("Page_Down", 109, ()),
        ("Shift+Tab", 15, (42,)),
    ]
    + [(f"F{number}", 58 + number, ()) for number in range(1, 11)]
    + [("F11", 87, ()), ("F12", 88, ())],
)
def test_attached_key_codes_and_release(
    portal_calls: list[tuple[str, tuple[object, ...]]],
    chord: str,
    code: int,
    modifiers: tuple[int, ...],
) -> None:
    inputs = input_without_bus(Event())
    inputs.perform(request("key", {"chord": chord, "hold": 0, "modifier_lead": 0}))
    expected = [
        *((modifier, 1) for modifier in modifiers),
        (code, 1),
        (code, 0),
        *((modifier, 0) for modifier in reversed(modifiers)),
    ]
    assert portal_calls == [("NotifyKeyboardKeycode", values) for values in expected]
    assert not inputs.keys


# R-INPUT-5, R-INPUT-7
@pytest.mark.parametrize("interrupted", [False, True])
def test_attached_chord_holds_keys_together(
    portal_calls: list[tuple[str, tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    interrupted: bool,
) -> None:
    stop = Event()
    inputs = input_without_bus(stop)
    original_wait = inputs.wait
    held: list[list[int]] = []

    def wait(seconds: float = 0) -> None:
        if seconds:
            assert seconds == 0.2
            held.append(list(inputs.keys))
            if interrupted:
                stop.set()
        original_wait(seconds)

    monkeypatch.setattr(inputs, "wait", wait)
    with pytest.raises(InterruptedError) if interrupted else nullcontext():
        inputs.perform(request("key", {"chord": "z+Right", "hold": 0.2}))
    z, right = KEYCODES["z"], KEYCODES["right"]
    assert held == [[z, right]]
    assert [values for _, values in portal_calls] == [
        (z, 1),
        (right, 1),
        (right, 0),
        (z, 0),
    ]


# R-INPUT-9
@pytest.mark.parametrize(
    ("action", "parameters"),
    [
        ("key", {"chord": "Shift+F8", "hold": 0, "modifier_lead": 0.2}),
        (
            "click",
            {
                "x": 10,
                "y": 20,
                "button": "left",
                "count": 1,
                "modifier": ["shift"],
                "modifier_lead": 0.2,
            },
        ),
    ],
)
def test_attached_modifiers_lead_what_they_modify(
    portal_calls: list[tuple[str, tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    parameters: dict[str, object],
) -> None:
    inputs = input_without_bus(Event())
    original_wait = inputs.wait
    waits: list[tuple[float, list[int]]] = []
    calls: list[int] = []

    def wait(seconds: float = 0) -> None:
        if seconds:
            waits.append((seconds, list(inputs.keys)))
            calls.append(len(portal_calls))
        original_wait(seconds)

    monkeypatch.setattr(inputs, "wait", wait)
    inputs.perform(request(action, parameters))
    shift = KEYCODES["shift"]
    # The lead starts once Shift is the only input sent, and ends with Shift
    # the only input still to release.
    assert waits[0] == waits[-1] == (0.2, [shift])
    assert portal_calls[: calls[0]] == [("NotifyKeyboardKeycode", (shift, 1))]
    assert portal_calls[calls[-1] :] == [("NotifyKeyboardKeycode", (shift, 0))]


# R-INPUT-5
def test_failed_release_after_caller_is_gone_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[object] = []
    z, right = KEYCODES["z"], KEYCODES["right"]

    def send(self: DesktopPortal, method: str, signature: str, *values: object) -> None:
        if values[1] == 0:
            released.append(values[0])
            if values[0] == right:
                raise GLib.Error("release refused")

    monkeypatch.setattr(DesktopPortal, "input", send)
    inputs = input_without_bus(Event())
    inputs.gone = lambda: inputs.keys == [z, right]
    # The runner ends the share for this error, unlike for a cancelled command.
    with pytest.raises(GLib.Error, match="release refused"):
        inputs.perform(request("key", {"chord": "z+Right", "hold": 60}))
    assert released == [right, z]


# R-ATTACH-10, R-INPUT-9
@pytest.mark.parametrize("low_latency,settle", [(False, 0.05), (True, 0.005)])
def test_attached_click_waits_after_motion(
    portal_calls: list[tuple[str, tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    low_latency: bool,
    settle: float,
) -> None:
    inputs = input_without_bus(Event(), low_latency=low_latency)

    def wait(seconds: float = 0) -> None:
        if seconds:
            portal_calls.append(("wait", (seconds,)))

    monkeypatch.setattr(inputs, "wait", wait)
    inputs.perform(
        request("click", dict(x=10, y=20, button="left", count=2, modifier=["shift"]))
    )
    shift = KEYCODES["shift"]
    assert portal_calls == [
        ("NotifyKeyboardKeycode", (shift, 1)),
        ("wait", (0.05,)),
        ("NotifyPointerMotionAbsolute", (1, 10, 20)),
        ("wait", (settle,)),
        ("NotifyPointerButton", (272, 1)),
        ("NotifyPointerButton", (272, 0)),
        ("wait", (0.1,)),
        ("NotifyPointerButton", (272, 1)),
        ("NotifyPointerButton", (272, 0)),
        ("wait", (0.05,)),
        ("NotifyKeyboardKeycode", (shift, 0)),
    ]


def test_attached_buttons_cover_all_click_buttons(
    portal_calls: list[tuple[str, tuple[object, ...]]],
) -> None:
    assert BUTTONS.keys() == CLICK_BUTTONS.keys()
    inputs = input_without_bus(Event())
    inputs.perform(request("click", {"x": 10, "y": 20, "button": "middle", "count": 1}))
    assert [call for call in portal_calls if call[0] == "NotifyPointerButton"] == [
        ("NotifyPointerButton", (274, 1)),
        ("NotifyPointerButton", (274, 0)),
    ]


# R-INPUT-5, R-ATTACH-8
@pytest.mark.parametrize("layout_change", [False, True])
@pytest.mark.parametrize(("button", "code"), [("left", 272), ("middle", 274)])
def test_stop_releases_drag_and_modifiers(
    portal_calls: list[tuple[str, tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    button: str,
    code: int,
    layout_change: bool,
) -> None:
    stop = Event()
    inputs = input_without_bus(stop)
    original_move = inputs.move

    def move_and_stop(x: int, y: int) -> None:
        original_move(x, y)
        if inputs.buttons:
            (inputs.portal.layout_changed if layout_change else stop).set()

    monkeypatch.setattr(inputs, "move", move_and_stop)
    expected = ValueError if layout_change else InterruptedError
    with pytest.raises(
        expected, match="Attach again" if layout_change else COMMAND_CANCELLED
    ):
        inputs.perform(
            request(
                "drag",
                {
                    "x1": 10,
                    "y1": 10,
                    "x2": 100,
                    "y2": 100,
                    "button": button,
                    "modifier": ["ctrl", "shift"],
                    "modifier_lead": 0,
                    "duration": 0,
                },
            )
        )
    assert portal_calls[-3:] == [
        ("NotifyPointerButton", (code, 0)),
        ("NotifyKeyboardKeycode", (KEYCODES["shift"], 0)),
        ("NotifyKeyboardKeycode", (KEYCODES["ctrl"], 0)),
    ]
    assert not inputs.keys and not inputs.buttons
    stop.set()
    before = list(portal_calls)
    with pytest.raises(InterruptedError):
        inputs.perform(request("type", {"text": "never sent", "interval": 0}))
    assert portal_calls == before


# R-TAKEOVER-5, R-INPUT-5
@pytest.mark.parametrize("transition", ["takeover", "suspend"])
def test_blocking_cancels_drag_and_releases_held_input(
    portal_calls: list[tuple[str, tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
) -> None:
    now = [0.0]
    gate = ActionGate(lambda: now[0])
    inputs = input_without_bus(Event(), blocked=gate.admit())
    original_move = inputs.move

    def move_and_block(x: int, y: int) -> None:
        original_move(x, y)
        if inputs.buttons:
            if transition == "takeover":
                gate.observe(active=True, held=False)
            else:
                gate.suspend()

    monkeypatch.setattr(inputs, "move", move_and_block)
    drag = request(
        "drag",
        {
            "x1": 10,
            "y1": 10,
            "x2": 100,
            "y2": 100,
            "button": "left",
            "modifier": ["ctrl"],
            "modifier_lead": 0,
            "duration": 1,
        },
    )
    with pytest.raises(ActionBlocked):
        inputs.perform(drag)
    assert portal_calls[-2:] == [
        ("NotifyPointerButton", (BUTTONS["left"], 0)),
        ("NotifyKeyboardKeycode", (KEYCODES["ctrl"], 0)),
    ]
    assert not inputs.keys and not inputs.buttons
    if transition == "takeover":
        now[0] += 5
    else:
        gate.resume()
    assert gate.admit()() is None
    # The blocked command's later input stays refused once actions are enabled.
    before = list(portal_calls)
    with pytest.raises(ActionBlocked) as refused:
        inputs.perform(request("type", {"text": "never sent", "interval": 0}))
    assert refused.value.blocked == Blocked("enabled", 0.0)
    assert portal_calls == before


# R-TAKEOVER-5, R-INPUT-5
def test_failed_release_after_blocking_raises_the_release_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def send(self: DesktopPortal, method: str, signature: str, *values: object) -> None:
        if values[1] == 0:
            raise GLib.Error("release refused")

    monkeypatch.setattr(DesktopPortal, "input", send)
    gate = ActionGate()
    inputs = input_without_bus(Event(), blocked=gate.admit())

    def suspend_while_held() -> bool:
        if inputs.keys:
            gate.suspend()
        return False

    inputs.gone = suspend_while_held
    # A failed release still ends the share rather than counting as a refusal.
    with pytest.raises(GLib.Error, match="release refused"):
        inputs.perform(request("key", {"chord": "z", "hold": 60}))


@pytest.mark.parametrize(
    ("action", "target"),
    [
        ("click", {"x": 900, "y": 100, "button": "left", "count": 1}),
        ("drag", {"x1": 10, "y1": 10, "x2": 900, "y2": 100, "duration": 1}),
        ("drag", {"x1": 900, "y1": 10, "x2": 10, "y2": 100, "duration": 1}),
        ("move", {"x": 900, "y": 100}),
        ("scroll", {"x": 10, "y": 700, "direction": "up", "ticks": 1}),
    ],
)
def test_target_outside_monitor_sends_no_input(
    portal_calls: list[tuple[str, tuple[object, ...]]],
    action: str,
    target: dict[str, object],
) -> None:
    inputs = input_without_bus(Event())
    parameters = {"button": "left", "modifier": ["ctrl"], "modifier_lead": 0.01}
    with pytest.raises(ValueError, match="inside the shared"):
        inputs.perform(request(action, parameters | target))
    assert portal_calls == []


@pytest.mark.parametrize("arguments", [["key", "a"], ["screenshot", "/tmp/unused.png"]])
def test_disconnected_cli(arguments: list[str], tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "framewisp", str(tmp_path), *arguments],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 1
    assert "disconnected" in result.stderr
    assert "Traceback" not in result.stderr
    assert not (tmp_path / "inputs.jsonl").exists()


def test_stale_attach_socket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with tempfile.TemporaryDirectory(prefix="fw-stale-") as temporary:
        missing = Path(temporary) / "gone"
    session = DesktopSessionMetadata(
        session_directory=tmp_path,
        kind="attached",
        command_socket=missing / "command.sock",
        share_token="token",
    )
    assert request_desktop(session, "click", {}) == 1
    assert "disconnected" in capsys.readouterr().err


_SERVER = INTERRUPT_NEXT_WAIT + """
import errno
import os
import sys
import threading
import time
import weakref
from pathlib import Path
import framewisp.activity_client as activity_client
import framewisp.attach as attach
import framewisp.desktop_capture as desktop_capture
import framewisp.login_watch as login_watch
from framewisp.portal import DesktopPortal
from framewisp.physical_input import InputSample, Unavailable
from framewisp.takeover import ActionGate
from gi.repository import Gio, GLib
# Never reach the developer's own activity service.
activity_client.SOCKET = Path(os.environ['XDG_RUNTIME_DIR']) / 'activity.sock'
activity_client.OWNER = os.getuid()
class PhysicalInput:
    # Simulated physical input: each 'physical' file is one input. Reading
    # fails once 'lose-activity' exists and has allowed the number of
    # reads it holds, if any.
    held = False
    reads = 0
    def read(self):
        PhysicalInput.reads += 1
        lose = root / 'lose-activity'
        if lose.exists() and PhysicalInput.reads > int(lose.read_text() or 0):
            return Unavailable('The simulated source stopped.')
        path = root / 'physical'
        active = path.exists()
        if active:
            PhysicalInput.held = {'press': True, 'release': False}.get(path.read_text(), PhysicalInput.held)
            path.unlink()
        return InputSample(time.monotonic(), active, PhysicalInput.held)
    def close(self):
        (root / 'source-closed').touch()
original_observe_desktop = attach.observe_desktop
def observe_desktop(watch, interrupted):
    assert (root / 'approve').exists()
    (root / 'observing').touch()
    while (root / 'hold-observing').exists():
        time.sleep(.01)
    return PhysicalInput() if (root / 'physical-input').exists() else original_observe_desktop(watch, interrupted)
attach.observe_desktop = observe_desktop
class Gate(ActionGate):
    def __init__(self):
        super().__init__()
        Gate.active = self
    def resume(self):
        super().resume()
        (root / 'resumed').touch()
        if (root / 'stop-on-resume').exists():
            # A stop queued while actions resume, as a lock can be.
            GLib.idle_add(Portal.active().stop.set)
    def admit(self):
        check = super().admit()
        with (root / 'admitted').open('a') as out:
            out.write('admitted\\n')
        return check
attach.ActionGate = Gate
test_bus = Gio.TestDBus.new(Gio.TestDBusFlags.NONE)
test_bus.up()
root = Path(sys.argv[1])
if (root / 'xvfb').exists():
    # $DISPLAY is a private Xvfb. GTestDBus hid it from child processes.
    os.putenv('DISPLAY', os.environ['DISPLAY'])
if (root / 'no-login-timers').exists():
    # Leave only signals and direct checks to notice the user leaving.
    login_watch.STATE_INTERVAL = login_watch.LOCK_FILE_INTERVAL = 3_600_000
def inject(method, values):
    # Send input to $DISPLAY through XTEST, as GNOME's portal does on Xorg.
    from Xlib import X, display
    from Xlib.ext import xtest
    global xdisplay
    if xdisplay is None:
        xdisplay = display.Display()
    if method == 'NotifyPointerMotionAbsolute':
        _, x, y = values
        xtest.fake_input(xdisplay, X.MotionNotify, x=round(x), y=round(y))
    elif method == 'NotifyPointerButton':
        kind = X.ButtonPress if values[1] else X.ButtonRelease
        xtest.fake_input(xdisplay, kind, {272: 1, 274: 2, 273: 3}[values[0]])
    elif method == 'NotifyPointerAxisDiscrete':
        for kind in (X.ButtonPress, X.ButtonRelease):
            xtest.fake_input(xdisplay, kind, 5 if values[1] > 0 else 4)
    else:
        code = values[0] + 8 if method == 'NotifyKeyboardKeycode' else xdisplay.keysym_to_keycode(values[0])
        xtest.fake_input(xdisplay, X.KeyPress if values[1] else X.KeyRelease, code)
    xdisplay.sync()
xdisplay = None
class Portal:
    def __init__(self, stop):
        Portal.active = weakref.ref(self)
        self.revoked = False
        self.lost = None
        self.stop = stop
        self.size = (800, 600)
        self.layout_changed = threading.Event()
        self.node = 1
        self.closed = False
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    def open(self, **options):
        assert options == {'allow_input': not (root / 'teach').exists()}
        (root / 'waiting').touch()
        while not (root / 'approve').exists():
            attach.dispatch_events()
            if (root / 'interrupt-wait').exists():
                interrupt_next_wait()
            if self.stop.wait(.01):
                raise self.interruption('Stopped while waiting for desktop permission.')
        if (root / 'no-size').exists():
            self.size = None
        if (root / 'stop-on-approval').exists():
            # A stop queued while the portal answers, as a lock can be.
            GLib.idle_add(self.stop.set)
    interruption = DesktopPortal.interruption
    connection_closed = DesktopPortal.connection_closed
    def input(self, method, signature, *values):
        global pending_signal
        with (root / 'events').open('a') as out:
            out.write(repr((method, values)) + '\\n')
        if (root / 'xvfb').exists():
            inject(method, values)
        if (root / 'block-input').exists():
            (root / 'block-input').unlink()
            (root / 'blocking').touch()
            while not self.closed:
                if (root / 'end-input').exists():
                    # The backend fails the call before the main thread
                    # dispatches the signal that explains why.
                    pending_signal = ((root / 'end-input').read_text(), time.monotonic() + .05)
                    break
                if (root / 'fail-input').exists():
                    if (root / 'fail-input').read_text() == 'backend':
                        raise RuntimeError(f'injected portal failure: {values!r}')
                    break
                time.sleep(.01)
            raise GLib.Error.new_literal(Gio.io_error_quark(), 'The connection is closed', Gio.IOErrorEnum.CLOSED)
        if (root / 'fail').exists():
            # Include the values, as a real portal error might.
            raise RuntimeError(f'injected portal failure: {values!r}')
    def capture_fd(self):
        return os.open('/dev/null', os.O_RDONLY)
    def close(self):
        if not self.closed:
            self.closed = True
            self.bus.close_sync(None)
            time.sleep(.1)
            (root / 'closed').touch()
attach.DesktopPortal = Portal
from contextlib import contextmanager
@contextmanager
def capture_source(portal):
    if (root / 'no-video').exists():
        raise attach.CaptureError("No video")
    if (root / 'video').exists():
        source = (root / 'video').read_text()
        with (root / 'opens').open('a') as log:
            print('opened', file=log)
        try:
            yield source
        finally:
            (root / 'ended').touch()
        return
    if (root / 'failed-stream').exists():
        yield 'videotestsrc num-buffers=3 is-live=true ! video/x-raw,width=800,height=600,framerate=30/1 ! identity error-after=2'
        return
    size = root / 'pixels'
    w, h = size.read_text().split('x') if size.exists() else (800, 600)
    yield f'videotestsrc num-buffers=1 ! video/x-raw,width={w},height={h}'
desktop_capture.capture_source = capture_source
original_playing = desktop_capture.playing
@contextmanager
def playing(pipeline):
    with original_playing(pipeline):
        changing = pipeline.get_by_name('changing')
        if changing is not None:
            Portal.active().changing = changing
        yield
desktop_capture.playing = playing
lesson = None
if (root / 'teach').exists():
    from framewisp.teaching import Teaching
    class TestTeaching(Teaching):
        def start(self, source):
            super().start('videotestsrc name=testsrc is-live=true ! video/x-raw,width=320,height=240 ! identity name=testidentity sleep-time=100000')
        def append(self, entry):
            if entry['type'] == 'note' and (root / 'fail-note').exists():
                (root / 'noting').touch()
                # Fail once the runner waits for the lock to close the lesson.
                if not self.lock.runner_waiting.wait(5):
                    raise AssertionError('The runner did not close the lesson.')
                raise OSError(errno.EIO, 'Input/output error')
            super().append(entry)
        def drain(self):
            # Drain only the first frame, which makes the session ready. A
            # later frame write would wait for the note's lock, which the
            # note holds until the runner waits for it to close the lesson.
            if self.count and (root / 'fail-note').exists():
                return False
            return super().drain()
        def close(self, *args, **kwargs):
            if (root / 'slow-close').exists():
                time.sleep(.8)
            return super().close(*args, **kwargs)
    class RunnerSignalingLock:
        def __init__(self, lock):
            self.lock = lock
            self.runner_waiting = threading.Event()
        def acquire(self, *args, **kwargs):
            if (
                threading.current_thread() is threading.main_thread()
                and Portal.active().stop.is_set()
            ):
                self.runner_waiting.set()
            return self.lock.acquire(*args, **kwargs)
        def release(self):
            self.lock.release()
        __enter__ = acquire
        def __exit__(self, *exception):
            self.release()
    lesson = TestTeaching(root / 'lesson', 'Perform a task')
    lesson.lock = RunnerSignalingLock(lesson.lock)
def post_gst_error(element_name, message):
    from gi.repository import Gst
    element = lesson.pipeline.get_by_name(element_name)
    if element is None:
        iterator = lesson.pipeline.iterate_elements()
        while True:
            status, candidate = iterator.next()
            if status != Gst.IteratorResult.OK:
                break
            factory = candidate.get_factory()
            if factory is not None and factory.get_name() == element_name:
                element = candidate
                break
    assert element is not None, element_name
    element.post_message(
        Gst.Message.new_error(
            element,
            GLib.Error.new_literal(Gst.resource_error_quark(), message, Gst.ResourceError.FAILED),
            'injected',
        )
    )
def post_source_error():
    post_gst_error('testidentity', 'Capture stream disconnected')
    post_gst_error('testsrc', 'Internal data stream error.')
original_dispatch = attach.dispatch_events
revoke_at = None
pending_signal = None
injected_error = False
def dispatch():
    if (root / 'resize').exists():
        from gi.repository import Gst
        (root / 'resize').unlink()
        Portal.active().changing.set_property('caps', Gst.Caps.from_string('video/x-raw,width=1200,height=900'))
    if (root / 'layout-change').exists():
        Portal.active().layout_changed.set()
        (root / 'changed').touch()
    global revoke_at, pending_signal, injected_error
    original_dispatch()
    if (root / 'transitions').exists():
        # Simulated action state changes, applied together in order.
        for transition in (root / 'transitions').read_text().split():
            if transition == 'hold':
                Gate.active.observe(active=True, held=True)
            else:
                getattr(Gate.active, transition)()
        (root / 'transitions').unlink()
        (root / 'transitioned').touch()
    if pending_signal is not None and time.monotonic() >= pending_signal[1]:
        active = Portal.active()
        if pending_signal[0] == 'revoke':
            active.revoked = True
            active.stop.set()
        else:
            active.connection_closed(active.bus, True, None)
        pending_signal = None
    if (root / 'lose-bus').exists() and pending_signal is None:
        (root / 'lose-bus').unlink()
        if (root / 'eos-first').exists():
            lesson.source_ended.set()
            pending_signal = ('lose-bus', time.monotonic() + .05)
        elif (root / 'error-first').exists():
            post_source_error()
            pending_signal = ('lose-bus', time.monotonic() + .05)
        else:
            Portal.active().connection_closed(None, True, None)
    if (root / 'source-end').exists():
        lesson.source_ended.set()
    if (root / 'source-error').exists() and not injected_error:
        injected_error = True
        post_source_error()
    if (root / 'revoke').exists():
        if (root / 'eos-first').exists() and not lesson.source_ended.is_set():
            lesson.source_ended.set()
            revoke_at = time.monotonic() + .05
        elif (root / 'error-first').exists() and not injected_error:
            injected_error = True
            post_source_error()
            revoke_at = time.monotonic() + .05
        elif (root / 'storage-error').exists() and not injected_error:
            injected_error = True
            post_gst_error('fdsink', 'No space left on the resource.')
            revoke_at = time.monotonic() + .05
        elif (root / 'encoding-error').exists() and not injected_error:
            injected_error = True
            post_gst_error('vp8enc', 'Could not encode frame')
            revoke_at = time.monotonic() + .05
        if revoke_at is not None and time.monotonic() < revoke_at:
            return
        active = Portal.active()
        active.revoked = True
        if lesson is not None:
            lesson.source_ended.set()
        active.stop.set()
attach.dispatch_events = dispatch
original_save_screenshot = attach.save_screenshot
def save_screenshot(geometry, destination):
    global revoke_at
    portal = geometry.portal
    if (root / 'empty-screenshot').exists():
        lesson.source_ended.set()
        revoke_at = time.monotonic() + .1
        (root / 'revoke').touch()
        return desktop_capture.newest_frame('videotestsrc num-buffers=0', portal.stop, root / 'capture.log')
    if (root / 'error-screenshot').exists():
        stop, log = portal.stop, geometry.log
        try:
            return desktop_capture.newest_frame('videotestsrc ! identity error-after=1', stop, log)
        finally:
            if lesson is not None:
                lesson.source_ended.set()
            revoke_at = time.monotonic() + .05
            (root / 'revoke').touch()
    if not (root / 'slow-screenshot').exists():
        return original_save_screenshot(geometry, destination)
    (root / 'capturing').touch()
    portal.stop.wait(10)
    raise InterruptedError('screenshot stopped')
attach.save_screenshot = save_screenshot
if len(sys.argv) > 2:
    import fcntl, termios
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    raise SystemExit(attach.attach_session(root / 'session', teaching=lesson))
raise SystemExit(attach.share_desktop(root / 'session', None, teaching=lesson))
"""


def wait_file(path: Path) -> None:
    deadline = time.monotonic() + 5
    while not path.exists():
        assert time.monotonic() < deadline, f"Timed out waiting for {path}"
        time.sleep(0.01)


@pytest.fixture(autouse=True)
def private_xdg_runtime_dir(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="fw-attach-", dir="/tmp") as directory:
        monkeypatch.setenv("XDG_RUNTIME_DIR", directory)
        # Never watch the developer's real login session.
        monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", f"unix:path={directory}/no-bus")
        # Never send X11 releases to the developer's real display.
        monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
        monkeypatch.setenv("WAYLAND_DISPLAY", "framewisp-test-unused")
        monkeypatch.delenv("XDG_CURRENT_DESKTOP", raising=False)
        yield Path(directory)


@pytest.fixture
def x11_desktop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make attach treat the desktop as X11, with an xdotool that logs releases."""
    tools = tmp_path / "tools"
    tools.mkdir()
    log = tmp_path / "releases"
    xdotool = tools / "xdotool"
    xdotool.write_text(
        f'#!/bin/sh\n[ -e "{tmp_path}/xdotool-fails" ] && exit 1\n'
        # Take as long as the real final release does.
        f'case " $* " in *" sleep "*) sleep {LATE_PRESS};; esac\n'
        f'echo "$*" >> "{log}"\n'
    )
    xdotool.chmod(0o755)
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.delenv("WAYLAND_DISPLAY")
    monkeypatch.setenv("DISPLAY", ":framewisp-test")
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    return log


STARTUP_RELEASE = " ".join(RELEASE)
FINAL_RELEASE = " ".join([*RELEASE, "sleep", str(LATE_PRESS), *RELEASE])


def releases(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def wait_releases(log: Path, count: int) -> list[str]:
    deadline = time.monotonic() + 5
    while len(releases(log)) < count:
        assert time.monotonic() < deadline, f"Expected {count} releases"
        time.sleep(0.01)
    return releases(log)


# R-ATTACH-1, R-TEACH-5
@pytest.mark.parametrize("teach", [False, True])
def test_background_process_group_cannot_attach(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    teach: bool,
) -> None:
    # Stubs model a background job; no terminal is allocated.
    def background_group(_descriptor: int) -> int:
        return os.getpgrp() + 1

    def is_terminal(_descriptor: int) -> bool:
        return True

    monkeypatch.setattr(os, "isatty", is_terminal)
    monkeypatch.setattr(os, "tcgetpgrp", background_group)
    monkeypatch.setattr(sys, "stdin", Mock(isatty=lambda: True, fileno=lambda: 0))
    monkeypatch.setattr(sys, "stdout", Mock(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError))
    teaching = Teaching(tmp_path / "lesson", "Show task") if teach else None
    assert attach_session(tmp_path / "session", teaching=teaching) == 1
    assert "foreground interactive terminal" in capsys.readouterr().err
    assert not (tmp_path / "session").exists()
    assert not (tmp_path / "lesson").exists()


# R-ATTACH-2
@pytest.mark.parametrize("target", ["xdg-runtime-dir", "framewisp"])
def test_attach_refuses_shared_desktop_directory(
    private_xdg_runtime_dir: Path, target: str
) -> None:
    directory = private_xdg_runtime_dir / "framewisp"
    directory.mkdir(mode=0o700)
    shared = private_xdg_runtime_dir if target == "xdg-runtime-dir" else directory
    shared.chmod(0o755)
    try:
        with pytest.raises(RuntimeError, match="private"), lock_desktop():
            pass
    finally:
        shared.chmod(0o700)
    assert not (directory / "desktop.lock").exists()


# R-ATTACH-2
@pytest.mark.parametrize(
    "target,message",
    [
        ("xdg-runtime-dir", "XDG_RUNTIME_DIR must be owned by you"),
        ("framewisp", "must be a private directory owned by you"),
    ],
)
def test_attach_refuses_desktop_directory_of_another_user(
    private_xdg_runtime_dir: Path,
    target: str,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = private_xdg_runtime_dir / "framewisp"
    directory.mkdir(mode=0o700)
    if target == "framewisp":
        monkeypatch.setattr("framewisp.desktop.desktop_directory", lambda: directory)
    other = os.getuid() + 1
    monkeypatch.setattr(os, "getuid", lambda: other)
    with pytest.raises(RuntimeError, match=message), lock_desktop():
        pass
    assert not (directory / "desktop.lock").exists()


@pytest.fixture
def runner(
    tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[subprocess.Popen[str]]:
    param = getattr(request, "param", None)
    if param == "teaching":
        (tmp_path / "teach").touch()
    elif param == "physical-input":
        # Simulate physical input with the files `physical` writes.
        (tmp_path / "physical-input").touch()
    process = subprocess.Popen(
        [sys.executable, "-c", _SERVER, str(tmp_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_file(tmp_path / "waiting")
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)


# R-INPUT-8, R-LOG-1, R-LOG-9
def test_attached_cli_input_retention(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    session_dir = tmp_path / "session"
    for arguments in [
        ("type", "--interval", "0", "café 日本語 😀"),
        ("key", "Shift+a"),
        ("key", "Ctrl+a"),
        ("key", "--private", "Ctrl+Shift+a"),
    ]:
        result = subprocess.run(
            [sys.executable, "-m", "framewisp", str(session_dir), *arguments],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert result.returncode == 0, result.stderr
    raw = (session_dir / "inputs.jsonl").read_text()
    events = [json.loads(line) for line in raw.splitlines()]
    assert "café 日本語 😀" not in raw
    assert "Shift+a" not in raw
    assert "Ctrl+Shift+a" not in raw
    assert events[-1]["parameters"] == {
        "private": True,
        "hold": 0.05,
        "modifier_lead": 0.05,
    }
    assert "Ctrl+a" in raw
    assert all(event["returncode"] == 0 for event in events if event["event"] == "end")
    (tmp_path / "fail").touch()
    result = subprocess.run(
        [sys.executable, "-m", "framewisp", str(session_dir), "type", "secret"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 1
    raw = (session_dir / "inputs.jsonl").read_text()
    assert "secret" not in raw
    assert runner.wait(timeout=5) == 1


# R-TEACH-1, R-TEACH-3
@pytest.mark.parametrize("runner", ["teaching"], indirect=True)
@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_teaching_runner_records_notes_rejects_input_and_finalizes(
    tmp_path: Path, runner: subprocess.Popen[str], stop_signal: int
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Teaching session ready:")
    assert (tmp_path / "lesson/frames/000000.png").exists()
    # R-TAKEOVER-14
    assert not (tmp_path / "observing").exists()
    session_dir = tmp_path / "session"
    note = subprocess.run(
        [
            sys.executable,
            "-m",
            "framewisp",
            str(session_dir),
            "teach-note",
            "This is the expected outcome",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert note.returncode == 0, note.stderr
    metadata = json.loads((session_dir / "session.json").read_text())
    assert metadata["kind"] == "teaching"
    for arguments in [("click", "20", "20"), ("type", "secret")]:
        refused = subprocess.run(
            [sys.executable, "-m", "framewisp", str(session_dir), *arguments],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert refused.returncode == 1
        assert "this is a teaching session" in refused.stderr
        assert "--stop-sharing" not in refused.stderr
    # The runner empties the input log at startup, and a refused command adds
    # no entry.
    assert (session_dir / "inputs.jsonl").read_text() == ""
    for command in ["status", "stop"]:
        refused = subprocess.run(
            [sys.executable, "-m", "framewisp", str(session_dir), command],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert refused.returncode == 1
        assert "Ctrl+C in its terminal" in refused.stderr
        assert "--stop-sharing" not in refused.stderr
    session = desktop_session(session_dir)
    assert request_desktop(session, "click", {"x": 20, "y": 20}) == 1
    assert (
        request_desktop(
            session,
            "screenshot",
            {"path": str(tmp_path / "lesson/video.webm")},
        )
        == 1
    )
    assert not (tmp_path / "events").exists()
    runner.send_signal(stop_signal)
    assert runner.wait(timeout=5) == 0
    assert runner.stderr is not None
    assert "Partial lesson" not in runner.stderr.read()
    manifest = json.loads((tmp_path / "lesson/lesson.json").read_text())
    assert manifest["status"] == "complete"
    assert (
        "This is the expected outcome"
        in (tmp_path / "lesson/timeline.jsonl").read_text()
    )
    assert (tmp_path / "closed").exists()
    assert not (session_dir / "session.json").exists()


@pytest.mark.parametrize("runner", ["teaching"], indirect=True)
def test_stop_sharing_allows_teaching_to_finalize(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    wait_file(tmp_path / "lesson/frames/000000.png")
    (tmp_path / "slow-close").touch()
    assert stop_sharing() == 0
    assert runner.wait(timeout=5) == 0
    stdout, _ = runner.communicate(timeout=5)
    assert stdout.endswith(
        "Stopped sharing. Your apps and desktop are still running.\n"
    )
    assert (
        json.loads((tmp_path / "lesson/lesson.json").read_text())["status"]
        == "complete"
    )


@pytest.mark.parametrize("runner", ["teaching"], indirect=True)
def test_note_failure_during_a_user_stop_fails_the_lesson(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "fail-note").touch()
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Teaching session ready:")
    note = subprocess.Popen(
        [sys.executable, "-m", "framewisp", str(tmp_path / "session")]
        + ["teach-note", "A note"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_file(tmp_path / "noting")
        runner.send_signal(signal.SIGINT)
        assert note.wait(timeout=5) == 1
        assert runner.wait(timeout=5) == 1
    finally:
        if note.poll() is None:
            note.terminate()
            note.wait(timeout=5)
    manifest = json.loads((tmp_path / "lesson/lesson.json").read_text())
    assert manifest["status"] == "failed"
    assert "Input/output error" in manifest["error"]
    stdout, stderr = runner.communicate(timeout=5)
    assert "Partial lesson:" in stderr
    assert "Lesson saved" not in stdout


@pytest.mark.parametrize("runner", ["teaching"], indirect=True)
@pytest.mark.parametrize("screenshot", [False, True])
@pytest.mark.parametrize("eos_first", [False, True])
def test_portal_revocation_finishes_teaching_even_during_screenshot(
    tmp_path: Path,
    runner: subprocess.Popen[str],
    screenshot: bool,
    eos_first: bool,
) -> None:
    (tmp_path / "approve").touch()
    wait_file(tmp_path / "lesson/frames/000000.png")
    worker: Thread | None = None
    results: list[int] = []
    if eos_first:
        (tmp_path / "eos-first").touch()
    if screenshot:
        (tmp_path / "slow-screenshot").touch()
        worker = Thread(
            target=lambda: results.append(
                request_desktop(
                    desktop_session(tmp_path / "session"),
                    "screenshot",
                    {"path": str(tmp_path / "screenshot.png")},
                )
            )
        )
        worker.start()
        wait_file(tmp_path / "capturing")
        note = subprocess.run(
            [
                sys.executable,
                "-m",
                "framewisp",
                str(tmp_path / "session"),
                "teach-note",
                "Sampling and notes continue during capture",
            ],
            capture_output=True,
            text=True,
            timeout=2,
        )
        assert note.returncode == 0, note.stderr
        wait_file(tmp_path / "lesson/frames/000001.png")
    try:
        (tmp_path / "revoke").touch()
        assert runner.wait(timeout=2) == 0
        assert (
            json.loads((tmp_path / "lesson/lesson.json").read_text())["status"]
            == "complete"
        )
    finally:
        if worker is not None:
            if runner.poll() is None:
                runner.terminate()
            worker.join(timeout=5)
            assert not worker.is_alive()
    if screenshot:
        assert results == [1]


# R-TEACH-4
@pytest.mark.parametrize("runner", ["teaching"], indirect=True)
def test_source_end_without_revocation_marks_teaching_failed(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Teaching session ready:")
    (tmp_path / "source-end").touch()
    assert runner.wait(timeout=5) == 1
    manifest = json.loads((tmp_path / "lesson/lesson.json").read_text())
    assert manifest["status"] == "failed"
    assert "ended unexpectedly" in manifest["error"]
    assert runner.stderr is not None
    assert (
        "Stopped sharing: Teaching capture ended unexpectedly." in runner.stderr.read()
    )


@pytest.mark.parametrize("runner", ["teaching"], indirect=True)
def test_portal_revocation_after_source_error_completes_teaching(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Teaching session ready:")
    (tmp_path / "error-first").touch()
    (tmp_path / "revoke").touch()
    assert runner.wait(timeout=5) == 0
    stdout, stderr = runner.communicate(timeout=5)
    assert "Stopped sharing:" not in stderr
    assert "Partial lesson:" not in stderr
    assert "Lesson saved:" in stdout
    assert stdout.endswith(
        "Stopped sharing. Your apps and desktop are still running.\n"
    )
    manifest = json.loads((tmp_path / "lesson/lesson.json").read_text())
    assert manifest["status"] == "complete"
    assert manifest["error"] is None


# R-TEACH-4
@pytest.mark.parametrize("runner", ["teaching"], indirect=True)
def test_source_error_without_revocation_marks_teaching_failed(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Teaching session ready:")
    (tmp_path / "source-error").touch()
    assert runner.wait(timeout=5) == 1
    manifest = json.loads((tmp_path / "lesson/lesson.json").read_text())
    assert manifest["status"] == "failed"
    assert "Teaching capture failed:" in manifest["error"]
    assert "Capture stream disconnected" in manifest["error"]
    _, stderr = runner.communicate(timeout=5)
    assert "Stopped sharing: Teaching capture failed:" in stderr
    assert "Partial lesson:" in stderr


# R-TEACH-4
@pytest.mark.parametrize("runner", ["teaching"], indirect=True)
@pytest.mark.parametrize("failure_flag", ["storage-error", "encoding-error"])
def test_storage_or_encoding_error_before_revocation_fails_teaching(
    tmp_path: Path, runner: subprocess.Popen[str], failure_flag: str
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Teaching session ready:")
    (tmp_path / failure_flag).touch()
    (tmp_path / "revoke").touch()
    assert runner.wait(timeout=5) == 1
    manifest = json.loads((tmp_path / "lesson/lesson.json").read_text())
    assert manifest["status"] == "failed"
    assert "Teaching capture failed:" in manifest["error"]
    stdout, stderr = runner.communicate(timeout=5)
    assert "Stopped sharing: Teaching capture failed:" in stderr
    assert "Partial lesson:" in stderr
    assert "Lesson saved:" not in stdout


@pytest.mark.parametrize("runner", ["teaching"], indirect=True)
def test_screenshot_eos_during_revocation_does_not_fail_teaching(
    tmp_path: Path,
    runner: subprocess.Popen[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "approve").touch()
    wait_file(tmp_path / "lesson/frames/000000.png")
    (tmp_path / "empty-screenshot").touch()
    assert (
        request_desktop(
            desktop_session(tmp_path / "session"),
            "screenshot",
            {"path": str(tmp_path / "screenshot.png")},
        )
        == 1
    )
    assert COMMAND_CANCELLED in capsys.readouterr().err
    assert runner.wait(timeout=5) == 0
    assert (
        json.loads((tmp_path / "lesson/lesson.json").read_text())["status"]
        == "complete"
    )


@pytest.mark.parametrize("runner", [None, "teaching"], indirect=True)
def test_screenshot_error_with_unwritable_capture_log_during_revocation_does_not_fail_share(
    tmp_path: Path,
    runner: subprocess.Popen[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "approve").touch()
    if (tmp_path / "teach").exists():
        wait_file(tmp_path / "lesson/frames/000000.png")
    else:
        assert runner.stdout is not None
        read_terminal(runner.stdout.fileno(), b"Attached:")
    (tmp_path / "session" / "capture.log").mkdir()
    (tmp_path / "error-screenshot").touch()
    assert (
        request_desktop(
            desktop_session(tmp_path / "session"),
            "screenshot",
            {"path": str(tmp_path / "screenshot.png")},
        )
        == 1
    )
    assert COMMAND_CANCELLED in capsys.readouterr().err
    assert runner.wait(timeout=5) == 0
    if (tmp_path / "teach").exists():
        assert (
            json.loads((tmp_path / "lesson/lesson.json").read_text())["status"]
            == "complete"
        )


# R-INPUT-5
@pytest.mark.parametrize(
    ("arguments", "presses"),
    [
        (["key", "--hold", "60", "z+Right"], [KEYCODES["z"], KEYCODES["right"]]),
        (["drag", "--duration", "60", "10", "10", "100", "100"], [BUTTONS["left"]]),
    ],
    ids=["key", "drag"],
)
def test_killed_caller_releases_held_input(
    tmp_path: Path,
    runner: subprocess.Popen[str],
    arguments: list[str],
    presses: list[int],
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    session_dir = tmp_path / "session"
    events = tmp_path / "events"

    def sent(pressed: int) -> list[int]:
        calls = [literal_eval(line) for line in events.read_text().splitlines()]
        return [
            values[0]
            for method, values in calls
            if method != "NotifyPointerMotionAbsolute" and values[1] == pressed
        ]

    command = subprocess.Popen(
        [sys.executable, "-m", "framewisp", str(session_dir), *arguments]
    )
    try:
        wait_file(events)
        deadline = time.monotonic() + 5
        while sent(1) != presses:
            assert time.monotonic() < deadline
            time.sleep(0.01)
    finally:
        command.kill()
        command.wait(timeout=5)
    deadline = time.monotonic() + 5
    while sent(0) != presses[::-1]:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert request_desktop(desktop_session(session_dir), "key", {"chord": "a"}) == 0
    assert runner.poll() is None


def test_pending_consent_reserves_session(
    tmp_path: Path,
    runner: subprocess.Popen[str],
) -> None:
    metadata = tmp_path / "session" / "session.json"
    original = metadata.read_text()
    duplicate = subprocess.run(
        [sys.executable, "-c", _SERVER, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert duplicate.returncode == 1
    assert "is in use by a live session" in duplicate.stderr
    assert metadata.read_text() == original
    assert runner.poll() is None
    assert stop_sharing() == 0
    assert not metadata.exists()
    assert (tmp_path / "closed").exists()
    assert runner.wait(timeout=5) == 0
    stdout, stderr = runner.communicate(timeout=5)
    assert "Stopped while waiting for desktop permission." in stderr
    assert "Stopped sharing" not in stdout


@pytest.mark.parametrize("runner", ["attached", "teaching"], indirect=True)
def test_signal_during_a_wait_cancels_pending_consent(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    metadata = tmp_path / "session" / "session.json"
    assert metadata.exists()
    (tmp_path / "interrupt-wait").touch()
    try:
        _, stderr = runner.communicate(timeout=5)
    finally:
        runner.kill()  # A deadlocked runner ignores SIGTERM.
    assert runner.returncode == 0
    assert "Stopped while waiting for desktop permission." in stderr
    assert (tmp_path / "closed").exists()
    assert not metadata.exists()


def test_stop_sharing_cancels_long_input_and_waits_for_cleanup(
    tmp_path: Path,
    runner: subprocess.Popen[str],
) -> None:
    session_dir = tmp_path / "session"
    assert request_desktop(desktop_session(session_dir), "key", {"chord": "a"}) == 1
    assert not (tmp_path / "events").exists()
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    command = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "framewisp",
            str(session_dir),
            "type",
            "AB",
            "--interval",
            "60",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_file(tmp_path / "events")
        started = time.monotonic()
        assert stop_sharing() == 0
        assert time.monotonic() - started < 3
        assert command.wait(timeout=5) == 1
        assert (tmp_path / "closed").exists()
        assert not (session_dir / "session.json").exists()
        assert "66" not in (tmp_path / "events").read_text()
        assert runner.wait(timeout=5) == 0
    finally:
        if command.poll() is None:
            command.terminate()
        command.wait(timeout=5)


# R-ATTACH-1
@pytest.mark.parametrize("options", [[], ["--low-latency"]])
def test_attach_requires_user_terminal(
    tmp_path: Path, private_xdg_runtime_dir: Path, options: list[str]
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "framewisp",
            str(tmp_path / "session"),
            "attach",
            *options,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == 1
    assert "Agents: do not allocate a PTY" in result.stderr
    assert (
        shlex.join(["framewisp", str(tmp_path / "session"), "attach", *options])
        in result.stderr
    )
    assert not (tmp_path / "session").exists()
    assert not (private_xdg_runtime_dir / "framewisp").exists()


def test_stop_sharing_cli_is_idempotent() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "framewisp", "--stop-sharing"],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == 0
    assert "No active" in result.stdout


def test_other_session_cannot_take_desktop(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    result = subprocess.run(
        [sys.executable, "-c", _SERVER, str(other)],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == 1
    assert (
        "Another attached or teaching session is starting or running" in result.stderr
    )
    assert "still running" not in result.stdout
    assert not (other / "waiting").exists()
    assert runner.poll() is None


def test_stop_sharing_kills_suspended_runner_and_recovers(
    tmp_path: Path,
    runner: subprocess.Popen[str],
) -> None:
    runner.send_signal(signal.SIGSTOP)
    start = time.monotonic()
    assert stop_sharing() == 0
    # Three seconds for SIGTERM, then up to one second to confirm SIGKILL.
    assert time.monotonic() - start < 5
    assert runner.wait(timeout=5) == -signal.SIGKILL
    # SIGKILL cannot remove files. The next runner must recover without trusting them.
    original = json.loads((tmp_path / "session/session.json").read_text())[
        "share_token"
    ]
    replacement = subprocess.Popen(
        [sys.executable, "-c", _SERVER, str(tmp_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5
        while (
            json.loads((tmp_path / "session/session.json").read_text())["share_token"]
            == original
        ):
            assert replacement.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert stop_sharing() == 0
        assert replacement.wait(timeout=5) == 0
    finally:
        if replacement.poll() is None:
            replacement.kill()
        replacement.wait(timeout=5)


# R-INPUT-5
def test_x11_stop_releases_held_input(
    tmp_path: Path, x11_desktop: Path, runner: subprocess.Popen[str]
) -> None:
    # The guard proves it can release before the portal opens.
    assert releases(x11_desktop) == [STARTUP_RELEASE]
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    assert stop_sharing() == 0
    # The runner must not wait out the release past --stop-sharing's SIGKILL deadline.
    assert runner.wait(timeout=5) == 0
    assert wait_releases(x11_desktop, 2) == [STARTUP_RELEASE, FINAL_RELEASE]


# R-INPUT-5
def test_x11_release_survives_killing_the_runner_job(
    tmp_path: Path, x11_desktop: Path
) -> None:
    # Ctrl+C and terminal hangup reach the whole foreground job, and SIGKILL
    # allows no cleanup. The guard runs in its own session.
    runner = subprocess.Popen(
        [sys.executable, "-c", _SERVER, str(tmp_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        wait_file(tmp_path / "waiting")
        (tmp_path / "approve").touch()
        assert runner.stdout is not None
        read_terminal(runner.stdout.fileno(), b"Attached:")
        os.killpg(runner.pid, signal.SIGKILL)
        assert runner.wait(timeout=5) == -signal.SIGKILL
        assert wait_releases(x11_desktop, 2)[1] == FINAL_RELEASE
    finally:
        if runner.poll() is None:
            runner.kill()
        runner.wait(timeout=5)


# R-INPUT-5
@pytest.mark.parametrize("problem", ["xdotool fails", "no DISPLAY"])
def test_x11_attach_refuses_without_release(
    tmp_path: Path,
    x11_desktop: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    problem: str,
) -> None:
    if problem == "no DISPLAY":
        monkeypatch.delenv("DISPLAY")
    else:
        (tmp_path / "xdotool-fails").touch()

    def no_portal(stop: Event) -> None:
        raise AssertionError("The portal opened without X11 input release.")

    monkeypatch.setattr(attach, "DesktopPortal", no_portal)
    assert share_desktop(tmp_path / "session", None) == 1
    error = capsys.readouterr().err
    assert ("DISPLAY" if problem == "no DISPLAY" else "xdotool") in error


@pytest.mark.parametrize(
    "metadata",
    [
        "",
        "{",
        "[" * 10000,
        "[]",
        "null",
        "{}",
        '{"kind": "other"}',
        '{"kind": "headless"}',
        '{"kind": []}',
        '{"kind": {}}',
    ],
)
def test_attach_refuses_metadata_of_another_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    metadata: str,
) -> None:
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    (session_dir / "session.json").write_text(metadata)

    def no_portal(stop: Event) -> None:
        raise AssertionError("The portal opened over another session's metadata.")

    monkeypatch.setattr(attach, "DesktopPortal", no_portal)
    assert share_desktop(session_dir, None) == 1
    output = capsys.readouterr()
    assert output.err.startswith("Could not share the desktop:")
    assert "session metadata remains" in output.err and " recover`" in output.err
    assert "Stopped sharing" not in output.out
    assert (session_dir / "session.json").read_text() == metadata


def children(pid: int, name: str) -> list[int]:
    found: list[int] = []
    for stat_file in Path("/proc").glob("[0-9]*/stat"):
        with suppress(OSError):
            command, fields = stat_file.read_text().rsplit(")", 1)
            # The state, then the parent PID, follow the command name.
            if int(fields.split()[1]) == pid and command.endswith(f"({name}"):
                found.append(int(stat_file.parent.name))
    return found


# R-INPUT-5
def test_x11_desktop_share_stops_when_release_guard_dies(
    tmp_path: Path, x11_desktop: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    (guard,) = children(runner.pid, "bash")
    os.kill(guard, signal.SIGKILL)
    assert runner.wait(timeout=5) == 1
    assert runner.stderr is not None
    stderr = runner.stderr.read()
    assert "Stopped sharing: " in stderr and "release helper exited" in stderr
    assert "Could not share the desktop" not in stderr
    stdout = runner.stdout.read()
    assert "Your apps and desktop are still running." in stdout
    assert "Stopped sharing." not in stdout
    # The runner performs the final release the dead guard cannot.
    assert wait_releases(x11_desktop, 2) == [STARTUP_RELEASE, FINAL_RELEASE]


def held_xtest_input() -> list[str]:
    held: list[str] = []
    for device in ("keyboard", "pointer"):
        state = subprocess.run(
            ["xinput", "query-state", f"Virtual core XTEST {device}"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        held += [line.strip() for line in state.splitlines() if "=down" in line]
    return held


# R-INPUT-5
def test_release_frees_xtest_keys_and_buttons(xvfb_display: str) -> None:
    # Like mutter, the client holding the input stays connected. Escape is
    # keycode 9; high codes such as 200 carry keysyms the keymap lacks.
    holder = subprocess.Popen(
        ["xdotool", "keydown", "Escape", "keydown", "50", "keydown", "200"]
        + ["mousedown", "1", "mousedown", "2", "mousedown", "3", "sleep", "30"]
    )
    try:
        expected = {"key[9]=down", "key[50]=down", "key[200]=down"}
        expected |= {"button[1]=down", "button[2]=down", "button[3]=down"}
        deadline = time.monotonic() + 5
        while not expected <= set(held_xtest_input()):
            assert holder.poll() is None
            assert time.monotonic() < deadline, held_xtest_input()
            time.sleep(0.01)
        subprocess.run(["xdotool", *RELEASE], check=True)
        assert held_xtest_input() == []
    finally:
        holder.kill()
        holder.wait(timeout=5)


# R-INPUT-5
def test_guard_releases_presses_that_land_after_the_runner_exits(
    xvfb_display: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    guard = start_release_guard(Event())
    assert guard is not None
    # A press the runner sent just before dying reaches X after the first release.
    pressed = time.monotonic() + LATE_PRESS / 2
    holder = subprocess.Popen(
        ["xdotool", "sleep", str(LATE_PRESS / 2), "keydown", "50"]
        + ["mousedown", "1", "sleep", "30"]
    )
    try:
        finish_release_guard(guard)
        assert guard.wait(timeout=5) == 0
        # Look only once the late press has certainly landed.
        time.sleep(max(0, pressed + 0.15 - time.monotonic()))
        assert holder.poll() is None
        assert held_xtest_input() == []
    finally:
        holder.kill()
        holder.wait(timeout=5)


def test_old_session_metadata_cannot_command_new_desktop_share(
    tmp_path: Path,
    runner: subprocess.Popen[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    old = tmp_path / "old"
    old.mkdir()
    (old / "session.json").write_text((tmp_path / "session/session.json").read_text())
    metadata = json.loads((old / "session.json").read_text())
    metadata["share_token"] = "previous-runner"
    (old / "session.json").write_text(json.dumps(metadata))
    assert request_desktop(desktop_session(old), "key", {"chord": "a"}) == 1
    error = capsys.readouterr().err
    assert "The session this command was addressed to has ended." in error
    assert "run attach" not in error
    assert not (tmp_path / "events").exists()
    assert runner.poll() is None


def request_reply(session_dir: Path, message: bytes) -> dict[str, object]:
    metadata = json.loads((session_dir / "session.json").read_text())
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(10)
        connection.connect(metadata["command_socket"])
        connection.sendall(message)
        connection.shutdown(socket.SHUT_WR)
        return cast(dict[str, object], json.loads(connection.makefile().readline()))


# R-CONTROL-1, R-CONTROL-2
def test_malformed_requests_leave_the_desktop_share_running(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    session_dir = tmp_path / "session"
    token = json.loads((session_dir / "session.json").read_text())["share_token"]
    os.mkfifo(tmp_path / "fifo")
    requests: list[dict[str, object]] = [
        {},
        {"command": 1, "parameters": {}},
        {"command": "key"},
        {"command": "key", "parameters": []},
        {"command": "key", "parameters": {}},
        {"command": "key", "parameters": {"chord": []}},
        {"command": "key", "parameters": {"chord": "\ud800"}},
        {"command": "unknown", "parameters": {}},
        {"command": "record-start", "parameters": {}},
        {"command": "click", "parameters": {"x": "a", "y": 0}},
        {"command": "screenshot"},
        {"command": "screenshot", "parameters": {"path": 1}},
        {"command": "screenshot", "parameters": {"path": "/tmp/nul\0.png"}},
        {"command": "screenshot", "parameters": {"path": "/tmp/\ud800.png"}},
        {"command": "screenshot", "parameters": {"path": "x.png"}},
        {"command": "screenshot", "parameters": {"path": ""}},
        {"command": "screenshot", "parameters": {"path": str(tmp_path)}},
        {"command": "screenshot", "parameters": {"path": str(tmp_path / "fifo")}},
        {"command": "screenshot", "parameters": {"path": "/dev/full"}},
        {
            "command": "screenshot",
            "parameters": {"path": str(tmp_path / "missing" / "x.png")},
        },
        {
            "command": "screenshot",
            "parameters": {"path": str(tmp_path / ("a" * 300))},
        },
    ]
    for message in (
        b"",
        b"\n",
        b"not json\n",
        b"\xff\n",
        b"[]\n",
        b"[" * 100000 + b"\n",
        *((json.dumps({"share_token": token} | r) + "\n").encode() for r in requests),
    ):
        response = request_reply(session_dir, message)
        assert response["status"] == 1
        assert isinstance(response["error"], str) and response["error"]
        assert runner.poll() is None
    assert not (tmp_path / "events").exists()
    session = desktop_session(session_dir)
    assert request_desktop(session, "key", {"chord": "a"}) == 0
    assert (tmp_path / "events").exists()
    click: dict[str, object] = {"x": 10, "y": 20, "button": "left", "count": 1}
    assert request_desktop(session, "click", click) == 0
    assert runner.poll() is None


# R-CONTROL-1, R-CONTROL-2
def test_trickling_client_gets_a_reply_from_the_attached_session(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    session_dir = tmp_path / "session"
    metadata = json.loads((session_dir / "session.json").read_text())
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(metadata["command_socket"])
        started = time.monotonic()
        while not select.select([connection], [], [], 0.3)[0]:
            # Without a total deadline, this client is never answered.
            assert time.monotonic() - started < 10
            connection.sendall(b" ")
        assert "Timed out waiting" in json.loads(connection.recv(4096))["error"]
    assert request_desktop(desktop_session(session_dir), "key", {"chord": "a"}) == 0
    assert runner.poll() is None


def test_screenshot_reaches_a_descriptor(tmp_path: Path) -> None:
    clip = tmp_path / "\udc80.png"
    with clip.open("wb") as output:
        frame = newest_frame("videotestsrc num-buffers=1", Event(), tmp_path / "log")
        write_png(frame, output.fileno(), Event(), tmp_path / "log")
    assert clip.read_bytes().startswith(b"\x89PNG")


# R-ATTACH-7
def test_screenshot_skips_a_leftover_first_frame(tmp_path: Path) -> None:
    # Mutter can deliver an old frame first; the ball moves in every later frame.
    caps = "video/x-raw,width=64,height=48,framerate=30/1"
    first, newest = tmp_path / "first.png", tmp_path / "newest.png"
    for path, source in [
        (first, f"videotestsrc pattern=ball num-buffers=1 ! {caps}"),
        (newest, f"videotestsrc pattern=ball is-live=true num-buffers=30 ! {caps}"),
    ]:
        with path.open("wb") as output:
            write_png(
                newest_frame(source, Event(), tmp_path / "log"),
                output.fileno(),
                Event(),
                tmp_path / "log",
            )
    assert first.read_bytes().startswith(b"\x89PNG")
    assert newest.read_bytes() != first.read_bytes()


# R-CONTROL-2
def test_screenshot_write_failure_fails_only_that_command(tmp_path: Path) -> None:
    # The log's directory is missing, as a full disk would refuse the log too.
    log = tmp_path / "missing" / "log"
    with open("/dev/full", "wb") as output:
        with pytest.raises(ValueError, match="Could not write"):
            write_png(
                newest_frame("videotestsrc num-buffers=1", Event(), log),
                output.fileno(),
                Event(),
                log,
            )


def test_capture_error_falls_back_when_capture_log_cannot_be_written(
    tmp_path: Path,
) -> None:
    writable = tmp_path / "capture.log"
    with pytest.raises(CaptureError) as raised:
        newest_frame("videotestsrc ! identity error-after=1", Event(), writable)
    assert str(raised.value) == f"Desktop capture failed. See {writable}"
    assert "Failed after iterations as requested." in writable.read_text(
        encoding="utf-8"
    )

    unwritable = tmp_path / "capture-dir"
    unwritable.mkdir()
    with pytest.raises(CaptureError) as raised:
        newest_frame("videotestsrc ! identity error-after=1", Event(), unwritable)
    message = str(raised.value)
    assert "Desktop capture failed:" in message
    assert "Failed after iterations as requested." in message
    assert f"could not write {unwritable}:" in message


# R-CONTROL-2
def test_truncate_failure_fails_only_that_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[int] = []
    close = os.close

    def refuse(descriptor: int, length: int) -> None:
        raise OSError(errno.EIO, "Input/output error")

    def refuse_close(descriptor: int) -> None:
        close(descriptor)
        closed.append(descriptor)
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "ftruncate", refuse)
    monkeypatch.setattr(os, "close", refuse_close)
    with pytest.raises(ValueError, match="Cannot save screenshot"):
        open_destination(tmp_path / "x.png")
    monkeypatch.undo()
    assert len(closed) == 1


# R-CONTROL-2, R-ATTACH-9
@pytest.mark.parametrize("failure", [None, RuntimeError("screenshot failed")])
def test_failure_closing_the_destination_fails_only_that_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception | None
) -> None:
    written: list[int] = []
    close = os.close

    def fail_on_output(descriptor: int) -> None:
        close(descriptor)
        if descriptor in written:
            # The number is free for reuse once closed.
            written.remove(descriptor)
            raise OSError(errno.EDQUOT, "Disk quota exceeded")

    def write(frame: object, output: int, stop: Event, log: Path) -> None:
        written.append(output)
        if failure is not None:
            raise failure

    stub_portal(monkeypatch)
    monkeypatch.setattr(desktop_capture, "write_png", write)
    monkeypatch.setattr(os, "close", fail_on_output)
    # A fatal screenshot failure stays fatal, whatever closing the file does.
    expected = RuntimeError if failure is not None else ValueError
    geometry = input_without_bus(Event()).geometry
    old = geometry.observe((1200, 900))
    with pytest.raises(expected):
        desktop_capture.save_screenshot(geometry, tmp_path / "x.png")
    assert geometry.current is not None
    assert geometry.current.geometry_generation != old.geometry_generation


# R-CONTROL-2
@pytest.mark.parametrize("interval", [1e10, 1e300, 2**70])
def test_huge_attached_wait_is_cancellable(interval: float) -> None:
    stop = Event()
    Timer(0.05, stop.set).start()
    with pytest.raises(InterruptedError):
        input_without_bus(stop).wait(interval)


def test_portal_failure_closes_runner(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    (tmp_path / "fail").touch()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "framewisp",
            str(tmp_path / "session"),
            "type",
            "hunter2",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 1
    assert runner.wait(timeout=5) == 1
    assert (tmp_path / "closed").exists()
    assert not (tmp_path / "session/session.json").exists()
    stdout, stderr = runner.communicate(timeout=5)
    assert "Stopped sharing: RuntimeError: input details omitted" in stderr
    # The traceback quotes the fake's source line, so match the formatted values too.
    assert "injected portal failure: (" not in result.stderr + stderr + stdout
    assert stdout.endswith("Your apps and desktop are still running.\n")
    assert "Stopped sharing." not in stdout


@contextmanager
def blocked_input(
    tmp_path: Path, runner: subprocess.Popen[str], arguments: list[str]
) -> Generator[subprocess.Popen[str]]:
    """Yield a session command whose input the fake portal holds in flight."""
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    (tmp_path / "block-input").touch()
    command = subprocess.Popen(
        [sys.executable, "-m", "framewisp", str(tmp_path / "session"), *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_file(tmp_path / "blocking")
        yield command
    finally:
        if command.poll() is None:
            command.terminate()
        command.wait(timeout=5)


@pytest.mark.parametrize("end", ["sigint", "revoke"])
@pytest.mark.parametrize("arguments", [["key", "a"], ["move", "1", "1"]])
def test_user_stop_during_input_cancels_it(
    tmp_path: Path,
    runner: subprocess.Popen[str],
    end: str,
    arguments: list[str],
) -> None:
    with blocked_input(tmp_path, runner, arguments) as command:
        if end == "sigint":
            runner.send_signal(signal.SIGINT)
        else:
            # The backend fails the input before the revocation is dispatched.
            (tmp_path / "end-input").write_text("revoke")
        _, client_stderr = command.communicate(timeout=5)
        assert command.returncode == 1
        assert COMMAND_CANCELLED in client_stderr
        assert "quark" not in client_stderr
        assert runner.wait(timeout=5) == 0
        stdout, stderr = runner.communicate(timeout=5)
        assert "Stopped sharing:" not in stderr
        assert stdout.endswith(
            "Stopped sharing. Your apps and desktop are still running.\n"
        )


@pytest.mark.parametrize("arguments", [["type", "hunter2"], ["move", "1", "1"]])
def test_lost_bus_during_input_fails_the_share(
    tmp_path: Path, runner: subprocess.Popen[str], arguments: list[str]
) -> None:
    with blocked_input(tmp_path, runner, arguments) as command:
        (tmp_path / "end-input").write_text("lose-bus")
        _, client_stderr = command.communicate(timeout=5)
        assert command.returncode == 1
        assert "The session bus connection closed." in client_stderr
        assert COMMAND_CANCELLED not in client_stderr
        assert runner.wait(timeout=5) == 1
        stdout, stderr = runner.communicate(timeout=5)
        assert (
            stderr.splitlines().count(
                "Stopped sharing: The session bus connection closed."
            )
            == 1
        )
        assert "Stopped sharing: The session bus connection closed.;" not in stderr
        assert "hunter2" not in client_stderr + stderr + stdout
        assert stdout.endswith("Your apps and desktop are still running.\n")
        assert "Stopped sharing." not in stdout


def test_lost_bus_between_characters_fails_waiting_commands(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    session_dir = tmp_path / "session"
    typing = subprocess.Popen(
        [sys.executable, "-m", "framewisp", str(session_dir)]
        + ["type", "ab", "--interval", "3"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    queued: subprocess.Popen[str] | None = None
    try:
        deadline = time.monotonic() + 5
        while "NotifyKeyboardKeysym" not in (
            (tmp_path / "events").read_text() if (tmp_path / "events").exists() else ""
        ):
            assert time.monotonic() < deadline, "Timed out waiting for a keysym"
            time.sleep(0.01)
        queued = subprocess.Popen(
            [sys.executable, "-m", "framewisp", str(session_dir), "move", "7", "7"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        # Let the queued command reach the runner and wait for the input lock.
        time.sleep(0.5)
        (tmp_path / "lose-bus").touch()
        for command in (typing, queued):
            _, client_stderr = command.communicate(timeout=5)
            assert command.returncode == 1
            assert "The session bus connection closed." in client_stderr
            assert COMMAND_CANCELLED not in client_stderr
        assert runner.wait(timeout=5) == 1
        _, stderr = runner.communicate(timeout=5)
        assert "Stopped sharing: The session bus connection closed." in stderr
        assert "(7.0, 7.0)" not in (tmp_path / "events").read_text()
    finally:
        for process in (typing, queued):
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=5)


@pytest.mark.parametrize("failure", ["closed", "backend"])
def test_input_queued_behind_a_failure_never_reaches_the_desktop(
    tmp_path: Path, runner: subprocess.Popen[str], failure: str
) -> None:
    session_dir = tmp_path / "session"
    with blocked_input(tmp_path, runner, ["type", "hunter2"]) as command:
        queued = subprocess.Popen(
            [sys.executable, "-m", "framewisp", str(session_dir), "move", "7", "7"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        # Let the queued command reach the runner and wait for the input lock.
        time.sleep(0.5)
        (tmp_path / "fail-input").write_text(failure)
        _, client_stderr = command.communicate(timeout=5)
        _, queued_stderr = queued.communicate(timeout=5)
        assert command.returncode == 1
        assert queued.returncode == 1
        assert COMMAND_CANCELLED in queued_stderr
        assert "hunter2" not in client_stderr
        assert runner.wait(timeout=5) == 1
        assert "(7.0, 7.0)" not in (tmp_path / "events").read_text()


@pytest.mark.parametrize("runner", ["teaching"], indirect=True)
@pytest.mark.parametrize("precursor", [None, "eos-first", "error-first"])
def test_lost_bus_fails_the_lesson(
    tmp_path: Path, runner: subprocess.Popen[str], precursor: str | None
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Teaching session ready:")
    if precursor is not None:
        # PipeWire's EOS or error reaches the lesson before the bus loss.
        (tmp_path / precursor).touch()
    (tmp_path / "lose-bus").touch()
    assert runner.wait(timeout=5) == 1
    manifest = json.loads((tmp_path / "lesson/lesson.json").read_text())
    assert manifest["status"] == "failed"
    assert manifest["error"] == "The session bus connection closed."
    _, stderr = runner.communicate(timeout=5)
    assert "Stopped sharing: The session bus connection closed." in stderr.splitlines()
    assert "Partial lesson:" in stderr


def test_lost_bus_while_waiting_for_permission_fails(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "lose-bus").touch()
    assert runner.wait(timeout=5) == 1
    stdout, stderr = runner.communicate(timeout=5)
    assert "Could not share the desktop: The session bus connection closed." in stderr
    assert "Stopped sharing" not in stdout + stderr


@pytest.fixture(params=["ATTACH"])
def terminal_prompt(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> Iterator[tuple[subprocess.Popen[bytes], int, bytes]]:
    """Yield a runner waiting at the confirmation prompt and all it printed.

    Parametrize indirectly with "TEACH" to start a teaching session instead.
    """
    word: str = request.param
    if word == "TEACH":
        (tmp_path / "teach").touch()
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", _SERVER, str(tmp_path), "terminal"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    try:
        yield process, master, read_terminal(master, f"Type {word}".encode())
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        try:
            os.close(master)
        except OSError:
            pass


@pytest.fixture
def terminal_process(
    terminal_prompt: tuple[subprocess.Popen[bytes], int, bytes],
) -> tuple[subprocess.Popen[bytes], int]:
    return terminal_prompt[:2]


def read_terminal(descriptor: int, expected: bytes) -> bytes:
    """Read until `expected` appears, failing with the output after 5 seconds."""
    output = b""
    deadline = time.monotonic() + 5
    while expected not in output:
        assert time.monotonic() < deadline, output
        ready, _, _ = select.select([descriptor], [], [], 0.05)
        if ready:
            output += os.read(descriptor, 4096)
    return output


# R-ATTACH-5
def test_terminal_names_stop_methods_before_confirmation(
    tmp_path: Path,
    terminal_prompt: tuple[subprocess.Popen[bytes], int, bytes],
) -> None:
    _process, _master, printed = terminal_prompt
    assert b"framewisp --stop-sharing" in printed
    assert b"Ctrl+C" in printed
    assert b"continuously view" in printed and b"keep frames" in printed
    # Only GNOME on Xorg and COSMIC on Wayland observe physical input.
    assert b"framewisp watches" not in printed
    assert not (tmp_path / "waiting").exists()


# R-ATTACH-1, R-TEACH-5
@pytest.mark.parametrize(
    ("terminal_prompt", "confirmation"),
    [
        ("ATTACH", b"yes\n"),
        ("ATTACH", b"\x04"),
        ("ATTACH", b"attach\n"),
        ("ATTACH", b"TEACH\n"),
        ("TEACH", b"yes\n"),
        ("TEACH", b"\x04"),
        ("TEACH", b"teach\n"),
        ("TEACH", b"TEACH \n"),
        ("TEACH", b"ATTACH\n"),
    ],
    indirect=["terminal_prompt"],
)
def test_terminal_requires_exact_confirmation(
    tmp_path: Path,
    terminal_process: tuple[subprocess.Popen[bytes], int],
    confirmation: bytes,
) -> None:
    process, master = terminal_process
    os.write(master, confirmation)
    assert process.wait(timeout=5) == 1
    assert not (tmp_path / "waiting").exists()
    assert not (tmp_path / "session").exists()
    assert not (tmp_path / "lesson").exists()


# R-TEACH-5
@pytest.mark.parametrize("terminal_prompt", ["TEACH"], indirect=True)
def test_teaching_terminal_starts_after_teach(
    tmp_path: Path,
    terminal_process: tuple[subprocess.Popen[bytes], int],
) -> None:
    process, master = terminal_process
    os.write(master, b"TEACH\n")
    wait_file(tmp_path / "waiting")
    assert process.poll() is None


@pytest.mark.parametrize(
    "sig", [signal.SIGHUP, signal.SIGTSTP, signal.SIGINT, signal.SIGTERM]
)
def test_terminal_runner_stops_on_exit_signals(
    tmp_path: Path,
    terminal_process: tuple[subprocess.Popen[bytes], int],
    sig: signal.Signals,
) -> None:
    process, master = terminal_process
    os.write(master, b"ATTACH\n")
    wait_file(tmp_path / "waiting")
    (tmp_path / "approve").touch()
    read_terminal(master, b"Attached:")
    process.send_signal(sig)
    assert process.wait(timeout=5) == 0
    assert (tmp_path / "closed").exists()
    assert not (tmp_path / "session/session.json").exists()


def test_closing_terminal_disconnects(
    tmp_path: Path,
    terminal_process: tuple[subprocess.Popen[bytes], int],
) -> None:
    process, master = terminal_process
    os.write(master, b"ATTACH\n")
    wait_file(tmp_path / "waiting")
    (tmp_path / "approve").touch()
    read_terminal(master, b"Attached:")
    (tmp_path / "video").write_text(IDLE_SOURCE)
    with Client(tmp_path / "session").stream() as stream:
        retained = stream.latest()
        os.close(master)
        process.wait(timeout=5)
        with pytest.raises(SessionError):
            stream.latest()
        assert bytes(retained.pixels[:3]) == b"\x00\x00\xff"
    assert (tmp_path / "closed").exists()
    assert not (tmp_path / "session/session.json").exists()


def read_for(descriptor: int, seconds: float) -> bytes:
    """Read everything printed within `seconds`."""
    output = b""
    deadline = time.monotonic() + seconds
    while (remaining := deadline - time.monotonic()) > 0:
        if select.select([descriptor], [], [], remaining)[0]:
            output += os.read(descriptor, 4096)
    return output


def blocked_state(client: Client) -> str | None:
    """Click, and return the action state that refused it, if one did."""
    try:
        client.click(1, 1)
    except SessionError as error:
        assert error.blocked is not None, error
        return error.blocked.action_state
    return None


# R-ATTACH-11, R-ATTACH-12, R-TAKEOVER-4, R-TAKEOVER-7
def test_terminal_enter_suspends_and_resumes_actions(
    tmp_path: Path,
    terminal_process: tuple[subprocess.Popen[bytes], int],
) -> None:
    process, master = terminal_process
    os.write(master, b"ATTACH\n")
    wait_file(tmp_path / "waiting")
    # Enter typed while the user approves the share is not a request.
    os.write(master, b"\n")
    (tmp_path / "approve").touch()
    read_terminal(master, b"Actions enabled")
    client = Client(tmp_path / "session")
    assert blocked_state(client) is None
    os.write(master, b"\n")
    read_terminal(master, b"Actions suspended")
    # A second Enter at once restarts the resume delay.
    os.write(master, b"\n")
    # The runner may read it a poll interval after this write.
    assert b"Actions enabled" not in read_for(master, attach.RESUME_DELAY + 0.1)
    assert blocked_state(client) == "suspended"
    assert client.screenshot(tmp_path / "suspended.png") is not None
    os.write(master, b"\n")
    read_terminal(master, b"Actions enabled")
    assert blocked_state(client) is None
    # Ctrl+S cannot stop output, which would block the runner's loop when
    # it prints; it is ordinary input instead.
    os.write(master, b"\x13\n")
    read_terminal(master, b"Actions suspended")
    assert blocked_state(client) == "suspended"
    assert not termios.tcgetattr(master)[0] & termios.IXON
    process.send_signal(signal.SIGINT)
    assert process.wait(timeout=5) == 0
    # The user's terminal gets its flow control back.
    assert termios.tcgetattr(master)[0] & termios.IXON


def wait_readable(descriptor: int) -> None:
    assert select.select([descriptor], [], [], 5)[0], "Timed out waiting for input"


# R-ATTACH-11
def test_terminal_resumes_only_on_a_lone_enter_after_a_quiet_delay() -> None:
    now = 0.0
    gate = ActionGate(lambda: now)
    master, slave = pty.openpty()

    def press(typed: bytes, at: float) -> ActionStateName:
        nonlocal now
        now = at
        if typed:
            os.write(master, typed)
            wait_readable(slave)
            # Let the terminal deliver every line of a burst.
            time.sleep(0.02)
        control.poll(gate.state())
        # Without a physical input source, actions resume at once.
        return gate.state()

    try:
        os.write(master, b"typed during consent\n")
        wait_readable(slave)
        control = attach.TerminalControl(slave, gate, lambda: now)
        assert press(b"", 0) == "enabled"
        assert press(b"\n", 1) == "suspended"
        # Each input within the delay restarts it, so a repeated or held
        # Enter never resumes.
        for at in (2, 3.5, 5):
            assert press(b"\n", at) == "suspended"
        assert press(b"\x04", 6.5) == "suspended"
        assert press(b"\n", 8) == "suspended"
        # After the delay, neither text nor a burst of lines resumes.
        assert press(b"resume\n", 10) == "suspended"
        assert press(b"\nhello\n", 12) == "suspended"
        assert press(b"\n", 14) == "enabled"
        # A suspension straight after a resume starts a fresh delay.
        gate.suspend()
        assert press(b"\n", 14.1) == "suspended"
        assert press(b"\n", 16.1) == "enabled"
        # A burst of lines is read at once, so no leftover line can undo a
        # resume from the sharing indicator.
        assert press(b"a\nb\nc\n", 17) == "suspended"
        gate.resume()
        assert press(b"", 17.1) == "enabled"
    finally:
        os.close(master)
        os.close(slave)


# R-ATTACH-11, R-TAKEOVER-12
def test_terminal_enter_cancels_a_resumption() -> None:
    now = 100.0
    # Whether a key is held, and whether input arrived since the last read.
    held, active = False, False

    class Source:
        def read(self) -> InputSample:
            nonlocal active
            sample = InputSample(now, active, held)
            active = False
            return sample

    gate = ActionGate(lambda: now)
    gate.start_observing(ActivityReporter(Source()))
    gate.resume()
    gate.suspend()
    master, slave = pty.openpty()
    try:
        control = attach.TerminalControl(slave, gate, lambda: now)
        now = 110.0
        # The indicator resumes while a key is held.
        held = active = True
        gate.resume()
        assert gate.state() == "resuming"
        os.write(master, b"\n")
        wait_readable(slave)
        control.poll(gate.state())
        assert gate.state() == "suspended"
        now = 110.125
        held, active = False, True
        assert gate.state() == "suspended"
        # Neither the release's report nor the quiet second after it resumes
        # actions.
        now = 120.0
        assert gate.state() == "suspended"
    finally:
        os.close(master)
        os.close(slave)


# R-ATTACH-11, R-ATTACH-12, R-TAKEOVER-4
def test_terminal_enter_during_a_pause_suspends_actions(
    tmp_path: Path,
    terminal_process: tuple[subprocess.Popen[bytes], int],
) -> None:
    process, master = terminal_process
    os.write(master, b"ATTACH\n")
    wait_file(tmp_path / "waiting")
    # Output stopped with Ctrl+S before the share is ready restarts when the
    # share starts.
    os.write(master, b"\x13")
    (tmp_path / "approve").touch()
    read_terminal(master, b"Actions enabled")
    transition(tmp_path, "hold")
    read_terminal(master, b"Actions paused")
    os.write(master, b"\n")
    read_terminal(master, b"Actions suspended")
    assert blocked_state(Client(tmp_path / "session")) == "suspended"
    process.send_signal(signal.SIGINT)
    assert process.wait(timeout=5) == 0


def test_stop_sharing_needs_only_standard_library() -> None:
    script = """
import sys
class NoDesktopImports:
    def find_spec(self, fullname, path, target=None):
        if fullname.split('.')[0] in {'gi', 'vncdotool', 'PIL'}:
            raise RuntimeError('Emergency stop imported ' + fullname)
sys.meta_path.insert(0, NoDesktopImports())
sys.argv = ['framewisp', '--stop-sharing']
from framewisp.__main__ import main
main()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("kind", "reply", "message"),
    [
        ("attached", b"{", "Cannot use attached session"),
        ("teaching", b"[]\n", "Cannot use teaching session"),
        ("attached", None, "Attached session is disconnected"),
        ("teaching", None, "Teaching session is disconnected"),
    ],
)
def test_desktop_request_errors_name_the_session_kind(
    tmp_path: Path,
    kind: DesktopKind,
    reply: bytes | None,
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if reply is None:
        session = DesktopSessionMetadata(
            session_directory=tmp_path,
            kind=kind,
            command_socket=Path("/nonexistent/command.sock"),
            share_token="token",
        )
        assert request_desktop(session, "key", {"chord": "a"}) == 1
    else:
        with tempfile.TemporaryDirectory(prefix="fw-bad-reply-") as directory:
            endpoint = Path(directory) / "command.sock"
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(endpoint))
                server.listen(1)

                def serve() -> None:
                    connection, _ = server.accept()
                    with connection:
                        connection.recv(4096)
                        connection.sendall(reply)

                thread = Thread(target=serve, daemon=True)
                thread.start()
                session = DesktopSessionMetadata(
                    session_directory=tmp_path,
                    kind=kind,
                    command_socket=endpoint,
                    share_token="token",
                )
                assert request_desktop(session, "key", {"chord": "a"}) == 1
                thread.join(timeout=5)
    error = capsys.readouterr().err
    assert message in error
    assert ("run teach again with a new lesson directory" in error) is (
        kind == "teaching"
    )


def test_desktop_share_refuses_unrecovered_headless_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    with session_lock(session_dir) as lock:
        assert share_desktop(session_dir, None) == 1
        assert "is in use by a live session" in capsys.readouterr().err
        write_journal(session_dir, runtime_dir_path(session_dir), lock, created=False)
    assert share_desktop(session_dir, None) == 1
    recover = shlex.join(["framewisp", str(session_dir), "recover"])
    assert f"`{recover}` first, with the framewisp version" in capsys.readouterr().err
    assert not (session_dir / "session.json").exists()
    recover_session(session_dir)


def test_recovery_refuses_live_desktop_share(
    runner: subprocess.Popen[str], tmp_path: Path
) -> None:
    metadata_path = tmp_path / "session" / "session.json"
    before = metadata_path.read_bytes()
    with pytest.raises(SessionError, match="is in use by a live session"):
        recover_session(tmp_path / "session")
    assert metadata_path.read_bytes() == before
    assert runner.poll() is None


# R-INPUT-4
def test_attached_python_client(tmp_path: Path, runner: subprocess.Popen[str]) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    directory = tmp_path / "session"
    client = Client(directory)
    with pytest.raises(SessionError, match="Cannot save screenshot"):
        client.screenshot(tmp_path / "missing" / "screen.png")
    with pytest.raises(SessionError, match="inside the shared"):
        client.click(800, 0)
    assert not (tmp_path / "events").exists()
    client.click(10, 20)
    assert (tmp_path / "events").read_text().count("NotifyPointerButton") == 2
    events = [
        json.loads(line)
        for line in (directory / "inputs.jsonl").read_text().splitlines()
    ]
    assert [event["returncode"] for event in events if event["event"] == "end"] == [
        1,
        0,
    ]


# R-ATTACH-8, R-ATTACH-9
@pytest.mark.parametrize("pixels", [(800, 600), (1600, 1200), (1000, 750), (1067, 800)])
def test_attached_native_pointer_coordinates(
    tmp_path: Path, runner: subprocess.Popen[str], pixels: tuple[int, int]
) -> None:
    width, height = pixels
    (tmp_path / "pixels").write_text(f"{width}x{height}")
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    directory = tmp_path / "session"
    client = Client(directory)
    # Direct pointer input before a screenshot still uses the native bounds.
    client.click(width - 1, height - 1)
    path = tmp_path / "screen.png"
    cli = [sys.executable, "-m", "framewisp", str(directory)]
    info = json.loads(
        subprocess.check_output([*cli, "screenshot", "--json", path], timeout=10)
    )
    assert (info["width"], info["height"]) == pixels
    assert info["path"] == str(path)
    assert path.read_bytes()[16:24] == width.to_bytes(4, "big") + height.to_bytes(
        4, "big"
    )
    generation = info["geometry_generation"]
    assert generation == client.screenshot(path) and type(generation) is int
    for action in [
        ["move", "0", "0"],
        ["scroll", "1", "2", "up"],
        ["drag", "10", "11", str(width - 1), str(height - 1), "--duration", "0.03"],
    ]:
        subprocess.run(
            [*cli, *action, "--geometry-generation", str(generation)],
            check=True,
            timeout=10,
        )
    events = tmp_path / "events"
    before = events.read_text()
    motions = [
        values
        for name, values in map(literal_eval, before.splitlines())
        if name == "NotifyPointerMotionAbsolute"
    ]
    edge = (1, (width - 1) * 800 / width, (height - 1) * 600 / height)
    assert motions == [
        edge,
        (1, 0, 0),
        (1, 800 / width, 1200 / height),
        (1, 8000 / width, 6600 / height),
        (
            1,
            round((width + 9) / 2) * 800 / width,
            round((height + 10) / 2) * 600 / height,
        ),
        edge,
    ]
    for x, y in [(width, 0), (0, height)]:
        with pytest.raises(SessionError, match="inside the shared"):
            client.click(x, y)
    assert events.read_text() == before


# R-ATTACH-8, R-ATTACH-9
def test_attached_geometry_changes(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    directory = tmp_path / "session"
    session = desktop_session(directory)
    client = Client(directory)
    path = tmp_path / "screen.png"
    first = client.screenshot(path)
    (tmp_path / "failed-stream").touch()
    with pytest.raises(SessionError, match="Cannot verify.*Desktop capture failed"):
        client.click(1, 1, geometry_generation=first)
    (tmp_path / "failed-stream").unlink()
    (tmp_path / "pixels").write_text("1200x900")
    # No monitor event or intervening screenshot announces renegotiation.
    with pytest.raises(SessionError, match="Stale geometry"):
        client.click(1, 1, geometry_generation=first)
    current = client.screenshot(path)
    assert first is not None and current is not None and first != current
    for invalid in (first, True, 0, None, "1"):
        assert (
            request_desktop(
                session,
                "drag",
                dict(
                    x1=0,
                    y1=0,
                    x2=10,
                    y2=10,
                    button="left",
                    modifier=["ctrl"],
                    duration=0,
                    geometry_generation=invalid,
                ),
            )
            == 1
        )
    events = tmp_path / "events"
    assert not events.exists()
    client.click(3, 3, geometry_generation=current)
    assert "(1, 2.0, 2.0)" in events.read_text()
    (tmp_path / "pixels").write_text("600x800")
    unavailable = client.screenshot(path)
    assert unavailable is None
    with pytest.raises(SessionError, match="dimensions disagree"):
        client.click(1, 1)
    (tmp_path / "pixels").write_text("800x600")
    assert client.screenshot(path) not in (None, first, current)
    before = events.read_text()
    with pytest.raises(SessionError, match="no verified geometry"):
        client.click(1, 1, geometry_generation=unavailable)
    (tmp_path / "no-video").touch()
    with pytest.raises(SessionError, match="Cannot verify"):
        client.click(1, 1)
    (tmp_path / "no-video").unlink()
    (tmp_path / "layout-change").touch()
    wait_file(tmp_path / "changed")
    with pytest.raises(SessionError, match="Attach again"):
        client.click(1, 1)
    assert client.screenshot(path) is None
    assert events.read_text() == before
    assert request_desktop(session, "key", {"chord": "a"}) == 0


# R-ATTACH-8
@pytest.mark.parametrize("missing", ["no-size", "no-video"])
def test_unverified_geometry_preserves_keyboard_and_screenshots(
    tmp_path: Path, runner: subprocess.Popen[str], missing: str
) -> None:
    (tmp_path / missing).touch()
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    directory = tmp_path / "session"
    client = Client(directory)
    with pytest.raises(SessionError, match="pointer coordinates"):
        client.click(10, 10)
    assert not (tmp_path / "events").exists()
    assert request_desktop(desktop_session(directory), "key", {"chord": "a"}) == 0
    (tmp_path / missing).unlink()
    path = tmp_path / "screen.png"
    generation = client.screenshot(path)
    assert path.stat().st_size > 0
    if missing == "no-size":
        assert generation is None
        with pytest.raises(SessionError, match="monitor size"):
            client.click(10, 10)
    else:
        assert generation is not None
        client.click(10, 10, geometry_generation=generation)


IDLE_SOURCE = "videotestsrc is-live=true pattern=red ! video/x-raw,width=1000,height=750,framerate=1/300"


@pytest.fixture
def attached_client(tmp_path: Path, runner: subprocess.Popen[str]) -> Client:
    (tmp_path / "video").write_text(IDLE_SOURCE)
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    return Client(tmp_path / "session")


# R-STREAM-7
def test_stream_checks_share_and_consent(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    directory = tmp_path / "session"
    client = Client(directory)
    with (
        pytest.raises(SessionError, match="waiting for desktop permission"),
        client.stream(),
    ):
        pytest.fail("started before consent")
    (tmp_path / "video").write_text(IDLE_SOURCE)
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    bad = dict(command="stream", parameters={}, share_token="old-share")
    assert "has ended" in str(
        request_reply(directory, json.dumps(bad).encode())["error"]
    )
    assert not (tmp_path / "opens").exists()


# R-STREAM-1, R-STREAM-2, R-STREAM-3, R-STREAM-6, R-STREAM-8
def test_shared_attached_stream(tmp_path: Path, attached_client: Client) -> None:
    with attached_client.stream() as one, attached_client.stream() as two:
        first = one.latest()
        assert first.captured_ns is None and first.cursor_may_be_embedded
        assert 0 < first.received_ns <= time.monotonic_ns()
        assert first.pixels.readonly and bytes(first.pixels[:3]) == b"\x00\x00\xff"
        assert (first.width, first.height, first.stride) == (1000, 750, 4000)
        assert first.geometry_generation is not None
        with pytest.raises(ValueError, match="unknown"):
            one.captured_after(0)
        assert one.after(first, timeout=0.05) is None
        other = two.latest()
        assert other.received_ns == first.received_ns
        assert other.geometry_generation == first.geometry_generation
        attached_client.click(999, 749, geometry_generation=first.geometry_generation)
        assert "(1, 799.2, 599.2)" in (tmp_path / "events").read_text()
        assert (tmp_path / "opens").read_text().splitlines() == ["opened"]
        two.close()
        assert one.latest() == first
        assert not (tmp_path / "ended").exists()
    wait_file(tmp_path / "ended")
    assert bytes(first.pixels[:3]) == b"\x00\x00\xff"
    assert attached_client.screenshot(tmp_path / "s.png") == first.geometry_generation


# R-STREAM-1, R-STREAM-8, R-ATTACH-9
def test_stream_resize_during_input(tmp_path: Path, attached_client: Client) -> None:
    (tmp_path / "video").write_text(
        'videotestsrc is-live=true ! capsfilter name=changing caps="video/x-raw,width=800,height=600"'
    )
    with attached_client.stream() as stream:
        original = stream.latest()
        assert (original.width, original.height) == (800, 600)
        (tmp_path / "resize").touch()
        frame = original
        until = time.monotonic() + 5
        while frame.width == original.width:
            assert time.monotonic() < until
            following = stream.after(frame, timeout=2)
            assert following is not None
            frame = following
        assert frame.height == 900 and frame.width == 1200
        assert frame.geometry_generation != original.geometry_generation
        with pytest.raises(SessionError, match="Stale geometry"):
            attached_client.click(
                3, 3, geometry_generation=original.geometry_generation
            )
        assert not (tmp_path / "events").exists()
        attached_client.click(3, 3, geometry_generation=frame.geometry_generation)
        assert "(1, 2.0, 2.0)" in (tmp_path / "events").read_text()
        (tmp_path / "layout-change").touch()
        wait_file(tmp_path / "changed")
        with pytest.raises(SessionError, match="Attach again"):
            attached_client.click(1, 1)
        fresh = stream.after(stream.latest(), timeout=2)
        assert fresh is not None and fresh.geometry_generation is None


# R-STREAM-5, R-STREAM-7
def test_attached_stream_failure_isolated(
    tmp_path: Path, attached_client: Client
) -> None:
    (tmp_path / "video").write_text("videotestsrc num-buffers=0")
    with pytest.raises(SessionError, match="ended"), attached_client.stream():
        pytest.fail("stream started without frames")
    (tmp_path / "video").write_text(
        "videotestsrc is-live=true ! video/x-raw,framerate=10/1 ! identity error-after=7"
    )
    with attached_client.stream() as stream:
        frame = stream.latest()
        with pytest.raises(SessionError, match="capture failed"):
            while True:
                later = stream.after(frame, timeout=2)
                assert later is not None
                frame = later
    (tmp_path / "video").write_text(IDLE_SOURCE)
    with attached_client.stream() as again:
        assert again.latest().sequence == 1
        attached_client.click(1, 1)


# R-STREAM-1, R-STREAM-2, R-STREAM-4, R-STREAM-7
@pytest.mark.parametrize("end", ["revoke", "stop"])
def test_attached_stream_stop_and_revocation(
    tmp_path: Path, attached_client: Client, runner: subprocess.Popen[str], end: str
) -> None:
    with attached_client.stream() as stream, attached_client.stream() as stalled:
        first = stream.latest()
        stalled.latest()
        errors: list[SessionError] = []

        def wait() -> None:
            try:
                stream.after(first, timeout=5)
            except SessionError as error:
                errors.append(error)

        thread = Thread(target=wait)
        thread.start()
        if end == "revoke":
            (tmp_path / "revoke").touch()
        else:
            assert stop_sharing() == 0
        assert runner.wait(timeout=3) == 0
        thread.join(timeout=1)
        assert not thread.is_alive() and errors
        with pytest.raises(SessionError):
            stalled.latest()
        assert bytes(first.pixels[:3]) == b"\x00\x00\xff"


# R-STREAM-1, R-STREAM-8
def test_stream_skips_stale_frame_while_input_is_held(
    tmp_path: Path, attached_client: Client
) -> None:
    (tmp_path / "video").write_text(
        "videotestsrc pattern=red num-buffers=1 ! c. "
        "videotestsrc pattern=blue is-live=true ! identity sleep-time=20000 ! c. "
        "concat name=c ! video/x-raw,width=800,height=600"
    )
    session = desktop_session(tmp_path / "session")
    request = dict(
        command="key",
        parameters=dict(chord="a", hold=60),
        share_token=session.share_token,
    )
    with socket.socket(socket.AF_UNIX) as key:
        key.connect(str(session.command_socket))
        key.sendall((json.dumps(request) + "\n").encode())
        wait_file(tmp_path / "events")
        with attached_client.stream() as stream:
            first = stream.latest()
            assert bytes(first.pixels[:3]) == b"\xff\x00\x00"
            assert stream.after(first, timeout=2) is not None
            assert not select.select([key], [], [], 0)[0]


# R-STREAM-1, R-STREAM-5
def test_abandoned_subscriptions_stop_startup(
    tmp_path: Path, attached_client: Client
) -> None:
    (tmp_path / "video").write_text("appsrc is-live=true")
    session = desktop_session(tmp_path / "session")
    request = dict(command="stream", parameters={}, share_token=session.share_token)
    sockets: list[socket.socket] = []
    try:
        for _ in range(4):
            peer = socket.socket(socket.AF_UNIX)
            sockets.append(peer)
            peer.connect(str(session.command_socket))
            peer.sendall((json.dumps(request) + "\n").encode())
        wait_file(tmp_path / "opens")
    finally:
        for peer in sockets:
            peer.close()
    # Retry before the worker has necessarily noticed the disconnects.
    (tmp_path / "video").write_text(IDLE_SOURCE)
    with attached_client.stream() as replacement:
        assert replacement.latest().width == 1000
    assert (tmp_path / "opens").read_text().splitlines() == ["opened", "opened"]


# R-STREAM-1, R-STREAM-2, R-STREAM-8
def test_stream_releases_startup_buffer_and_packs_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gi.repository import Gst, GstVideo

    Gst.init(None)
    caps = Gst.Caps.from_string(
        "video/x-raw,format=BGRx,width=2,height=2,framerate=30/1"
    )
    pool = Gst.BufferPool.new()
    config = pool.get_config()
    Gst.BufferPool.config_set_params(config, caps, 32, 2, 2)
    assert pool.set_config(config) and pool.set_active(True)
    params = Gst.BufferPoolAcquireParams()
    params.flags = Gst.BufferPoolAcquireFlags.DONTWAIT

    def push(producer: Gst.Element, value: int) -> None:
        status, buffer = pool.acquire_buffer(params)
        assert status == Gst.FlowReturn.OK
        GstVideo.buffer_add_video_meta_full(
            buffer,
            GstVideo.VideoFrameFlags.NONE,
            GstVideo.VideoFormat.BGRX,
            2,
            2,
            1,
            [4, 0, 0, 0],
            [16, 0, 0, 0],
        )
        buffer.fill(4, bytes([value]) * 8)
        buffer.fill(20, bytes([value + 1]) * 8)
        assert producer.emit("push-buffer", buffer) == Gst.FlowReturn.OK

    @contextmanager
    def source(_portal: DesktopPortal) -> Generator[str]:
        yield "appsrc name=producer is-live=true format=time"

    playing = desktop_capture.playing

    @contextmanager
    def feeding(pipeline: Gst.Bin) -> Generator[None]:
        producer = pipeline.get_by_name("producer")
        assert producer is not None
        producer.set_property("caps", caps)
        with playing(pipeline):
            push(producer, 1)
            yield

    monkeypatch.setattr(desktop_capture, "capture_source", source)
    monkeypatch.setattr(desktop_capture, "playing", feeding)
    geometry = input_without_bus(Event()).geometry
    with geometry.stream(lambda: True) as live:
        producer = live.pipeline.get_by_name("producer")
        assert producer is not None
        for value in range(2, 5):
            push(producer, value)
            deadline = time.monotonic() + 2
            while not live.advance(False):
                assert time.monotonic() < deadline
                time.sleep(0.005)
            assert live.pixels() == bytes([value]) * 8 + bytes([value + 1]) * 8


# R-STREAM-9
def test_pipewire_latency_request_is_limited_to_opted_in_streams() -> None:
    from gi.repository import Gst

    Gst.init(None)
    for mode in ("screenshot", "stream", "low-latency"):
        pipeline, _ = desktop_capture.capture_pipeline(
            "pipewiresrc name=monitor", mode=mode
        )
        monitor = pipeline.get_by_name("monitor")
        assert monitor is not None
        props = monitor.get_property("stream-properties")
        if mode == "low-latency":
            assert props.get_string("node.latency") == "1/60"
        else:
            assert props is None or not props.has_field("node.latency")


# R-STREAM-2
def test_bgra_stream_preserves_native_color_without_conversion() -> None:
    from gi.repository import Gst

    Gst.init(None)
    pipeline, sink = desktop_capture.capture_pipeline(
        "videotestsrc is-live=true pattern=red ! video/x-raw,format=BGRA,width=16,height=16",
        mode="stream",
    )
    with desktop_capture.playing(pipeline):
        sample = sink.emit("try-pull-sample", Gst.SECOND)
        assert sample.get_caps().get_structure(0).get_string("format") == "BGRA"
        assert sample.get_buffer().extract_dup(0, 3) == b"\x00\x00\xff"


# R-STREAM-8, R-ATTACH-8
@pytest.mark.parametrize("pixel_format", ["BGRx", "BGRA", "RGB16"])
def test_stream_and_screenshot_apply_monitor_orientation(
    tmp_path: Path, attached_client: Client, pixel_format: str
) -> None:
    from PIL import Image

    # A gradient starts black at the top. A half turn preserves the dimensions.
    (tmp_path / "video").write_text(
        "videotestsrc is-live=true pattern=gradient ! "
        f"video/x-raw,format={pixel_format},width=800,height=600,framerate=1/300 ! "
        "taginject tags=image-orientation=rotate-180"
    )
    with attached_client.stream() as stream:
        frame = stream.latest()
        assert frame.pixels[0] > 200 and frame.pixels[-4] < 20
        path = tmp_path / "rotated.png"
        assert attached_client.screenshot(path) == frame.geometry_generation
        with Image.open(path) as image:
            assert (
                image.convert("RGB").tobytes()
                == Image.frombytes(
                    "RGB", (800, 600), bytes(frame.pixels), "raw", "BGRX"
                ).tobytes()
            )


def transition(tmp_path: Path, *transitions: str) -> None:
    """Apply simulated action state changes in the runner and wait for them."""
    (tmp_path / "transitioned").unlink(missing_ok=True)
    # Rename into place, so the runner never reads a partial file.
    (tmp_path / "transitions.tmp").write_text(" ".join(transitions))
    (tmp_path / "transitions.tmp").replace(tmp_path / "transitions")
    wait_file(tmp_path / "transitioned")


def framewisp_command(tmp_path: Path, *arguments: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "framewisp", str(tmp_path / "session"), *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


# R-TAKEOVER-6, R-TAKEOVER-7
@pytest.mark.parametrize(
    "transition_name,action_state,explanation",
    [
        # A held key keeps actions paused until the sustained input limit.
        ("hold", "paused", "Actions are paused while the user uses the desktop"),
        ("suspend", "suspended", "Actions are suspended until the user resumes them"),
    ],
)
def test_blocking_refuses_input_but_keeps_viewing_and_stop(
    tmp_path: Path,
    runner: subprocess.Popen[str],
    attached_client: Client,
    transition_name: str,
    action_state: str,
    explanation: str,
) -> None:
    transition(tmp_path, transition_name)
    with attached_client.stream() as stream:
        frame = stream.latest()
        with pytest.raises(
            SessionError, match="This click action was not sent"
        ) as refused:
            attached_client.click(1, 1, geometry_generation=frame.geometry_generation)
        assert refused.value.blocked is not None
        assert refused.value.blocked.action_state == action_state
        assert (
            attached_client.screenshot(tmp_path / "s.png") == frame.geometry_generation
        )
    typing = framewisp_command(tmp_path, "type", "hunter2")
    _, stderr = typing.communicate(timeout=5)
    assert typing.returncode == 1
    assert "This type action was not sent." in stderr
    assert explanation in stderr
    assert "take a new screenshot" in stderr
    log = (tmp_path / "session" / "inputs.jsonl").read_text()
    assert "hunter2" not in stderr + log
    assert not (tmp_path / "events").exists()
    runner.send_signal(signal.SIGINT)
    assert runner.wait(timeout=5) == 0


# R-TAKEOVER-5, R-TAKEOVER-6
def test_suspension_cancels_input_in_flight_and_queued_even_after_resume(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Attached:")
    events = tmp_path / "events"
    typing = framewisp_command(tmp_path, "type", "hunter2", "--interval", "3")
    queued: subprocess.Popen[str] | None = None
    try:
        deadline = time.monotonic() + 5
        while "NotifyKeyboardKeysym" not in (
            events.read_text() if events.exists() else ""
        ):
            assert time.monotonic() < deadline, "Timed out waiting for a keysym"
            time.sleep(0.01)
        queued = framewisp_command(tmp_path, "move", "7", "7")
        admitted = tmp_path / "admitted"
        while not admitted.exists() or len(admitted.read_text().splitlines()) < 2:
            assert time.monotonic() < deadline, "Timed out waiting for admission"
            time.sleep(0.01)
        transition(tmp_path, "suspend", "resume")
        _, typing_stderr = typing.communicate(timeout=5)
        _, queued_stderr = queued.communicate(timeout=5)
        assert typing.returncode == queued.returncode == 1
        assert (
            "This type action was cancelled; part of it may have reached the desktop."
            in typing_stderr
        )
        assert "hunter2" not in typing_stderr
        assert "This move action was not sent." in queued_stderr
        for stderr in (typing_stderr, queued_stderr):
            assert "they are enabled now" in stderr
            assert "take a new screenshot" in stderr
        # Actions admitted after the suspension run, and nothing is replayed.
        moved = framewisp_command(tmp_path, "move", "8", "8")
        _, stderr = moved.communicate(timeout=5)
        assert moved.returncode == 0, stderr
        sent = events.read_text()
        assert sent.count("NotifyKeyboardKeysym") == 2
        assert "(7.0, 7.0)" not in sent
        assert "(1, 8.0, 8.0)" in sent
        assert runner.poll() is None
    finally:
        for process in (typing, queued):
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=5)


def physical(tmp_path: Path, kind: str) -> None:
    """Simulate one physical input: a press, a release or other input."""
    (tmp_path / "physical.tmp").write_text(kind)
    (tmp_path / "physical.tmp").replace(tmp_path / "physical")


# R-ATTACH-12, R-TAKEOVER-1, R-TAKEOVER-5, R-TAKEOVER-6, R-TAKEOVER-7,
# R-TAKEOVER-12
@pytest.mark.parametrize("runner", ["physical-input"], indirect=True)
def test_activity_reports_start_and_pause_attached_actions(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    physical(tmp_path, "press")
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    output = read_terminal(runner.stdout.fileno(), b"Actions resuming")
    deadline = time.monotonic() + 5
    while (tmp_path / "physical").exists():
        assert time.monotonic() < deadline, "Timed out waiting for the held key"
        time.sleep(0.01)
    # Actions do not start while a key held at the start stays held, and
    # the agent is not told to ask for another resume.
    moving = framewisp_command(tmp_path, "move", "5", "5")
    _, stderr = moving.communicate(timeout=5)
    assert moving.returncode == 1
    assert "This move action was not sent." in stderr
    assert "do not ask the user to resume them again" in stderr
    assert Client(tmp_path / "session").screenshot(tmp_path / "resuming.png")
    released = time.monotonic()
    physical(tmp_path, "release")
    output += read_terminal(runner.stdout.fileno(), b"Actions enabled")
    # A quiet second follows the release's report.
    assert time.monotonic() - released >= 1
    assert b"Actions suspended" not in output and b"paused" not in output
    # The release that started actions is not a takeover.
    moving = framewisp_command(tmp_path, "move", "6", "6")
    _, stderr = moving.communicate(timeout=5)
    assert moving.returncode == 0, stderr
    events = tmp_path / "events"
    typing = framewisp_command(tmp_path, "type", "hunter2", "--interval", "3")
    try:
        deadline = time.monotonic() + 5
        while "NotifyKeyboardKeysym" not in events.read_text():
            assert time.monotonic() < deadline, "Timed out waiting for a keysym"
            time.sleep(0.01)
        started = time.monotonic()
        physical(tmp_path, "move")
        _, stderr = typing.communicate(timeout=5)
        # Reported at once and checked while the command waits.
        assert time.monotonic() - started < 1
    finally:
        if typing.poll() is None:
            typing.terminate()
            typing.wait(timeout=5)
    assert typing.returncode == 1
    assert "This type action was cancelled" in stderr
    assert "Actions are paused because the user used the desktop" in stderr
    assert events.read_text().count("NotifyKeyboardKeysym") == 2
    read_terminal(runner.stdout.fileno(), b"Actions paused")
    runner.send_signal(signal.SIGINT)
    assert runner.wait(timeout=5) == 0


# R-TAKEOVER-14
def test_unobserved_physical_input_is_announced_before_the_share(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    # On stdout, which consent requires to be the terminal.
    output = read_terminal(runner.stdout.fileno(), b"Actions enabled")
    warning = output.index(b"will not pause agent actions")
    assert warning < output.index(b"Attached:")


# R-TAKEOVER-13
@pytest.mark.parametrize("runner", ["physical-input"], indirect=True)
def test_losing_physical_input_ends_the_share(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None and runner.stderr is not None
    read_terminal(runner.stdout.fileno(), b"Actions enabled")
    (tmp_path / "lose-activity").touch()
    assert runner.wait(timeout=5) == 1
    stderr = runner.stderr.read()
    assert "Physical input can no longer be observed" in stderr
    assert "The simulated source stopped." in stderr
    assert (tmp_path / "source-closed").exists()


# R-ATTACH-12, R-TAKEOVER-4
@pytest.mark.parametrize("runner", ["physical-input"], indirect=True)
def test_suspending_a_resumption_announces_the_suspension(
    tmp_path: Path, runner: subprocess.Popen[str]
) -> None:
    (tmp_path / "approve").touch()
    assert runner.stdout is not None
    read_terminal(runner.stdout.fileno(), b"Actions enabled")
    transition(tmp_path, "suspend")
    read_terminal(runner.stdout.fileno(), b"Actions suspended")
    physical(tmp_path, "press")
    deadline = time.monotonic() + 5
    while (tmp_path / "physical").exists():
        assert time.monotonic() < deadline, "Timed out waiting for the held key"
        time.sleep(0.01)
    # The resumption waits for the release, and the user suspends again.
    transition(tmp_path, "resume")
    transition(tmp_path, "suspend")
    read_terminal(runner.stdout.fileno(), b"Actions suspended")
    physical(tmp_path, "release")
    time.sleep(0.5)
    moving = framewisp_command(tmp_path, "move", "5", "5")
    _, stderr = moving.communicate(timeout=5)
    assert moving.returncode == 1
    assert "Actions are suspended until the user resumes them" in stderr
    runner.send_signal(signal.SIGINT)
    assert runner.wait(timeout=5) == 0


# R-TAKEOVER-10, R-TAKEOVER-13
@pytest.mark.parametrize("runner", ["physical-input"], indirect=True)
# Starting reads the source to resume, then for the sharing indicator.
@pytest.mark.parametrize("reads", ["0", "1"])
def test_physical_input_lost_while_starting_never_announces_the_share(
    tmp_path: Path, runner: subprocess.Popen[str], reads: str
) -> None:
    (tmp_path / "lose-activity").write_text(reads)
    (tmp_path / "approve").touch()
    assert runner.stdout is not None and runner.stderr is not None
    assert runner.wait(timeout=5) == 1
    assert "Attached:" not in runner.stdout.read()
    assert "Physical input can no longer be observed" in runner.stderr.read()
    assert (tmp_path / "source-closed").exists()


# R-ATTACH-11, R-TAKEOVER-12
def test_terminal_enter_cancels_a_resumption_in_the_runner(
    tmp_path: Path,
    terminal_process: tuple[subprocess.Popen[bytes], int],
) -> None:
    process, master = terminal_process
    (tmp_path / "physical-input").touch()
    os.write(master, b"ATTACH\n")
    wait_file(tmp_path / "waiting")
    (tmp_path / "approve").touch()
    read_terminal(master, b"Actions enabled")
    transition(tmp_path, "suspend")
    read_terminal(master, b"Actions suspended")
    physical(tmp_path, "press")
    deadline = time.monotonic() + 5
    while (tmp_path / "physical").exists():
        assert time.monotonic() < deadline, "Timed out waiting for the held key"
        time.sleep(0.01)
    # The indicator resumes while the key is held, then Enter cancels it.
    transition(tmp_path, "resume")
    os.write(master, b"\n")
    read_terminal(master, b"Actions suspended")
    physical(tmp_path, "release")
    time.sleep(0.5)
    assert blocked_state(Client(tmp_path / "session")) == "suspended"
    process.send_signal(signal.SIGINT)
    assert process.wait(timeout=5) == 0
    assert (tmp_path / "source-closed").exists()
