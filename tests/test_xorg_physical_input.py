"""Observe private X servers only, never the user's desktop."""

import os
import signal
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from Xlib import display as xdisplay
from Xlib.protocol import rq

from framewisp import xorg_physical_input
from framewisp.activity import ActivityReporter
from framewisp.physical_input import (
    DeviceAdded,
    DeviceEvent,
    DeviceRemoved,
    InputSample,
    Moved,
    PhysicalInputTracker,
    Pressable,
    Pressed,
    Released,
    Unavailable,
)
from framewisp.takeover import ActionGate, Blocked
from framewisp.xorg_physical_input import READ_TIMEOUT, XorgPhysicalInput

# Xvfb's XTEST devices, after the core pointer and keyboard (2 and 3), and
# its own mouse and keyboard.
XTEST_POINTER = 4
XTEST_KEYBOARD = 5
MOUSE = 6
KEYBOARD = 7
A_KEY = 38
# Seconds of a stall that fails the timing checks if a read waits for its end.
LONG_STALL = READ_TIMEOUT + 3
# XInput 1 event types, after the extension's first event.
DEVICE_VALUATOR = 0
DEVICE_KEY_PRESS = 1
DEVICE_KEY_RELEASE = 2
DEVICE_BUTTON_PRESS = 3
DEVICE_BUTTON_RELEASE = 4
DEVICE_MOTION = 5


# Mypy sees python-xlib as Any, as no stubs are packaged for it.
class _FakeDeviceInput(rq.Request):  # type: ignore[misc]
    # XTEST's FakeInput aimed at one device, which reports the input as its own.
    _request = rq.Struct(
        rq.Card8("opcode"),
        rq.Opcode(2),
        rq.RequestLength(),
        rq.Card8("event_type"),
        rq.Card8("detail"),
        # Time, root window and position, which device events do not use.
        rq.Pad(29),
        rq.Card8("deviceid"),
        rq.Binary("valuators", pad=0),
    )


class XvfbDevices:
    """Drive Xvfb's own mouse and keyboard, which are not XTEST devices, as
    physical devices would."""

    def __init__(self) -> None:
        self._display = xdisplay.Display()
        xtest = self._display.query_extension("XTEST")
        xinput = self._display.query_extension("XInputExtension")
        assert xtest is not None and xinput is not None
        self._xtest = int(xtest.major_opcode)
        self._first = int(xinput.first_event)

    def _send(
        self, device: int, kind: int, detail: int, valuators: bytes = b""
    ) -> None:
        _FakeDeviceInput(
            display=self._display.display,
            opcode=self._xtest,
            event_type=self._first + kind,
            detail=detail,
            deviceid=device,
            valuators=valuators,
        )
        self._display.sync()

    def key(self, code: int, down: bool) -> None:
        self._send(KEYBOARD, DEVICE_KEY_PRESS if down else DEVICE_KEY_RELEASE, code)

    def button(self, button: int, down: bool) -> None:
        kind = DEVICE_BUTTON_PRESS if down else DEVICE_BUTTON_RELEASE
        self._send(MOUSE, kind, button)

    def move(self, dx: int, dy: int) -> None:
        valuators = struct.pack(
            "=BBHHBB6i",
            self._first + DEVICE_VALUATOR,
            MOUSE,
            0,
            0,
            2,
            0,
            dx,
            dy,
            0,
            0,
            0,
            0,
        )
        # Detail 1 makes the motion relative.
        self._send(MOUSE, DEVICE_MOTION, 1, valuators)

    def close(self) -> None:
        self._display.close()


@pytest.fixture
def devices(xvfb_display: str) -> Iterator[XvfbDevices]:
    devices = XvfbDevices()
    try:
        yield devices
    finally:
        devices.close()


