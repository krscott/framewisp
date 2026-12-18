"""No test looks at the computer's own devices: umockdev replaces /sys and udev."""

import errno
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from framewisp.physical_input import Unavailable
from framewisp.seat_devices import Kind, SeatDevices, classify, parse_keys

KEY_Q, KEY_LEFT, KEY_HOMEPAGE = 16, 105, 172
BTN_0, BTN_LEFT, BTN_RIGHT, BTN_SOUTH = 0x100, 0x110, 0x111, 0x130
BTN_TOOL_PEN, BTN_TOUCH, BTN_STYLUS = 0x140, 0x14A, 0x14B


@pytest.mark.parametrize(
    ("tags", "keys", "kind"),
    [
        ("KEY KEYBOARD", [KEY_Q], "keys"),
        # A power or media button.
        ("KEY", [KEY_HOMEPAGE], "keys"),
        ("MOUSE", [BTN_LEFT], "pointer"),
        ("MOUSE POINTINGSTICK", [BTN_LEFT], "pointer"),
        ("TOUCHPAD", [BTN_LEFT, BTN_TOUCH], "pointer"),
        ("TOUCHSCREEN", [BTN_TOUCH], "pointer"),
        ("TABLET", [BTN_TOOL_PEN, BTN_TOUCH], "pointer"),
        ("TOUCHPAD", [BTN_LEFT], "unsupported touch"),
        ("TOUCHSCREEN", [], "unsupported touch"),
        ("TABLET", [BTN_TOOL_PEN, BTN_STYLUS], "unsupported touch"),
        ("KEY KEYBOARD TOUCHPAD", [KEY_Q], "unsupported touch"),
        # Buttons or a ring beside a tablet's surface, which udev may not tag as a pad.
        ("TABLET TABLET_PAD", [BTN_0], "keys"),
        ("TABLET", [BTN_0, BTN_STYLUS], "keys"),
        # Game controllers, the second with media keys.
        ("JOYSTICK", [BTN_SOUTH], None),
        ("JOYSTICK KEY", [BTN_SOUTH, KEY_HOMEPAGE], None),
        # Key remappers' virtual devices.
        ("JOYSTICK KEY KEYBOARD", [BTN_SOUTH, KEY_Q], "keys"),
        ("JOYSTICK KEY", [BTN_SOUTH, KEY_LEFT], "keys"),
        ("JOYSTICK", [BTN_SOUTH, BTN_RIGHT], "keys"),
        ("JOYSTICK MOUSE", [BTN_SOUTH, BTN_LEFT], "pointer"),
        # A motion sensor, a laptop lid and the PC speaker.
        ("ACCELEROMETER", [], None),
        ("SWITCH", [], None),
        ("", [], None),
    ],
)
def test_classifies_devices(tags: str, keys: list[int], kind: Kind | None) -> None:
    # R-ACTIVITY-5
    properties = {"ID_INPUT": "1", **{f"ID_INPUT_{tag}": "1" for tag in tags.split()}}
    assert classify(properties, sum(1 << key for key in keys)) == kind


def test_ignores_a_cleared_tag() -> None:
    assert classify({"ID_INPUT_KEYBOARD": "0", "ID_INPUT_KEY": ""}, 0) is None


def test_parses_capabilities() -> None:
    assert parse_keys("0\n") == 0
    # The kernel omits leading zeros and empty leading words.
    assert parse_keys("400 0 10000 0 0 0 2\n") == (
        1 << 6 * 64 + 10 | 1 << 4 * 64 + 16 | 1 << 1
    )


class OverflowedMonitor:
    """A monitor whose queue the kernel overflowed once."""

    def __init__(self) -> None:
        self.errors = [OSError(errno.ENOBUFS, "No buffer space available")]

    def poll(self, timeout: float) -> None:
        if self.errors:
            raise self.errors.pop()


def test_lost_changes_stay_unavailable() -> None:
    # R-ACTIVITY-5
    devices = SeatDevices("seat0", OverflowedMonitor())
    lost = devices.read()
    assert isinstance(lost, Unavailable)
    assert devices.read() == lost


def test_login_session_without_a_seat_is_unavailable() -> None:
    # R-ACTIVITY-5
    assert isinstance(SeatDevices.open(""), Unavailable)


def test_follows_synthetic_devices() -> None:
    # R-ACTIVITY-5
    wrapper = shutil.which("umockdev-wrapper")
    assert wrapper, "Install umockdev to run this test."
    path = Path(__file__).with_name("seat_devices_mock.py")
    command = [wrapper, sys.executable, "-m", "pytest", "-p", "no:cacheprovider"]
    result = subprocess.run(
        [*command, str(path)], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stdout + result.stderr
