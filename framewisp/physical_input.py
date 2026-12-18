"""Reduce a desktop's device events to physical input samples.

A desktop reports device events; the tracker keeps only what activity reports
need: whether physical input occurred and whether a key, button or touch is
held. Keys, buttons and touches, positions and past input stay inside the
tracker and never appear in its samples or its repr. Samples are not activity
reports: an attached session learns of them only through the reports
`activity.record` coalesces from them.
"""

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

# Motion counts as physical input once a device moves this many pixels, or the
# units its source scales motion to, within MOTION_WINDOW milliseconds, so
# sensor jitter and a nudged desk do not take over.
MOTION_DISTANCE = 5.0
MOTION_WINDOW = 250
# Input times are milliseconds on a clock that wraps around at this value.
TIME_WRAP = 2**32


class Pressable(Enum):
    KEY = "key"
    BUTTON = "button"
    TOUCH = "touch"


@dataclass(frozen=True)
class Axis:
    """A pointer axis: relative axes report motion in pixels, absolute axes a
    position on a range `span` device units wide."""

    span: float | None = None


@dataclass(frozen=True)
class Device:
    # Injected devices replay software input, such as the portal's actions.
    injected: bool
    # The horizontal and vertical pointer axes.
    x: Axis | None = None
    y: Axis | None = None
    # Valuator numbers of the scroll axes.
    scroll: frozenset[int] = frozenset()


@dataclass(frozen=True)
class DeviceAdded:
    """A device appeared or changed, or existed when observing started, and
    holds `held`."""

    device_id: int
    device: Device
    held: frozenset[tuple[Pressable, int]] = field(default=frozenset(), repr=False)


@dataclass(frozen=True)
class DeviceRemoved:
    device_id: int


@dataclass(frozen=True)
class Pressed:
    """A key or button went down, or a touch began."""

    device_id: int
    pressable: Pressable
    code: int = field(repr=False)


@dataclass(frozen=True)
class Released:
    device_id: int
    pressable: Pressable
    code: int = field(repr=False)


@dataclass(frozen=True)
class TouchMoved:
    device_id: int
    touch: int = field(repr=False)


@dataclass(frozen=True)
class Moved:
    """Pointer valuators changed, by valuator number, at `time` milliseconds."""

    device_id: int
    time: int
    values: dict[int, float] = field(repr=False)


@dataclass(frozen=True)
class ScreenResized:
    width: int
    height: int


DeviceEvent = (
    DeviceAdded
    | DeviceRemoved
    | Pressed
    | Released
    | TouchMoved
    | Moved
    | ScreenResized
)


@dataclass(frozen=True)
class InputSample:
    """Physical input as of a `time.monotonic()` time: whether any occurred
    since the previous sample, and whether a key, button or touch is held.

    A held touch counts as a held button. `held` can change without `active`,
    for example when observing starts with input held or a device holding
    input goes away, so a sample is one input for `activity.record` when it is
    active or its `held` differs from the previous sample's. The first sample
    is compared with nothing held.
    """

    now: float
    active: bool
    held: bool


@dataclass(frozen=True)
class Unavailable:
    """Physical input cannot be observed, so its absence means nothing."""

    reason: str


class PhysicalInputSource(Protocol):
    """Physical input on a desktop, such as `XorgPhysicalInput`.

    `read` returns a sample taken during the call, covering all input since the
    previous call. Once input cannot be observed, it returns Unavailable from
    then on. It returns within a bounded time, as `ActionGate` calls it with its
    lock held, which delays the user's controls.
    """

    def read(self) -> InputSample | Unavailable: ...


@dataclass(slots=True)
class _Motion:
    # Start of the current motion window, or None before the next motion.
    since: int | None = None
    dx: float = 0.0
    dy: float = 0.0
    # Last position on each absolute axis, by valuator number.
    position: dict[int, float] = field(default_factory=dict[int, float])


class PhysicalInputTracker:
    """Classify device events as physical input and track held input.

    An unknown device counts as physical, so a missed hotplug cannot hide
    input. Injected devices never count.
    """

    def __init__(self, width: int, height: int) -> None:
        self._size = (width, height)
        self._devices: dict[int, Device] = {}
        self._held: dict[int, set[tuple[Pressable, int]]] = {}
        self._motion: dict[int, _Motion] = {}

    def __repr__(self) -> str:
        return f"<PhysicalInputTracker held={self.held}>"

    @property
    def held(self) -> bool:
        return any(self._held.values())

    def holds(self, device_id: int) -> bool:
        """Return whether one device holds a key, button or touch."""
        return bool(self._held.get(device_id))

    def set_held(self, device_id: int, held: frozenset[tuple[Pressable, int]]) -> bool:
        """Correct what a physical device holds; return whether it changed."""
        before = self._held.get(device_id, set())
        self._held[device_id] = set(held)
        return self._held[device_id] != before

    def apply(self, event: DeviceEvent) -> bool:
        """Apply an event; return whether it is physical input."""
        if isinstance(event, ScreenResized):
            self._size = (event.width, event.height)
            return False
        if isinstance(event, (DeviceAdded, DeviceRemoved)):
            self._devices.pop(event.device_id, None)
            self._held.pop(event.device_id, None)
            self._motion.pop(event.device_id, None)
            if isinstance(event, DeviceAdded):
                self._devices[event.device_id] = event.device
                if not event.device.injected:
                    self._held[event.device_id] = set(event.held)
            return False
        device = self._devices.get(event.device_id)
        if device is not None and device.injected:
            return False
        if isinstance(event, Pressed):
            self._held.setdefault(event.device_id, set()).add(
                (event.pressable, event.code)
            )
            return True
        if isinstance(event, Released):
            self._held.get(event.device_id, set()).discard(
                (event.pressable, event.code)
            )
            return True
        if isinstance(event, TouchMoved):
            # A touch that began before observing started is held until it ends.
            self._held.setdefault(event.device_id, set()).add(
                (Pressable.TOUCH, event.touch)
            )
            return True
        if device is None:
            return True
        # Scrolling counts at once, but its event may also move the pointer.
        moved = self._moved(event.device_id, device, event)
        return moved or bool(event.values.keys() & device.scroll)

    def _moved(self, device_id: int, device: Device, event: Moved) -> bool:
        motion = self._motion.setdefault(device_id, _Motion())
        delta = [0.0, 0.0]
        for number, axis, size in (
            (0, device.x, self._size[0]),
            (1, device.y, self._size[1]),
        ):
            if axis is None or number not in event.values:
                continue
            value = event.values[number]
            if axis.span is None:
                delta[number] = value
                continue
            last = motion.position.get(number)
            motion.position[number] = value
            if last is not None:
                # Without a range, count device units as pixels.
                scale = size / axis.span if axis.span > 0 else 1.0
                delta[number] = (value - last) * scale
        if delta == [0.0, 0.0]:
            # Other axes, such as pen pressure, do not start a motion window.
            return False
        if (
            motion.since is None
            or (event.time - motion.since) % TIME_WRAP > MOTION_WINDOW
        ):
            motion.since, motion.dx, motion.dy = event.time, 0.0, 0.0
        motion.dx += delta[0]
        motion.dy += delta[1]
        if math.hypot(motion.dx, motion.dy) < MOTION_DISTANCE:
            return False
        motion.since = None
        return True
