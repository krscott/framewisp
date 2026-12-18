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
from collections.abc import Callable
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

# Seconds that one `read` may take in total. Callers hold up the user's controls
# meanwhile, but a brief stall must not end observation.
READ_TIMEOUT = 1.0
TIMED_OUT = Unavailable(f"Observing input devices took over {READ_TIMEOUT:g} s.")

# struct input_event: seconds, microseconds, type, code and value.
_EVENT = struct.Struct("@llHHi")

# Event types and codes from linux/input-event-codes.h.
_EV_SYN, _EV_KEY, _EV_REL, _EV_ABS = range(4)
_SYN_REPORT = 0
_SYN_DROPPED = 3
_X, _Y = 0, 1  # The same for relative and absolute axes.
# REL_HWHEEL, REL_DIAL, REL_WHEEL and the high-resolution wheels.
_SCROLL = frozenset({0x06, 0x07, 0x08, 0x0B, 0x0C})
# The BTN_TOOL codes say which tool is near or how many fingers touch. A pen
# left lying on its tablet would hold one forever.
_TOOLS = frozenset({*range(0x140, 0x149), 0x14D, 0x14E, 0x14F})

# Absolute axes are scaled as if each device covered a screen of this size,
# since the desktop's real layout is unknown here.
_SCREEN = (1920, 1080)
# Absolute motion reaches the tracker as relative motion, so every device looks
# the same to it.
_DEVICE = Device(injected=False, x=Axis(), y=Axis(), scroll=_SCROLL)


@dataclass(frozen=True)
class AbsoluteAxis:
    """A pointer axis that reports positions, as EVIOCGABS describes it."""

    # Its maximum less its minimum.
    span: float
    position: float = field(repr=False)


class EvdevDevice(Protocol):
    """An open evdev device.

    Neither method waits. Either returns None if it fails, which ends
    observation. Reading an unplugged device fails just as reading one the
    caller may no longer use. Once an implementation has confirmed that its
    device was unplugged, it returns b"" and no held keys until the device is
    removed.
    """

    def read(self) -> bytes | None:
        """Return up to 64 KiB of queued `struct input_event` records, or b"" if
        none are left.

        Time limits are only checked between calls.
        """
        ...

    def held(self) -> frozenset[int] | None:
        """Return the codes of the keys and buttons that are down (EVIOCGKEY).

        They include keys whose events another program's grab hides. The kernel
        also discards the queued key events that led to this state.
        """
        ...


@dataclass(slots=True)
class _Observed:
    device: EvdevDevice = field(repr=False)
    # The absolute pointer axes at their latest positions, by axis code.
    axes: dict[int, AbsoluteAxis]
    # Motion and scrolling since the last SYN_REPORT, by relative axis code.
    moved: defaultdict[int, float] = field(
        default_factory=lambda: defaultdict[int, float](float), repr=False
    )


