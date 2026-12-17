"""Observe private X servers only, never the user's desktop."""

import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from framewisp.physical_input import (
    Control,
    DeviceAdded,
    DeviceEvent,
    DeviceRemoved,
    InputSample,
    Moved,
    PhysicalInputTracker,
    Pressed,
    Released,
    Unavailable,
)
from framewisp.xorg_physical_input import XorgPhysicalInput

# Xvfb's XTEST devices, after the core pointer and keyboard (2 and 3).
XTEST_POINTER = 4
XTEST_KEYBOARD = 5
A_KEY = 38


@pytest.fixture
def applied(monkeypatch: pytest.MonkeyPatch) -> list[DeviceEvent]:
    """Record the events the tracker classifies, so a test that expects no
    physical input can show that input arrived."""
    events: list[DeviceEvent] = []
    apply = PhysicalInputTracker.apply

    def record(self: PhysicalInputTracker, event: DeviceEvent, now: float) -> bool:
        events.append(event)
        return apply(self, event, now)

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


def opened() -> XorgPhysicalInput:
    source = XorgPhysicalInput.open()
    assert isinstance(source, XorgPhysicalInput), source
    return source


def idle(sample: InputSample | Unavailable) -> bool:
    return isinstance(sample, InputSample) and not sample.active and not sample.held


# R-TAKEOVER-5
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
    # The held key and button reached observation but did not count.
    assert added[XTEST_KEYBOARD].device.injected
    assert (Control.KEY, A_KEY) in added[XTEST_KEYBOARD].held
    assert added[XTEST_POINTER].held == {(Control.BUTTON, 1)}
    # Xvfb's own devices are physical.
    assert sum(not e.device.injected for e in added.values()) == 2
    input_events = [e for e in applied if not isinstance(e, DeviceAdded)]
    assert Pressed(XTEST_POINTER, Control.BUTTON, 4) in input_events
    assert Released(XTEST_KEYBOARD, Control.KEY, A_KEY) in input_events
    assert Released(XTEST_POINTER, Control.BUTTON, 1) in input_events
    moved = [e for e in input_events if isinstance(e, Moved)]
    assert moved and moved[0].device_id == XTEST_POINTER
    assert {0, 1} <= moved[0].values.keys()
    # Only the slave device's copy of each event is kept.
    assert {getattr(e, "device_id") for e in input_events} == {
        XTEST_POINTER,
        XTEST_KEYBOARD,
    }


# R-TAKEOVER-5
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


# R-TAKEOVER-6
def test_lost_server_makes_observation_unavailable(
    xvfb_server: subprocess.Popen[bytes],
) -> None:
    with opened() as source:
        assert idle(source.read())
        xvfb_server.terminate()
        xvfb_server.wait(timeout=5)
        assert isinstance(source.read(), Unavailable)
        assert isinstance(source.read(), Unavailable)


# R-TAKEOVER-6
def test_missing_display_is_unavailable(tmp_path: Path) -> None:
    result = XorgPhysicalInput.open(":framewisp-missing")
    assert isinstance(result, Unavailable)
    assert "Could not connect" in result.reason


# R-TAKEOVER-6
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
