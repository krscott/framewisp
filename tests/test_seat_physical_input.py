"""Simulated devices only: no test reaches udev, /sys, /dev or an input device.

`Computer` stands in for udev and for all system calls on devices. Anything it
does not simulate fails, instead of reaching the computer's own devices.
"""

import errno
import os
import select
import stat
import struct
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from framewisp import seat_devices, seat_physical_input
from framewisp.physical_input import InputSample, Unavailable
from framewisp.seat_devices import SeatDevices
from framewisp.seat_physical_input import SeatPhysicalInput

SYN, KEY, REL, ABS = range(4)
KEY_A, BTN_LEFT, BTN_TOUCH = 30, 0x110, 0x14A
KEYBOARD, MOUSE, TOUCHPAD = "KEYBOARD", "MOUSE", "TOUCHPAD"
CLOCK_MONOTONIC = 1


def packet(*events: tuple[int, int, int]) -> bytes:
    """Encode events as the kernel does, ending with SYN_REPORT."""
    return b"".join(
        struct.pack("@llHHi", 0, 0, *event) for event in (*events, (SYN, 0, 0))
    )


@dataclass
class Clock:
    """A clock that only tests advance."""

    now: float = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds
        assert self.now < 110, "Reading never ends."


@dataclass
class UdevDevice:
    """What udev recorded or announced about an event device."""

    sys_path: str
    device_number: int
    device_node: str
    properties: dict[str, str]
    action: str | None = None
    is_initialized: bool = True

    @property
    def sys_name(self) -> str:
        return Path(self.sys_path).name


@dataclass
class Input:
    """An input device and what was done to it."""

    udev: UdevDevice
    down: set[int] = field(default_factory=set[int])
    # Minimum, maximum and position, by axis code.
    axes: dict[int, tuple[int, int, int]] = field(
        default_factory=dict[int, tuple[int, int, int]]
    )
    # The error that all calls on it return.
    error: int | None = None
    reads: int = 0
    ioctls: list[int] = field(default_factory=list[int])
    clock: int | None = None


class NotFound(Exception):
    """Stands in for udev.DeviceNotFoundError."""


