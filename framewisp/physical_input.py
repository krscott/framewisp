"""Reduce physical input to the samples the takeover policy observes.

A desktop's input source reports device events; the tracker keeps only what
the policy needs: whether physical input occurred and whether a key, button or
touch is held. Keys, buttons and touches, positions and past input stay inside
the tracker and never appear in its samples, its repr or its errors.
"""

import math
from dataclasses import dataclass, field
from enum import Enum

# Motion counts as physical input once a device moves this many pixels within
# MOTION_WINDOW seconds, so sensor jitter and a nudged desk do not take over.
MOTION_DISTANCE = 5.0
MOTION_WINDOW = 0.25


class Control(Enum):
    KEY = "key"
    BUTTON = "button"
    TOUCH = "touch"


@dataclass(frozen=True)
class Axis:
    """A pointer axis: relative axes report motion in pixels, absolute axes a
    position between `minimum` and `maximum`."""

    absolute: bool
    minimum: float = 0.0
    maximum: float = 0.0


@dataclass(frozen=True)
class Device:
    # Injected devices replay software input, such as the portal's actions.
    injected: bool
    # The horizontal and vertical pointer axes, by valuator number.
    x: Axis | None = None
    y: Axis | None = None
    # Valuator numbers of the scroll axes.
    scroll: frozenset[int] = frozenset()


@dataclass(frozen=True)
class DeviceAdded:
    """A device appeared, or existed when observation started, holding `held`."""

    device_id: int
    device: Device
    held: frozenset[tuple[Control, int]] = field(default=frozenset(), repr=False)


@dataclass(frozen=True)
class DeviceChanged:
    """A device's axes changed; it still holds what it held."""

    device_id: int
    device: Device


@dataclass(frozen=True)
class DeviceRemoved:
    device_id: int


@dataclass(frozen=True)
class Pressed:
    """A key or button went down, or a touch began."""

    device_id: int
    control: Control
    code: int = field(repr=False)


@dataclass(frozen=True)
class Released:
    device_id: int
    control: Control
    code: int = field(repr=False)


@dataclass(frozen=True)
class TouchMoved:
    device_id: int
    touch: int = field(repr=False)


@dataclass(frozen=True)
class Moved:
    """Pointer valuators changed, by valuator number."""

    device_id: int
    values: dict[int, float] = field(repr=False)


@dataclass(frozen=True)
class ScreenResized:
    width: int
    height: int


DeviceEvent = (
    DeviceAdded
    | DeviceChanged
    | DeviceRemoved
    | Pressed
    | Released
    | TouchMoved
    | Moved
    | ScreenResized
)


@dataclass(frozen=True)
class InputSample:
    """One observation for `takeover.observe`, at a `time.monotonic()` time."""

    now: float
    active: bool
    held: bool


@dataclass(frozen=True)
class Unavailable:
    """Physical input cannot be observed, so its absence means nothing."""

    reason: str


class _Motion:
    __slots__ = ("since", "dx", "dy", "position")

    def __init__(self) -> None:
        self.since = -math.inf
        self.dx = 0.0
        self.dy = 0.0
        # Last position on each absolute axis, by valuator number.
        self.position: dict[int, float] = {}


class PhysicalInputTracker:
    """Classify device events as physical input and track held controls.

    An unknown device counts as physical, so a missed hotplug cannot hide
    input. Injected devices never count.
    """

    def __init__(self, width: int, height: int) -> None:
        self._size = (width, height)
        self._devices: dict[int, Device] = {}
        self._held: dict[int, set[tuple[Control, int]]] = {}
        self._motion: dict[int, _Motion] = {}

    def __repr__(self) -> str:
        return f"<PhysicalInputTracker held={self.held}>"

    @property
    def held(self) -> bool:
        return any(self._held.values())

    def apply(self, event: DeviceEvent, now: float) -> bool:
        """Apply an event at monotonic time `now`; return whether it is
        physical input."""
        if isinstance(event, ScreenResized):
            self._size = (event.width, event.height)
            return False
        if isinstance(event, DeviceAdded):
            self._devices[event.device_id] = event.device
            self._motion.pop(event.device_id, None)
            if event.device.injected:
                self._held.pop(event.device_id, None)
            else:
                self._held[event.device_id] = set(event.held)
            return False
        if isinstance(event, DeviceChanged):
            self._devices[event.device_id] = event.device
            self._motion.pop(event.device_id, None)
            return False
        if isinstance(event, DeviceRemoved):
            self._devices.pop(event.device_id, None)
            self._held.pop(event.device_id, None)
            self._motion.pop(event.device_id, None)
            return False
        device = self._devices.get(event.device_id)
        if device is not None and device.injected:
            return False
        if isinstance(event, Pressed):
            self._held.setdefault(event.device_id, set()).add(
                (event.control, event.code)
            )
            return True
        if isinstance(event, Released):
            self._held.get(event.device_id, set()).discard((event.control, event.code))
            return True
        if isinstance(event, TouchMoved):
            # A touch that began before observation is held until it ends.
            self._held.setdefault(event.device_id, set()).add(
                (Control.TOUCH, event.touch)
            )
            return True
        if device is None or event.values.keys() & device.scroll:
            return True
        return self._moved(event.device_id, device, event.values, now)

    def _moved(
        self, device_id: int, device: Device, values: dict[int, float], now: float
    ) -> bool:
        motion = self._motion.setdefault(device_id, _Motion())
        if now - motion.since > MOTION_WINDOW:
            motion.since, motion.dx, motion.dy = now, 0.0, 0.0
        for number, axis, size in (
            (0, device.x, self._size[0]),
            (1, device.y, self._size[1]),
        ):
            if axis is None or number not in values:
                continue
            value = values[number]
            if not axis.absolute:
                delta = value
            else:
                last = motion.position.get(number)
                motion.position[number] = value
                span = axis.maximum - axis.minimum
                if last is None:
                    continue
                # Without a range, count device units as pixels.
                delta = (value - last) * (size / span if span > 0 else 1.0)
            if number == 0:
                motion.dx += delta
            else:
                motion.dy += delta
        if math.hypot(motion.dx, motion.dy) < MOTION_DISTANCE:
            return False
        motion.since = -math.inf
        return True
