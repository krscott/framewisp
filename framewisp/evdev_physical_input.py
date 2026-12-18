"""Reduce Linux input devices' events to physical input samples.

The kernel reports each input device's events through an evdev character
device. This module does not find or open devices: its caller passes open ones
that belong to one seat, carry the user's own input and may be observed.

Failures never say which device failed, so that samples and reasons reveal
nothing about the seat's devices.
"""

import struct
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Protocol

from framewisp.physical_input import (
    TIME_WRAP,
    Axis,
    Device,
    DeviceAdded,
    DeviceRemoved,
    InputSample,
    Moved,
    PhysicalInputTracker,
    Pressable,
    Pressed,
    Released,
    Unavailable,
)

# struct input_event: seconds, microseconds, type, code and value.
_EVENT = struct.Struct("@llHHi")

# Event types and codes from linux/input-event-codes.h.
_EV_SYN, _EV_KEY, _EV_REL, _EV_ABS = range(4)
_SYN_REPORT = 0
_SYN_DROPPED = 3
_X, _Y = 0, 1  # The same for relative and absolute axes.
# REL_HWHEEL, REL_DIAL, REL_WHEEL and the high-resolution wheels.
_SCROLL = frozenset({0x06, 0x07, 0x08, 0x0B, 0x0C})
_ABS_MT_POSITION_X = 0x35
_BTN_TOUCH = 0x14A
# The BTN_TOOL codes say which tool is near or how many fingers touch. A pen
# left lying on its tablet would hold one forever.
_TOOLS = frozenset({*range(0x140, 0x149), 0x14D, 0x14E, 0x14F})

# Absolute axes are scaled as if each device covered a screen of this size,
# since the desktop's real layout is unknown here.
_SCREEN = (1920, 1080)


@dataclass(frozen=True)
class Capabilities:
    """The events a device can report."""

    # The codes of its keys and buttons.
    keys: frozenset[int] = frozenset()
    # Each absolute axis's maximum less its minimum, by axis code.
    spans: dict[int, float] = field(default_factory=dict[int, float])


class EvdevDevice(Protocol):
    """An open evdev device. Either method returns None if it fails."""

    def read(self) -> bytes | None:
        """Return queued `struct input_event` records, or b"" if none are left,
        without waiting."""
        ...

    def held(self) -> frozenset[int] | None:
        """Return the codes of the keys and buttons that are down (EVIOCGKEY).

        The kernel also discards the queued key events that led to this state.
        """
        ...


@dataclass(slots=True)
class _Observed:
    device: EvdevDevice = field(repr=False)
    description: Device
    # Pointer and scroll values since the last SYN_REPORT, by axis code.
    moved: defaultdict[int, float] = field(
        default_factory=lambda: defaultdict[int, float](float), repr=False
    )


class EvdevPhysicalInput:
    """Physical input on one seat's evdev devices, a `PhysicalInputSource`.

    Add the seat's devices before the first `read`, and add or remove a device
    when it is plugged in or unplugged. Once input may go unseen, `read` keeps
    returning `Unavailable`; make a new instance to observe again.
    """

    def __init__(self) -> None:
        self._tracker = PhysicalInputTracker(*_SCREEN)
        self._devices: dict[int, _Observed] = {}
        self._lost: Unavailable | None = None

    def add(
        self, device_id: int, device: EvdevDevice, capabilities: Capabilities
    ) -> None:
        """Observe a device under an id of the caller's choice.

        Keys and buttons it already holds count as held.
        """
        spans = capabilities.spans
        if _ABS_MT_POSITION_X in spans and _BTN_TOUCH not in capabilities.keys:
            self._lose("A touch device does not report when it is touched.")
            return
        description = Device(
            injected=False,
            x=Axis(spans.get(_X)),
            y=Axis(spans.get(_Y)),
            scroll=_SCROLL,
        )
        self._devices[device_id] = _Observed(device, description)
        self._sync(device_id)

    def remove(self, device_id: int) -> None:
        """Forget an unplugged device and what it holds.

        A device that fails before it is removed ends observation, because
        losing access to a device looks the same as unplugging it.
        """
        self._devices.pop(device_id, None)
        self._tracker.apply(DeviceRemoved(device_id))

    def read(self) -> InputSample | Unavailable:
        """Apply all input the devices have queued."""
        if not self._devices:
            self._lose("No input devices are observed.")
        active = False
        for device_id, observed in self._devices.items():
            while self._lost is None:
                data = observed.device.read()
                if data is None:
                    self._lose("An input device could not be read.")
                elif len(data) % _EVENT.size:
                    self._lose("An input device returned a partial event.")
                elif data:
                    active |= self._apply(device_id, data)
                else:
                    break
        if self._lost is not None:
            return self._lost
        return InputSample(time.monotonic(), active, self._tracker.held)

    def _lose(self, reason: str) -> None:
        if self._lost is None:
            self._lost = Unavailable(reason)

    def _sync(self, device_id: int) -> None:
        """Replace what is known of a device with what it holds now."""
        observed = self._devices[device_id]
        observed.moved.clear()
        held = observed.device.held()
        if held is None:
            self._lose("An input device's held keys could not be read.")
            return
        # Linux numbers keys, buttons and touch contact in one range of codes.
        keys = frozenset((Pressable.KEY, code) for code in held - _TOOLS)
        self._tracker.apply(DeviceAdded(device_id, observed.description, keys))

    def _apply(self, device_id: int, data: bytes) -> bool:
        """Apply a device's events; return whether any is physical input."""
        observed = self._devices[device_id]
        axes = (observed.description.x, observed.description.y)
        active = False
        for seconds, microseconds, kind, code, value in _EVENT.iter_unpack(data):
            if kind == _EV_SYN and code == _SYN_DROPPED:
                # The kernel dropped events because too many were queued. The
                # rest of `data` is older than the state read here.
                self._sync(device_id)
                return True
            if kind == _EV_SYN and code == _SYN_REPORT and observed.moved:
                when = (seconds * 1000 + microseconds // 1000) % TIME_WRAP
                moved = Moved(device_id, when, dict(observed.moved))
                observed.moved.clear()
                active |= self._tracker.apply(moved)
            elif kind == _EV_KEY and code not in _TOOLS:
                # Value 2 repeats a key that is already held.
                if value == 1:
                    active |= self._tracker.apply(
                        Pressed(device_id, Pressable.KEY, code)
                    )
                elif value == 0:
                    active |= self._tracker.apply(
                        Released(device_id, Pressable.KEY, code)
                    )
            elif kind == _EV_REL and code in _SCROLL:
                observed.moved[code] += value
            elif kind in (_EV_REL, _EV_ABS) and code in (_X, _Y):
                axis = axes[code]
                relative = axis is not None and axis.span is None
                if relative != (kind == _EV_REL):
                    # The tracker follows one kind of motion per axis, so the
                    # other kind counts at once.
                    active = True
                elif relative:
                    observed.moved[code] += value
                else:
                    observed.moved[code] = value
        return active