class Computer:
    """Synthetic udev, /sys and /dev, with pipes for open devices' events."""

    # What the modules under test use of `os` and `fcntl`.
    O_RDONLY, O_NONBLOCK = os.O_RDONLY, os.O_NONBLOCK

    def __init__(self, sys: Path) -> None:
        self.sys = sys
        self.by_node: dict[str, Input] = {}
        # Open devices and the writing ends of their pipes.
        self.opened: dict[int, tuple[Input, int]] = {}
        self.denied = False
        self.fstat_error: OSError | None = None
        self.before_poll: Callable[[], None] = lambda: None
        self.before_read: Callable[[], None] = lambda: None
        self.before_open: Callable[[], None] = lambda: None
        self.after_open: Callable[[], None] = lambda: None
        self.announced: list[UdevDevice] = []
        self.overflowed = False
        self.monitor, self._announce = os.pipe()
        self._plugged = 0

    # Tests change the computer through these.

    def plug(
        self, event: int, tag: str = KEYBOARD, *, seat: str = "seat0", keys: int = 2
    ) -> Input:
        # The kernel never reuses the parent's number, only the event number.
        self._plugged += 1
        path = self.sys / f"input{self._plugged}" / f"event{event}"
        path.mkdir(parents=True)
        (path.parent / "capabilities").mkdir()
        (path.parent / "capabilities/key").write_text(f"{keys:x}\n")
        device = Input(
            UdevDevice(
                str(path),
                os.makedev(13, 64 + event),
                f"/dev/input/event{event}",
                {f"ID_INPUT_{tag}": "1", "ID_SEAT": seat},
            )
        )
        self.by_node[device.udev.device_node] = device
        self.announce(device, "add")
        return device

    def unplug(self, device: Input, *, announce: bool = True) -> None:
        path = Path(device.udev.sys_path)
        path.rmdir()
        device.error = errno.ENODEV
        del self.by_node[device.udev.device_node]
        if announce:
            self.announce(device, "remove")

    def reassign(self, device: Input, seat: str) -> None:
        device.udev.properties["ID_SEAT"] = seat
        self.announce(device, "change")

    def announce(self, device: Input, action: str) -> None:
        properties = dict(device.udev.properties)
        self.announced.append(
            replace(device.udev, action=action, properties=properties)
        )
        os.write(self._announce, b"\0")

    def send(self, device: Input, *events: tuple[int, int, int]) -> None:
        for kind, code, value in events:
            if kind == KEY:
                (device.down.add if value else device.down.discard)(code)
        for opened, events_in in self.opened.values():
            if opened is device:
                os.write(events_in, packet(*events))

    def descriptors(self, device: Input) -> int:
        return sum(opened is device for opened, _ in self.opened.values())

    def close_monitor(self) -> None:
        os.close(self.monitor)
        os.close(self._announce)

    # pyudev's interface.

    def fileno(self) -> int:
        return self.monitor

    def poll(self, timeout: float) -> UdevDevice | None:
        if self.overflowed:
            raise OSError(errno.ENOBUFS, "No buffer space available")
        self.before_poll()
        if not self.announced:
            return None
        os.read(self.monitor, 1)
        return self.announced.pop(0)

    def from_sys_path(self, context: object, path: str) -> UdevDevice:
        for device in self.by_node.values():
            if device.udev.sys_path == path:
                return replace(device.udev)
        raise NotFound(path)

    # System calls.

    def open(self, node: str, flags: int) -> int:
        assert flags == os.O_RDONLY | os.O_NONBLOCK
        self.before_open()
        if self.denied:
            raise PermissionError(errno.EACCES, "Permission denied")
        if node not in self.by_node:
            raise FileNotFoundError(errno.ENOENT, "No such file or directory")
        fd, events_in = os.pipe()
        os.set_blocking(fd, False)
        self.opened[fd] = self.by_node[node], events_in
        self.after_open()
        return fd

    def fstat(self, fd: int) -> SimpleNamespace:
        if self.fstat_error is not None:
            raise self.fstat_error
        device, _ = self.opened[fd]
        number = device.udev.device_number
        return SimpleNamespace(st_mode=stat.S_IFCHR | 0o660, st_rdev=number)

    def read(self, fd: int, size: int) -> bytes:
        assert size <= 64 * 1024
        self.before_read()
        device, _ = self.opened[fd]
        device.reads += 1
        if device.error is not None:
            raise OSError(device.error, "Simulated")
        return os.read(fd, size)

    def close(self, fd: int) -> None:
        _, events_in = self.opened.pop(fd)
        os.close(events_in)
        os.close(fd)

    def ioctl(self, fd: int, request: int, argument: bytes) -> bytes:
        device, _ = self.opened[fd]
        device.ioctls.append(request)
        if device.error is not None:
            raise OSError(device.error, "Simulated")
        if request == 0x400445A0:  # EVIOCSCLOCKID
            (device.clock,) = struct.unpack("@i", argument)
            return argument
        if request == 0x80604518:  # EVIOCGKEY(96)
            bits = sum(1 << code for code in device.down)
            return bits.to_bytes(96, "little")
        assert request in (0x80184540, 0x80184541), hex(request)  # EVIOCGABS
        if not device.axes:
            raise OSError(errno.EINVAL, "Invalid argument")
        low, high, position = device.axes.get(request - 0x80184540, (0, 0, 0))
        return struct.pack("@6i", position, low, high, 0, 0, 0)


@pytest.fixture
def computer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Computer]:
    computer = Computer(tmp_path)
    monkeypatch.setattr(seat_physical_input, "os", computer)
    monkeypatch.setattr(seat_physical_input, "fcntl", computer)
    udev = SimpleNamespace(Devices=computer, DeviceNotFoundError=NotFound)
    monkeypatch.setattr(seat_devices, "udev", udev)

    def find(seat: str) -> SeatDevices:
        return SeatDevices(seat, None, computer)

    monkeypatch.setattr(SeatDevices, "open", find)
    yield computer
    assert not computer.opened, "A device was left open."
    computer.close_monitor()


def start() -> SeatPhysicalInput:
    source = SeatPhysicalInput.open("seat0")
    assert isinstance(source, SeatPhysicalInput), source
    return source


def start_timed(computer: Computer, clock: Clock) -> SeatPhysicalInput:
    return SeatPhysicalInput(SeatDevices("seat0", None, computer), clock=clock)


def observe(source: SeatPhysicalInput) -> tuple[bool, bool]:
    """Return whether input occurred since the last call and whether it is held."""
    sample = source.read()
    assert isinstance(sample, InputSample), sample
    return sample.active, sample.held