class EvdevPhysicalInput:
    """Physical input on one seat's evdev devices, a `PhysicalInputSource`.

    Add the seat's devices before the first `read`, and add or remove a device
    when it is plugged in or unplugged. Once input may go unseen, `read` keeps
    returning `Unavailable`; make a new instance to observe again.

    While a sample says input is held, call `read` about every 250 ms even if no
    device has events: another program's grab can hide a release, which `read`
    then notices.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._tracker = PhysicalInputTracker(*_SCREEN)
        self._devices: dict[int, _Observed] = {}
        self._lost: Unavailable | None = None

    def add(
        self,
        device_id: int,
        device: EvdevDevice,
        *,
        x: AbsoluteAxis | None = None,
        y: AbsoluteAxis | None = None,
    ) -> None:
        """Observe a device under an id of the caller's choice.

        Keys and buttons it already holds count as held. `x` and `y` are ABS_X
        and ABS_Y if they move the pointer, unlike a joystick's or an
        accelerometer's. A touchscreen or touchpad must report BTN_TOUCH, or a
        still finger on it would look idle.
        """
        axes = {code: axis for code, axis in ((_X, x), (_Y, y)) if axis is not None}
        self._devices[device_id] = _Observed(device, axes)
        self._tracker.apply(DeviceAdded(device_id, _DEVICE))
        self._sync(device_id)

    def remove(self, device_id: int) -> None:
        """Forget an unplugged device and what it holds."""
        self._devices.pop(device_id, None)
        self._tracker.apply(DeviceRemoved(device_id))

    def read(self, *, deadline: float | None = None) -> InputSample | Unavailable:
        """Apply all input the devices have queued.

        A caller whose own work counts towards READ_TIMEOUT passes the `clock`
        time at which that ends.
        """
        if deadline is None:
            deadline = self._clock() + READ_TIMEOUT
        if not self._devices:
            self._lose("No input devices are observed.")
        active = False
        for device_id, observed in self._devices.items():
            while self._lost is None and self._clock() <= deadline:
                data = observed.device.read()
                if data is None:
                    self._lose("An input device could not be read.")
                elif len(data) % _EVENT.size:
                    self._lose("An input device returned a partial event.")
                elif data:
                    active |= self._apply(device_id, data)
                else:
                    # Only once no events are left, as reading the held keys
                    # discards them.
                    if self._tracker.holds(device_id):
                        active |= self._sync(device_id)
                    break
        now = self._clock()
        if self._lost is None and now > deadline:
            self._lost = TIMED_OUT
        if self._lost is not None:
            return self._lost
        return InputSample(now, active, self._tracker.held)

    def _lose(self, reason: str) -> None:
        if self._lost is None:
            self._lost = Unavailable(reason)

    def _sync(self, device_id: int) -> bool:
        """Correct what a device is known to hold; return whether it changed."""
        codes = self._devices[device_id].device.held()
        if codes is None:
            self._lose("An input device's held keys could not be read.")
            return False
        # Linux numbers keys, buttons and touch contact in one range of codes.
        held = frozenset((Pressable.KEY, code) for code in codes - _TOOLS)
        return self._tracker.set_held(device_id, held)

    def _apply(self, device_id: int, data: bytes) -> bool:
        """Apply a device's events; return whether any is physical input."""
        observed = self._devices[device_id]
        active = False
        for seconds, microseconds, kind, code, value in _EVENT.iter_unpack(data):
            if kind == _EV_SYN and code == _SYN_DROPPED:
                # The kernel dropped events because too many were queued. The
                # rest of `data` is older than the held keys read here.
                # Positions may be out of date until the next event, which
                # misjudges at most that one motion.
                observed.moved.clear()
                self._tracker.apply(DeviceAdded(device_id, _DEVICE))
                self._sync(device_id)
                return True
            if kind == _EV_SYN and code == _SYN_REPORT and observed.moved:
                when = (seconds * 1000 + microseconds // 1000) % TIME_WRAP
                moved = Moved(device_id, when, dict(observed.moved))
                observed.moved.clear()
                active |= self._tracker.apply(moved)
            elif kind == _EV_KEY and code not in _TOOLS:
                # Value 2 repeats a key that is already held. Some devices
                # report presses with other values than 1.
                if value == 0:
                    active |= self._tracker.apply(
                        Released(device_id, Pressable.KEY, code)
                    )
                elif value != 2:
                    active |= self._tracker.apply(
                        Pressed(device_id, Pressable.KEY, code)
                    )
            elif kind == _EV_REL and (code in _SCROLL or code in (_X, _Y)):
                observed.moved[code] += value
            elif kind == _EV_ABS and code in observed.axes:
                axis = observed.axes[code]
                # Without a range, count device units as they are.
                scale = _SCREEN[code] / axis.span if axis.span > 0 else 1.0
                observed.moved[code] += (value - axis.position) * scale
                observed.axes[code] = AbsoluteAxis(axis.span, value)
        return active
