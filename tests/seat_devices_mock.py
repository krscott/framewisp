"""Input device discovery through the real libudev, with a synthetic /sys and udev.

`test_seat_devices.py` runs this file under umockdev, which redirects the
process away from the computer's own devices.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import gi
import pytest

from framewisp.physical_input import Unavailable
from framewisp.seat_devices import Change, Joined, Left, SeatDevice, SeatDevices

gi.require_version("UMockdev", "1.0")

from gi.repository import UMockdev  # type: ignore[attr-defined]  # noqa: E402

# PyGObject's stubs do not cover it.
MOCK = cast(Any, UMockdev)
# Freeing any testbed ends the redirection, even while a newer one is in use, so
# later tests would see the computer's own devices. Keep them all.
TESTBEDS: list[Any] = []

KEYBOARD = {"ID_INPUT": "1", "ID_INPUT_KEY": "1", "ID_INPUT_KEYBOARD": "1"}
TOUCHPAD = {"ID_INPUT": "1", "ID_INPUT_TOUCHPAD": "1"}
TYPING_KEYS = "fffffffffffffffe"
# BTN_SOUTH and BTN_EAST.
GAME_BUTTONS = "3000000000000 0 0 0 0"


def number(event: int) -> int:
    """The device number of /dev/input/eventN."""
    return 13 << 8 | 64 + event


def joined(event: int, *, pointer: bool = False, instance: int | None = None) -> Joined:
    parent = f"input{event if instance is None else instance}"
    path = Path("/sys/devices", parent, f"event{event}")
    return Joined(SeatDevice(number(event), f"/dev/input/event{event}", path, pointer))


@dataclass
class Seats:
    """The computer's synthetic input devices."""

    testbed: Any

    @property
    def listing(self) -> Path:
        return Path(self.testbed.get_root_dir(), "sys/class/input")

    def plug(
        self,
        event: int,
        properties: dict[str, str],
        *,
        keys: str | None = TYPING_KEYS,
        initialized: bool = True,
        instance: int | None = None,
    ) -> str:
        """Add an event device, with its parent, and announce both."""
        attributes = [] if keys is None else ["capabilities/key", keys]
        name = f"input{event if instance is None else instance}"
        parent = self.testbed.add_device("input", name, None, attributes, [])
        all_properties = {
            "DEVNAME": f"/dev/input/event{event}",
            "MAJOR": "13",
            "MINOR": str(64 + event),
            **properties,
        }
        if initialized:
            # udev's record of a device it has set up.
            data = Path(self.testbed.get_root_dir(), "run/udev/data")
            data.mkdir(parents=True, exist_ok=True)
            lines = ["I:1", *(f"E:{key}={value}" for key, value in properties.items())]
            (data / f"c13:{64 + event}").write_text("\n".join(lines) + "\n")
        return str(
            self.testbed.add_device(
                "input",
                f"event{event}",
                parent,
                ["dev", f"13:{64 + event}"],
                [part for item in all_properties.items() for part in item],
            )
        )

    def reassign(self, path: str, seat: str) -> None:
        self.testbed.set_property(path, "ID_SEAT", seat)
        self.testbed.uevent(path, "change")

    def unplug(self, path: str) -> None:
        self.testbed.uevent(path, "remove")
        self.testbed.remove_device(str(Path(path).parent))
        # Unlike the kernel, umockdev removes it along with the last device.
        self.listing.mkdir(exist_ok=True)


@pytest.fixture
def seats() -> Seats:
    testbed = MOCK.Testbed.new()
    TESTBEDS.append(testbed)
    assert MOCK.in_mock_environment(), "umockdev is not preloaded"
    seats = Seats(testbed)
    seats.listing.mkdir(parents=True)
    return seats


def never() -> bool:
    return False


def follow(seat: str = "seat0") -> SeatDevices:
    devices = SeatDevices.open(seat)
    assert isinstance(devices, SeatDevices), devices
    return devices


def changes(devices: SeatDevices) -> list[Change]:
    found = devices.read(never)
    assert isinstance(found, list), found
    return found


def test_lists_only_the_seats_devices(seats: Seats) -> None:
    # R-ACTIVITY-5
    seats.plug(1, KEYBOARD)
    seats.plug(2, {**KEYBOARD, "ID_SEAT": "seat0"})
    seats.plug(3, {**KEYBOARD, "ID_SEAT": "seat1"})
    seats.plug(4, {"ID_INPUT": "1", "ID_INPUT_JOYSTICK": "1"}, keys=GAME_BUTTONS)
    devices = follow()
    assert sorted(changes(devices), key=repr) == [joined(1), joined(2)]
    assert changes(devices) == []
    assert changes(follow("seat1")) == [joined(3)]
    assert changes(follow("seat2")) == []


def test_login_session_without_a_seat_is_unavailable(seats: Seats) -> None:
    # R-ACTIVITY-5
    seats.plug(1, KEYBOARD)
    assert isinstance(SeatDevices.open(""), Unavailable)