def ready(source: SeatPhysicalInput) -> bool:
    poll = select.poll()
    poll.register(source.fileno(), select.POLLIN)
    return bool(poll.poll(0))


def test_observes_the_seats_devices(computer: Computer) -> None:
    # R-ACTIVITY-2
    keyboard, mouse = computer.plug(1), computer.plug(2, MOUSE)
    other = computer.plug(3, seat="seat1")
    with start() as source:
        assert observe(source) == (False, False)
        assert (keyboard.clock, mouse.clock) == (CLOCK_MONOTONIC, CLOCK_MONOTONIC)
        assert not ready(source)
        computer.send(keyboard, (KEY, KEY_A, 1))
        assert ready(source)
        assert observe(source) == (True, True)
        assert not ready(source)
        computer.send(keyboard, (KEY, KEY_A, 0))
        assert observe(source) == (True, False)
        computer.send(mouse, (REL, 0, 5))
        assert observe(source) == (True, False)
        assert computer.descriptors(other) == 0


def test_counts_keys_held_from_the_start(computer: Computer) -> None:
    # R-ACTIVITY-2
    keyboard = computer.plug(1)
    # The last code there is, too.
    keyboard.down = {KEY_A, 0x2FF}
    with start() as source:
        assert observe(source) == (False, True)
        # A grab hides these releases, so nothing becomes readable.
        keyboard.down = {0x2FF}
        assert not ready(source)
        assert observe(source) == (True, True)
        keyboard.down = set()
        assert observe(source) == (True, False)


def test_measures_absolute_motion_from_the_start(computer: Computer) -> None:
    # R-ACTIVITY-2: 10 device units are one unit of motion.
    touchpad = computer.plug(1, TOUCHPAD, keys=1 << BTN_TOUCH)
    touchpad.axes = {0: (100, 19300, 9000), 1: (0, 10800, 5000)}
    with start() as source:
        observe(source)
        computer.send(touchpad, (ABS, 0, 9040), (ABS, 1, 5000))
        assert observe(source) == (False, False)
        computer.send(touchpad, (ABS, 0, 9050))
        assert observe(source) == (True, False)


def test_ignores_axes_that_do_not_move_the_pointer(computer: Computer) -> None:
    # R-ACTIVITY-2
    keyboard = computer.plug(1)
    keyboard.axes = {0: (0, 100, 50)}
    with start() as source:
        observe(source)
        computer.send(keyboard, (ABS, 0, 100))
        assert observe(source) == (False, False)


def test_follows_devices_that_join_and_leave(computer: Computer) -> None:
    # R-ACTIVITY-6
    computer.plug(1)
    with start() as source:
        observe(source)
        assert not ready(source)
        mouse = computer.plug(2, MOUSE)
        mouse.down = {BTN_LEFT}
        assert ready(source)
        assert observe(source) == (False, True)
        computer.unplug(mouse)
        assert observe(source) == (False, False)
        assert computer.descriptors(mouse) == 0
        # Another device takes over the number.
        mouse = computer.plug(2, MOUSE)
        observe(source)
        computer.send(mouse, (KEY, BTN_LEFT, 1))
        assert observe(source) == (True, True)
        computer.reassign(mouse, "seat1")
        assert observe(source) == (False, False)
        assert computer.descriptors(mouse) == 0


def test_unplugging_is_not_a_failure_before_udev_announces_it(
    computer: Computer,
) -> None:
    # R-ACTIVITY-6
    computer.plug(1)
    mouse = computer.plug(2, MOUSE)
    with start() as source:
        observe(source)
        computer.send(mouse, (KEY, BTN_LEFT, 1))
        assert observe(source) == (True, True)
        computer.unplug(mouse, announce=False)
        assert observe(source) == (True, False)
        assert computer.descriptors(mouse) == 0
        assert not ready(source)
        assert observe(source) == (False, False)
        computer.announce(mouse, "remove")
        assert observe(source) == (False, False)