@pytest.fixture
def applied(monkeypatch: pytest.MonkeyPatch) -> list[DeviceEvent]:
    """Record the events the tracker classifies, so a test that expects no
    physical input can show that input arrived."""
    events: list[DeviceEvent] = []
    apply = PhysicalInputTracker.apply

    def record(self: PhysicalInputTracker, event: DeviceEvent) -> bool:
        events.append(event)
        return apply(self, event)

    monkeypatch.setattr(PhysicalInputTracker, "apply", record)
    return events


@pytest.fixture
def holder(xvfb_display: str) -> Iterator[None]:
    """Hold a key and a button through XTEST, as the portal does for a drag."""
    process = subprocess.Popen(
        ["xdotool", "keydown", "a", "mousedown", "1", "sleep", "30"]
    )
    try:
        deadline = time.monotonic() + 5
        while (
            "=down"
            not in subprocess.run(
                ["xinput", "query-state", str(XTEST_POINTER)],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        ):
            assert process.poll() is None
            assert time.monotonic() < deadline, "xdotool did not press"
            time.sleep(0.01)
        yield
    finally:
        process.kill()
        process.wait(timeout=5)


@pytest.fixture
def stall(xvfb_server: subprocess.Popen[bytes]) -> Iterator[Callable[[float], None]]:
    """Stop the X server for some seconds, as one that hangs with its
    connections open."""
    timers: list[threading.Timer] = []

    def stop(seconds: float) -> None:
        timer = threading.Timer(seconds, xvfb_server.send_signal, [signal.SIGCONT])
        timers.append(timer)
        xvfb_server.send_signal(signal.SIGSTOP)
        os.waitid(os.P_PID, xvfb_server.pid, os.WSTOPPED | os.WNOWAIT)
        timer.start()

    try:
        yield stop
    finally:
        for timer in timers:
            timer.cancel()
        xvfb_server.send_signal(signal.SIGCONT)


def opened() -> XorgPhysicalInput:
    source = XorgPhysicalInput.open()
    assert isinstance(source, XorgPhysicalInput), source
    return source


def sampled(sample: InputSample | Unavailable) -> tuple[bool, bool]:
    """Return a sample's active and held flags."""
    assert isinstance(sample, InputSample), sample
    return sample.active, sample.held


def idle(sample: InputSample | Unavailable) -> bool:
    return sampled(sample) == (False, False)


# R-TAKEOVER-9
def test_physical_keys_and_buttons_count_at_once(
    devices: XvfbDevices,
) -> None:
    with opened() as source:
        assert idle(source.read())
        devices.key(A_KEY, True)
        assert sampled(source.read()) == (True, True)
        devices.key(A_KEY, False)
        assert sampled(source.read()) == (True, False)
        devices.button(1, True)
        assert sampled(source.read()) == (True, True)
        devices.button(1, False)
        assert sampled(source.read()) == (True, False)
        assert idle(source.read())


# R-TAKEOVER-9
def test_physical_input_held_before_observing_counts_as_held(
    devices: XvfbDevices,
) -> None:
    devices.key(A_KEY, True)
    devices.button(1, True)
    with opened() as source:
        assert sampled(source.read()) == (False, True)
        devices.key(A_KEY, False)
        assert sampled(source.read()) == (True, True)
        devices.button(1, False)
        assert sampled(source.read()) == (True, False)


# R-TAKEOVER-9
def test_physical_motion_counts_after_5_pixels(devices: XvfbDevices) -> None:
    with opened() as source:
        devices.move(3, 0)
        assert idle(source.read())
    with opened() as source:
        # Back to back, so a stalled test cannot split them across windows.
        devices.move(3, 0)
        devices.move(0, 4)
        assert sampled(source.read()) == (True, False)


def test_disabling_a_device_drops_its_held_input(devices: XvfbDevices) -> None:
    with opened() as source:
        devices.key(A_KEY, True)
        assert sampled(source.read()) == (True, True)
        subprocess.run(["xinput", "disable", str(KEYBOARD)], check=True, timeout=10)
        assert not sampled(source.read())[1]


# R-TAKEOVER-9
def test_xtest_input_is_not_physical_input(
    holder: None, applied: list[DeviceEvent]
) -> None:
    with opened() as source:
        assert idle(source.read())
        subprocess.run(
            ["xdotool", "mousemove_relative", "--", "30", "40", "click", "4"]
            + ["keyup", "a", "key", "b", "mouseup", "1"],
            check=True,
            timeout=10,
        )
        assert idle(source.read())
    added = {e.device_id: e for e in applied if isinstance(e, DeviceAdded)}
    # The held key and button reached the tracker but did not count.
    assert added[XTEST_KEYBOARD].device.injected
    assert (Pressable.KEY, A_KEY) in added[XTEST_KEYBOARD].held
    assert added[XTEST_POINTER].held == {(Pressable.BUTTON, 1)}
    assert not added[MOUSE].device.injected and not added[KEYBOARD].device.injected
    input_events = [e for e in applied if not isinstance(e, DeviceAdded)]
    assert Pressed(XTEST_POINTER, Pressable.BUTTON, 4) in input_events
    assert Released(XTEST_KEYBOARD, Pressable.KEY, A_KEY) in input_events
    assert Released(XTEST_POINTER, Pressable.BUTTON, 1) in input_events
    moved = [e for e in input_events if isinstance(e, Moved)]
    assert moved and moved[0].device_id == XTEST_POINTER
    assert {0, 1} <= moved[0].values.keys()
    # Only the slave device's copy of each event is kept.
    assert {getattr(e, "device_id") for e in input_events} == {
        XTEST_POINTER,
        XTEST_KEYBOARD,
    }


# R-TAKEOVER-9
def test_devices_added_later_are_classified(
    xvfb_display: str, applied: list[DeviceEvent]
) -> None:
    with opened() as source:
        known = {e.device_id for e in applied if isinstance(e, DeviceAdded)}
        subprocess.run(["xinput", "create-master", "probe"], check=True, timeout=10)
        assert idle(source.read())
        added = [
            e
            for e in applied
            if isinstance(e, DeviceAdded) and e.device_id not in known
        ]
        # The new master's XTEST pointer and keyboard.
        assert len(added) == 2 and all(e.device.injected for e in added)
        subprocess.run(
            ["xinput", "remove-master", "probe pointer"], check=True, timeout=10
        )
        assert idle(source.read())
        removed = {e.device_id for e in applied if isinstance(e, DeviceRemoved)}
        assert {e.device_id for e in added} <= removed


# R-TAKEOVER-10
def test_lost_server_makes_physical_input_unavailable(
    xvfb_server: subprocess.Popen[bytes],
) -> None:
    with opened() as source:
        assert idle(source.read())
        xvfb_server.terminate()
        xvfb_server.wait(timeout=5)
        assert isinstance(source.read(), Unavailable)
        assert isinstance(source.read(), Unavailable)
        # Event loops can still unregister it.
        assert source.fileno() >= 0


# R-TAKEOVER-10
def test_stalled_server_makes_physical_input_unavailable(
    stall: Callable[[float], None], xvfb_server: subprocess.Popen[bytes]
) -> None:
    with opened() as source:
        assert idle(source.read())
        stall(LONG_STALL)
        start = time.monotonic()
        lost = source.read()
        assert time.monotonic() - start < READ_TIMEOUT + 1
        assert isinstance(lost, Unavailable)
        assert "took over" in lost.reason
        # Input during the stall may be missed, so recovery does not count.
        xvfb_server.send_signal(signal.SIGCONT)
        assert source.read() == lost
        # The server does not queue events for a source that ignores them.
        with pytest.raises(OSError):
            os.fstat(source.fileno())


# R-TAKEOVER-10
def test_backlog_too_long_to_read_is_unavailable(
    devices: XvfbDevices, monkeypatch: pytest.MonkeyPatch
) -> None:
    decode = xorg_physical_input.decode_raw_event

    def slow(evtype: int, data: bytes) -> object:
        time.sleep(0.3)
        return decode(evtype, data)

    with opened() as source:
        devices.move(1, 0)
        # The server answers at once, but its events take too long to apply.
        monkeypatch.setattr(xorg_physical_input, "READ_TIMEOUT", 0.2)
        monkeypatch.setattr(xorg_physical_input, "decode_raw_event", slow)
        assert isinstance(source.read(), Unavailable)


# R-TAKEOVER-10
def test_stall_while_reading_an_added_device_is_unavailable(
    stall: Callable[[float], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    decode = xorg_physical_input.decode_hierarchy

    def stalling(data: bytes) -> list[tuple[int, int, bool]]:
        stall(LONG_STALL)
        return decode(data)

    with opened() as source:
        subprocess.run(["xinput", "create-master", "probe"], check=True, timeout=10)
        monkeypatch.setattr(xorg_physical_input, "decode_hierarchy", stalling)
        start = time.monotonic()
        assert isinstance(source.read(), Unavailable)
        assert time.monotonic() - start < READ_TIMEOUT + 1


# R-TAKEOVER-10
def test_server_stalled_before_observing_is_unavailable(
    stall: Callable[[float], None],
) -> None:
    stall(LONG_STALL)
    start = time.monotonic()
    result = XorgPhysicalInput.open()
    assert time.monotonic() - start < READ_TIMEOUT + 1
    assert isinstance(result, Unavailable)
    assert "took over" in result.reason


def test_short_stall_keeps_held_input(
    devices: XvfbDevices, stall: Callable[[float], None]
) -> None:
    with opened() as source:
        devices.key(A_KEY, True)
        assert sampled(source.read()) == (True, True)
        stall(READ_TIMEOUT / 4)
        assert sampled(source.read()) == (False, True)
        devices.key(A_KEY, False)
        assert sampled(source.read()) == (True, False)


# R-TAKEOVER-10
def test_stalled_server_blocks_actions_without_hanging_controls(
    stall: Callable[[float], None],
) -> None:
    with opened() as source:
        gate = ActionGate()
        gate.start_observing(ActivityReporter(source))
        gate.resume()
        deadline = time.monotonic() + 10
        while gate.state() != "enabled":
            assert time.monotonic() < deadline
            time.sleep(0.02)
        check = gate.admit()
        stall(LONG_STALL)
        replies: list[Blocked | None] = []
        checking = threading.Thread(target=lambda: replies.append(check()), daemon=True)
        start = time.monotonic()
        checking.start()
        gate.suspend()
        assert gate.state() == "suspended"
        checking.join(timeout=5)
        # The check, the suspension and the state share one wait.
        assert time.monotonic() - start < READ_TIMEOUT + 1
        assert replies == [Blocked("suspended", None)]
        assert "took over" in (gate.lost() or "")


# R-TAKEOVER-10
def test_missing_display_is_unavailable() -> None:
    result = XorgPhysicalInput.open(":framewisp-missing")
    assert isinstance(result, Unavailable)
    assert "Could not connect" in result.reason


# R-TAKEOVER-10
@pytest.mark.integration
def test_xwayland_is_unavailable(tmp_path: Path) -> None:
    probe = (
        "from framewisp.xorg_physical_input import XorgPhysicalInput\n"
        "from framewisp.physical_input import Unavailable\n"
        "result = XorgPhysicalInput.open()\n"
        "print(result.reason if isinstance(result, Unavailable) else 'observed')\n"
    )
    directory = tmp_path / "session"
    result = subprocess.run(
        [
            "framewisp",
            str(directory),
            "run",
            "--x11",
            "--",
            sys.executable,
            "-c",
            probe,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "Xwayland" in (directory / "app.log").read_text()