def test_devices_that_cannot_be_listed_are_unavailable(seats: Seats) -> None:
    # R-ACTIVITY-5
    seats.listing.rmdir()
    assert isinstance(SeatDevices.open("seat0"), Unavailable)


def test_device_that_udev_has_not_set_up_is_unavailable(seats: Seats) -> None:
    # R-ACTIVITY-5
    seats.plug(1, KEYBOARD)
    path = seats.plug(2, KEYBOARD, initialized=False)
    assert isinstance(follow().read(never), Unavailable)
    seats.unplug(path)
    assert changes(follow()) == [joined(1)]


def test_follows_plugging_and_unplugging(seats: Seats) -> None:
    # R-ACTIVITY-5
    devices = follow()
    path = seats.plug(1, KEYBOARD)
    assert changes(devices) == [joined(1)]
    seats.testbed.uevent(path, "add")
    seats.testbed.uevent(path, "change")
    assert changes(devices) == []
    seats.unplug(path)
    assert changes(devices) == [Left(number(1))]


def test_reports_which_devices_move_the_pointer(seats: Seats) -> None:
    # R-ACTIVITY-5
    seats.plug(1, TOUCHPAD, keys="400 10000 0 0 0 0")
    assert changes(follow()) == [joined(1, pointer=True)]


def test_never_reports_a_device_that_already_left(seats: Seats) -> None:
    # R-ACTIVITY-5
    path = seats.plug(1, KEYBOARD)
    devices = follow()
    seats.reassign(path, "seat1")
    assert changes(devices) == []


def test_reports_a_replugged_device_that_reuses_the_number(seats: Seats) -> None:
    # R-ACTIVITY-5
    path = seats.plug(1, KEYBOARD)
    devices = follow()
    assert changes(devices) == [joined(1)]
    seats.unplug(path)
    seats.plug(1, KEYBOARD, instance=7)
    assert changes(devices) == [Left(number(1)), joined(1, instance=7)]


def test_ignores_a_device_unplugged_before_it_was_inspected(seats: Seats) -> None:
    # R-ACTIVITY-5
    devices = follow()
    seats.unplug(seats.plug(1, KEYBOARD))
    assert changes(devices) == []


def test_follows_reassignment_between_seats(seats: Seats) -> None:
    # R-ACTIVITY-5
    path = seats.plug(1, KEYBOARD)
    first, second = follow(), follow("seat1")
    assert (changes(first), changes(second)) == ([joined(1)], [])
    seats.reassign(path, "seat1")
    assert (changes(first), changes(second)) == ([Left(number(1))], [joined(1)])
    seats.reassign(path, "seat0")
    assert (changes(first), changes(second)) == ([joined(1)], [Left(number(1))])


def test_rechecks_a_device_before_its_changes_are_read(seats: Seats) -> None:
    # R-ACTIVITY-6
    path = seats.plug(1, KEYBOARD)
    devices = follow()
    device = joined(1).device
    assert changes(devices) == [joined(1)]
    assert devices.recheck(device) == device
    seats.reassign(path, "seat1")
    assert devices.recheck(device) is None
    seats.reassign(path, "seat0")
    assert devices.recheck(device) == device
    seats.unplug(path)
    assert devices.recheck(device) is None
    # Another device with the same number and path in /dev.
    seats.plug(1, KEYBOARD, instance=7)
    assert devices.recheck(device) is None


def test_unsupported_touch_device_is_unavailable(seats: Seats) -> None:
    # R-ACTIVITY-5
    devices = follow()
    path = seats.plug(1, {**TOUCHPAD, "ID_SEAT": "seat1"}, keys="10000 0 0 0 0")
    assert changes(devices) == []
    seats.reassign(path, "seat0")
    lost = devices.read(never)
    assert isinstance(lost, Unavailable)
    assert "touch device" in lost.reason
    assert "event1" not in lost.reason
    seats.unplug(path)
    assert devices.read(never) == lost
    assert changes(follow()) == []


def test_failed_udev_event_is_unavailable(seats: Seats) -> None:
    # R-ACTIVITY-5
    path = seats.plug(1, KEYBOARD)
    devices = follow()
    assert changes(devices) == [joined(1)]
    # udev then announces only what the kernel said about the device.
    for tag in KEYBOARD:
        seats.testbed.set_property(path, tag, "")
    seats.testbed.set_property(path, "UDEV_WORKER_FAILED", "1")
    seats.testbed.uevent(path, "change")
    assert isinstance(devices.read(never), Unavailable)


def test_device_that_cannot_be_inspected_is_unavailable(seats: Seats) -> None:
    # R-ACTIVITY-5
    seats.plug(1, KEYBOARD, keys=None)
    assert isinstance(follow().read(never), Unavailable)


def test_unreadable_device_does_not_look_unplugged(seats: Seats) -> None:
    # R-ACTIVITY-5
    devices = follow()
    path = seats.plug(1, KEYBOARD)
    parent = Path(seats.testbed.get_root_dir() + path).parent
    parent.chmod(0)
    try:
        assert isinstance(devices.read(never), Unavailable)
    finally:
        parent.chmod(0o755)