@pytest.mark.parametrize("error", [errno.ENODEV, errno.EIO])
def test_losing_a_device_that_is_still_there_is_unavailable(
    computer: Computer, error: int
) -> None:
    # R-ACTIVITY-3, R-ACTIVITY-4
    keyboard = computer.plug(1)
    computer.plug(2, MOUSE)
    source = start()
    observe(source)
    keyboard.error = error
    lost = source.read()
    assert isinstance(lost, Unavailable)
    assert "event1" not in lost.reason
    assert not computer.opened
    # It stays unavailable.
    keyboard.error = None
    assert source.read() == lost


def test_a_device_that_cannot_be_checked_is_not_unplugged(
    computer: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R-ACTIVITY-3
    keyboard = computer.plug(1)
    source = start()
    observe(source)
    keyboard.error = errno.ENODEV

    def unplugged(path: Path) -> bool:
        raise PermissionError

    monkeypatch.setattr(seat_physical_input, "unplugged", unplugged)
    assert isinstance(source.read(), Unavailable)


def test_a_device_that_fails_while_it_is_set_up_is_unavailable(
    computer: Computer,
) -> None:
    # R-ACTIVITY-3
    keyboard = computer.plug(1)
    keyboard.error = errno.EIO
    with start() as source:
        assert isinstance(source.read(), Unavailable)


def test_seat_without_devices_is_unavailable(computer: Computer) -> None:
    # R-ACTIVITY-3
    computer.plug(1, seat="seat1")
    assert isinstance(start().read(), Unavailable)


@pytest.mark.parametrize("announce", [True, False])
def test_unplugging_the_last_device_is_unavailable(
    computer: Computer, announce: bool
) -> None:
    # R-ACTIVITY-3
    keyboard = computer.plug(2)
    source = start()
    observe(source)
    computer.unplug(keyboard, announce=announce)
    assert isinstance(source.read(), Unavailable)
    # Only a new instance observes again.
    computer.plug(2)
    assert isinstance(source.read(), Unavailable)


def test_lost_track_of_the_seats_devices_is_unavailable(computer: Computer) -> None:
    # R-ACTIVITY-5
    computer.plug(1)
    source = start()
    observe(source)
    computer.overflowed = True
    assert isinstance(source.read(), Unavailable)
    assert not computer.opened


def test_never_uses_a_device_that_took_over_the_number(computer: Computer) -> None:
    # R-ACTIVITY-6
    computer.plug(1)
    with start() as source:
        observe(source)
        mouse = computer.plug(2, MOUSE)
        others: list[Input] = []

        def swap() -> None:
            computer.before_open = lambda: None
            computer.unplug(mouse)
            others.append(computer.plug(2, seat="seat1"))

        computer.before_open = swap
        assert observe(source) == (False, False)
        (other,) = others
        assert (other.reads, other.ioctls) == (0, [])
        assert computer.descriptors(other) == 0
        assert observe(source) == (False, False)
        assert (other.reads, other.ioctls) == (0, [])


def test_never_uses_a_device_that_left_the_seat(computer: Computer) -> None:
    # R-ACTIVITY-6
    computer.plug(1)
    with start() as source:
        observe(source)
        mouse = computer.plug(2, MOUSE)
        computer.after_open = lambda: computer.reassign(mouse, "seat1")
        assert observe(source) == (False, False)
        assert (mouse.reads, mouse.ioctls) == (0, [])
        assert computer.descriptors(mouse) == 0
        computer.after_open = lambda: None
        # It is used once it returns.
        computer.reassign(mouse, "seat0")
        observe(source)
        computer.send(mouse, (KEY, BTN_LEFT, 1))
        assert observe(source) == (True, True)


def test_a_device_can_leave_while_another_is_opened(computer: Computer) -> None:
    # R-ACTIVITY-6
    keyboard = computer.plug(1)
    with start() as source:
        observe(source)
        computer.plug(2, MOUSE)

        def leave() -> None:
            computer.reassign(keyboard, "seat1")
            computer.send(keyboard, (KEY, KEY_A, 1))

        computer.after_open = leave
        assert observe(source) == (False, False)
        assert computer.descriptors(keyboard) == 0


def test_ignores_a_device_unplugged_before_it_is_opened(computer: Computer) -> None:
    # R-ACTIVITY-6
    computer.plug(1)
    with start() as source:
        observe(source)
        mouse = computer.plug(2, MOUSE)
        computer.before_open = lambda: computer.unplug(mouse)
        assert observe(source) == (False, False)


def test_a_path_that_names_another_device_is_unavailable(computer: Computer) -> None:
    # R-ACTIVITY-6
    keyboard, other = computer.plug(1), computer.plug(2, seat="seat1")
    computer.by_node[keyboard.udev.device_node] = other
    computer.by_node["elsewhere"] = keyboard
    assert isinstance(start().read(), Unavailable)
    assert (other.reads, other.ioctls) == (0, [])


def test_a_device_that_cannot_be_opened_is_unavailable(computer: Computer) -> None:
    # R-ACTIVITY-3
    computer.plug(1)
    source = start()
    observe(source)
    computer.plug(2, MOUSE)
    computer.denied = True
    assert isinstance(source.read(), Unavailable)
    assert not computer.opened


@pytest.mark.parametrize("unplug", [False, True])
def test_a_device_that_cannot_be_identified_is_closed(
    computer: Computer, unplug: bool
) -> None:
    # R-ACTIVITY-3, R-ACTIVITY-6: only unplugging it is no failure.
    computer.plug(1)
    with start() as source:
        observe(source)
        mouse = computer.plug(2, MOUSE)
        computer.fstat_error = OSError(errno.EIO, "Simulated")
        if unplug:
            computer.after_open = lambda: computer.unplug(mouse)
            assert observe(source) == (False, False)
        else:
            assert isinstance(source.read(), Unavailable)
            assert not computer.opened
        assert computer.descriptors(mouse) == 0
        assert (mouse.reads, mouse.ioctls) == (0, [])


def test_endless_announcements_are_unavailable(computer: Computer) -> None:
    # R-ACTIVITY-3
    keyboard, clock = computer.plug(1), Clock()
    source = start_timed(computer, clock)
    observe(source)
    began = clock.now

    def announce() -> None:
        clock.advance(0.125)
        computer.announce(keyboard, "change")

    computer.before_poll = announce
    lost = source.read()
    assert isinstance(lost, Unavailable)
    assert clock.now - began == 1.125
    assert not computer.opened
    # It stays unavailable.
    computer.before_poll = lambda: None
    assert source.read() is lost


def test_devices_that_keep_being_replugged_are_unavailable(computer: Computer) -> None:
    # R-ACTIVITY-3: each batch of changes ends, but another follows.
    computer.plug(1)
    clock = Clock()
    source = start_timed(computer, clock)
    observe(source)
    began = clock.now
    mouse = computer.plug(2, MOUSE)

    def replug() -> None:
        nonlocal mouse
        clock.advance(0.125)
        computer.unplug(mouse)
        mouse = computer.plug(2, MOUSE)

    computer.after_open = replug
    lost = source.read()
    assert isinstance(lost, Unavailable)
    assert clock.now - began == 1.125
    assert not computer.opened
    computer.after_open = lambda: None
    assert source.read() is lost


def test_one_batch_of_slow_devices_is_unavailable(computer: Computer) -> None:
    # R-ACTIVITY-3
    clock = Clock()
    for event in range(1, 20):
        computer.plug(event)
    computer.after_open = lambda: clock.advance(0.125)
    source = start_timed(computer, clock)
    began = clock.now
    assert isinstance(source.read(), Unavailable)
    assert clock.now - began == 1.125
    assert not computer.opened


def test_following_and_reading_devices_share_1_second(computer: Computer) -> None:
    # R-ACTIVITY-3
    computer.plug(1)
    clock = Clock()
    with start_timed(computer, clock) as source:
        computer.after_open = lambda: clock.advance(0.5)
        computer.before_read = lambda: clock.advance(0.25)
        assert observe(source) == (False, False)
        # The limit applies to each read, not to all of them.
        computer.plug(2, MOUSE)
        assert observe(source) == (False, False)
        computer.plug(3, MOUSE)
        assert isinstance(source.read(), Unavailable)
        assert not computer.opened


@pytest.mark.parametrize("failing", ["fstat", "from_sys_path"])
def test_closes_devices_on_unexpected_errors(
    computer: Computer, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    computer.plug(1)

    def fail(*_: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(computer, failing, fail)
    source = start()
    with pytest.raises(RuntimeError):
        source.read()
    assert not computer.opened
    assert isinstance(source.read(), Unavailable)


def test_closed_source_is_unavailable(computer: Computer) -> None:
    computer.plug(1)
    source = start()
    observe(source)
    source.close()
    source.close()
    assert not computer.opened
    assert isinstance(source.read(), Unavailable)
