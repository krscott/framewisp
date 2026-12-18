"""Find the Linux input devices that carry the user's input at one seat (R-ACTIVITY-5).

udev assigns each device to a seat and records what kind of device it is. This
module follows both without opening a device. The caller must already know that
it may observe the seat.

Failures never say which device caused them, so that reasons reveal nothing
about the seat's devices.
"""

import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pyudev

from framewisp.physical_input import Unavailable

# pyudev has no type hints.
udev: Any = pyudev

# udev leaves ID_SEAT unset on the devices of the default seat.
_DEFAULT_SEAT = "seat0"


def _codes(*ranges: range) -> int:
    return sum(1 << code for codes in ranges for code in codes)


# Key and button codes from linux/input-event-codes.h: the KEY codes, and the
# joystick, gamepad and BTN_TRIGGER_HAPPY buttons.
_KEYS = _codes(range(1, 0x100), range(0x160, 0x220), range(0x230, 0x2C0))
_GAME_BUTTONS = _codes(range(0x120, 0x140), range(0x2C0, 0x2E8))
# BTN_TOOL_PEN to BTN_TOOL_AIRBRUSH, including the eraser.
_PENS = _codes(range(0x140, 0x145))
_BTN_TOUCH = 1 << 0x14A

# sysfs prints capabilities as hexadecimal C longs, highest first.
_LONG_BITS = 8 * struct.calcsize("l")

_WATCH_FAILED = Unavailable("The seat's input devices could not be followed.")
_WATCH_TIMED_OUT = Unavailable("Following the seat's input devices took too long.")
_INSPECT_FAILED = Unavailable("An input device could not be inspected.")
_TOUCH_UNSEEN = Unavailable(
    "The seat has a touch device that does not report when it is touched."
)

Kind = Literal["keys", "pointer", "unsupported touch"]


@dataclass(frozen=True)
class SeatDevice:
    """An input device to observe."""

    # Its device number, which another device can reuse once this one is gone.
    number: int
    # Its path in /dev.
    node: str
    # Its directory in /sys, which no later device reuses.
    path: Path
    # Whether its ABS_X and ABS_Y, if any, move the pointer.
    pointer: bool


@dataclass(frozen=True)
class Joined:
    """Start observing this device."""

    device: SeatDevice


@dataclass(frozen=True)
class Left:
    """Stop observing this device: it was unplugged, or is no longer the seat's."""

    number: int


Change = Joined | Left


def parse_keys(capability: str) -> int:
    """Return sysfs's `capabilities/key` with one bit set per key or button code."""
    keys = 0
    for word in capability.split():
        keys = keys << _LONG_BITS | int(word, 16)
    return keys


def classify(properties: Mapping[str, str], keys: int) -> Kind | None:
    """Return how to observe a device, or None if it carries no desktop input."""
    tags = {
        name.removeprefix("ID_INPUT_")
        for name, value in properties.items()
        if name.startswith("ID_INPUT_") and value == "1"
    }
    # udev also tags the buttons, rings and dials beside a tablet's surface as a
    # tablet. They declare neither a pen nor touch.
    pen = "TABLET" in tags and keys & (_PENS | _BTN_TOUCH)
    if pen or tags & {"TOUCHPAD", "TOUCHSCREEN"}:
        # Without BTN_TOUCH, a still finger or pen would look idle.
        return "pointer" if keys & _BTN_TOUCH else "unsupported touch"
    if tags & {"MOUSE", "POINTINGSTICK"}:
        return "pointer"
    if (
        "JOYSTICK" in tags
        and "TABLET" not in tags
        and (keys & _GAME_BUTTONS).bit_count() >= 2
        and (keys & _KEYS).bit_count() < 10
    ):
        # A game controller. udev also tags some keyboards and key remappers'
        # virtual devices as joysticks. libinput tells them apart the same way,
        # so desktops ignore the devices left out here. Its other rule, for 4
        # well-known keys, is also udev's, which then omits the joystick tag.
        return None
    return "keys" if tags & {"KEY", "KEYBOARD", "TABLET", "JOYSTICK"} else None


def unplugged(path: Path) -> bool:
    """Return whether the device with this directory in /sys was unplugged.

    Its directory is gone before its number is reused, reading it fails or udev
    announces its removal. Raises OSError if the directory cannot be checked.
    """
    try:
        path.stat()
    except FileNotFoundError:
        return True
    return False


def _uninspected(path: Path) -> Unavailable | None:
    """Return why a device is unknown, or None if it was unplugged."""
    return None if unplugged(path) else _INSPECT_FAILED


class SeatDevices:
    """Follows which input devices to observe at a seat.

    Open the devices that `read` reports, and call it again when `fileno` is
    readable. Once a device could be missed, `read` keeps returning
    `Unavailable`; open a new instance to observe again. A seat without devices
    is not a failure here, but the caller must not treat it as idle.

    udev's announcements only reach the host's network namespace. Elsewhere,
    changes go unseen without an error.
    """

    def __init__(self, seat: str, context: Any, monitor: Any) -> None:
        self._seat = seat
        self._context = context
        self._monitor = monitor
        self._devices: dict[int, SeatDevice] = {}
        self._changes: list[Change] = []
        self._lost: Unavailable | None = None

    @classmethod
    def open(cls, seat: str) -> "SeatDevices | Unavailable":
        """Follow the devices of a seat, as logind names it.

        While any input device is being plugged in or unplugged, this or the
        first `read` can return `Unavailable`, so try again shortly.
        """
        if not seat:
            return Unavailable("The login session has no seat.")
        try:
            context = udev.Context()
            # Watch before listing, so that no device is missed in between.
            monitor = udev.Monitor.from_netlink(context)
            monitor.filter_by("input")
            monitor.start()
            devices = cls(seat, context, monitor)
            # pyudev's own listing hides errors.
            for path in Path("/sys/class/input").iterdir():
                devices._apply(udev.Devices.from_name(context, "input", path.name))
        except (OSError, ValueError, udev.DeviceNotFoundError):
            return _WATCH_FAILED
        return devices

    def fileno(self) -> int:
        return int(self._monitor.fileno())

    def read(self, expired: Callable[[], bool]) -> list[Change] | Unavailable:
        """Return the changes since the last call in order, without waiting.

        The first call reports every device the seat has. Announcements can
        arrive as fast as they are read, so `expired` says when to give up,
        which makes the seat's devices unavailable.
        """
        try:
            while self._lost is None:
                if expired():
                    self._lost = _WATCH_TIMED_OUT
                    break
                # Raises if the kernel dropped events because too many were
                # queued. pyudev turns EINVAL into ValueError.
                device = self._monitor.poll(0)
                if device is None:
                    break
                self._apply(device)
        except (OSError, ValueError):
            self._lost = _WATCH_FAILED
        if self._lost is not None:
            return self._lost
        changes, self._changes = self._changes, []
        return changes

    def recheck(self, device: SeatDevice) -> SeatDevice | Unavailable | None:
        """Return what udev records about a reported device now, or None if it was
        unplugged or left the seat.

        Check each device after opening it. Until then, another device can take
        over its number and path in /dev, or it can move to another seat, before
        `read` reports that.
        """
        try:
            try:
                found = udev.Devices.from_sys_path(self._context, str(device.path))
            except udev.DeviceNotFoundError:
                return _uninspected(device.path)
            return self._inspect(found)
        except (OSError, ValueError):
            return _INSPECT_FAILED

    def _apply(self, device: Any) -> None:
        """Note a device that udev listed, or announced a change to."""
        # Others in the subsystem are the same devices' parents or older interfaces.
        if not device.sys_name.startswith("event"):
            return
        number = int(device.device_number)
        new = None if device.action == "remove" else self._inspect(device)
        if isinstance(new, Unavailable):
            self._lost = new
            return
        old = self._devices.pop(number, None)
        if new is not None:
            self._devices[number] = new
        if new == old:
            return
        if old is not None:
            if Joined(old) in self._changes:
                # The caller does not know it yet and must not open it now.
                self._changes.remove(Joined(old))
            else:
                self._changes.append(Left(number))
        if new is not None:
            self._changes.append(Joined(new))

    def _inspect(self, device: Any) -> SeatDevice | Unavailable | None:
        """Return a device to observe, or None if it is not one of the seat's."""
        properties: Mapping[str, str] = device.properties
        path = Path(device.sys_path)
        if not device.is_initialized or "UDEV_WORKER_FAILED" in properties:
            # udev may not know the device's seat or kind yet, or it failed to
            # record them. The desktop may be using the device even so.
            return _uninspected(path)
        if (properties.get("ID_SEAT") or _DEFAULT_SEAT) != self._seat:
            return None
        try:
            keys = parse_keys((path.parent / "capabilities/key").read_text())
        except (OSError, ValueError):
            return _uninspected(path)
        kind = classify(properties, keys)
        if kind == "unsupported touch":
            return _TOUCH_UNSEEN
        if kind is None:
            return None
        return SeatDevice(
            int(device.device_number),
            str(device.device_node),
            path,
            pointer=kind == "pointer",
        )
