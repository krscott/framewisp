"""Observe physical input on the Linux input devices of one seat.

This opens the devices that `seat_devices` finds and passes their events to
`evdev_physical_input`. Devices are opened only for reading and never grabbed,
so the desktop and other programs still receive all input.

Opening them needs access to the seat's devices in /dev, which users normally
lack. The caller must already know that it may observe the seat, and close the
source once it may not. Failures never say which device caused them.
"""

import errno
import fcntl
import os
import select
import stat
import struct
import time
from collections.abc import Callable

from framewisp.evdev_physical_input import (
    READ_TIMEOUT,
    TIMED_OUT,
    AbsoluteAxis,
    EvdevPhysicalInput,
)
from framewisp.physical_input import InputSample, Unavailable
from framewisp.seat_devices import Left, SeatDevice, SeatDevices, unplugged

_READ_SIZE = 64 * 1024
_ABS_X, _ABS_Y = 0, 1

# One bit for each code up to KEY_MAX, in C longs.
_KEY_BYTES = 0x300 // 8
_LONG = struct.Struct("@L")
# struct input_absinfo: value, minimum, maximum, fuzz, flat and resolution.
_ABSINFO = struct.Struct("@6i")
_CLOCK_ID = struct.Struct("@i")

# From linux/input.h, with most architectures' encoding of ioctl requests.
_WRITE, _READ = 1 << 30 | ord("E") << 8, 2 << 30 | ord("E") << 8
_EVIOCGKEY = _READ | _KEY_BYTES << 16 | 0x18
_EVIOCGABS = _READ | _ABSINFO.size << 16 | 0x40
_EVIOCSCLOCKID = _WRITE | _CLOCK_ID.size << 16 | 0xA0


def _absinfo(fd: int, code: int) -> bytes:
    """Return an absolute axis's position and range, or b"" without such axes."""
    try:
        return fcntl.ioctl(fd, _EVIOCGABS + code, bytes(_ABSINFO.size))
    except OSError as error:
        if error.errno == errno.EINVAL:
            return b""
        raise


class _Descriptor:
    """An open evdev descriptor, an `EvdevDevice`.

    Once any call fails, so do all later ones. It closes itself when it finds
    its device unplugged, as polling it would report it ready from then on.
    """

    def __init__(self, fd: int, device: SeatDevice) -> None:
        # None once closed.
        self._fd: int | None = fd
        self._device = device
        self._failed = False

    @classmethod
    def open(cls, device: SeatDevice) -> "_Descriptor | None":
        """Open a device by its path in /dev, or return None if that fails."""
        try:
            fd = os.open(device.node, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            return None
        confirmed = False
        try:
            status = os.fstat(fd)
            confirmed = stat.S_ISCHR(status.st_mode) and status.st_rdev == device.number
        except OSError:
            pass
        finally:
            if not confirmed:
                os.close(fd)
        return cls(fd, device) if confirmed else None

    @property
    def closed(self) -> bool:
        return self._fd is None

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def start(self, ready: select.epoll) -> None:
        """Use the monotonic clock for events, and watch for them with `ready`."""
        clock = _CLOCK_ID.pack(time.CLOCK_MONOTONIC)
        self._call(lambda fd: fcntl.ioctl(fd, _EVIOCSCLOCKID, clock))
        if self._fd is not None:
            # Closing it also ends the watch.
            ready.register(self._fd, select.EPOLLIN)

    def axis(self, code: int) -> AbsoluteAxis | None:
        """Return an absolute axis, or None if the device has none or on failure."""
        data = self._call(lambda fd: _absinfo(fd, code))
        if not data:
            return None
        position, low, high, *_ = _ABSINFO.unpack(data)
        return AbsoluteAxis(high - low, position)

    def read(self) -> bytes | None:
        return self._call(lambda fd: os.read(fd, _READ_SIZE))

    def held(self) -> frozenset[int] | None:
        data = self._call(lambda fd: fcntl.ioctl(fd, _EVIOCGKEY, bytes(_KEY_BYTES)))
        if data is None:
            return None
        bits = 8 * _LONG.size
        return frozenset(
            index * bits + bit
            for index, (word,) in enumerate(_LONG.iter_unpack(data))
            for bit in range(bits)
            if word >> bit & 1
        )

    def _call(self, call: Callable[[int], bytes]) -> bytes | None:
        """Return the call's result, b"" if there is none or the device was
        unplugged, or None on failure."""
        if self._failed:
            return None
        if self._fd is None:
            return b""
        try:
            return call(self._fd)
        except BlockingIOError:
            return b""
        except OSError as error:
            # Losing access to a device fails the same way as unplugging it.
            if error.errno == errno.ENODEV and self._unplugged():
                self.close()
                return b""
        self._failed = True
        return None

    def _unplugged(self) -> bool:
        try:
            return unplugged(self._device.path)
        except OSError:
            return False


class SeatPhysicalInput:
    """Physical input on one seat, a `PhysicalInputSource`.

    Call `read` at once, which opens the devices, and then whenever `fileno` is
    readable. While a sample says input is held, also call it about every 250 ms:
    another program's grab can hide a release, which makes nothing readable but
    which `read` then notices.

    Once input may go unseen, including when the seat has no devices left,
    `read` closes everything and keeps returning `Unavailable`. Open a new
    instance to observe again. While any input device is being plugged in or
    unplugged, observation can fail, so try again shortly. Use an instance from
    one thread at a time.
    """

    def __init__(
        self, seat: SeatDevices, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._clock = clock
        # Why observation ended, once it has. That also frees udev's monitor.
        self._seat: SeatDevices | Unavailable = seat
        self._input = EvdevPhysicalInput(clock=clock)
        self._descriptors: dict[int, _Descriptor] = {}
        # Readable when the seat's devices changed or any of them has events.
        self._ready = select.epoll()
        self._ready.register(seat, select.EPOLLIN)

    @classmethod
    def open(cls, seat: str) -> "SeatPhysicalInput | Unavailable":
        """Observe the devices of a seat, as logind names it."""
        devices = SeatDevices.open(seat)
        return devices if isinstance(devices, Unavailable) else cls(devices)

    def fileno(self) -> int:
        """Return a descriptor to poll, until `read` returns `Unavailable`."""
        return self._ready.fileno()

    def close(self) -> None:
        if not isinstance(self._seat, Unavailable):
            self._stop(Unavailable("Physical input is no longer observed."))

    def __enter__(self) -> "SeatPhysicalInput":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def read(self) -> InputSample | Unavailable:
        """Apply the seat's device changes, then all input its devices have queued.

        Both together may take READ_TIMEOUT seconds.
        """
        deadline = self._clock() + READ_TIMEOUT
        try:
            sample = self._follow(deadline) or self._input.read(deadline=deadline)
        except BaseException:
            # Changes to the seat's devices may be lost.
            self.close()
            raise
        if isinstance(sample, InputSample) and all(
            descriptor.closed for descriptor in self._descriptors.values()
        ):
            # udev has yet to announce that the last device was unplugged.
            sample = Unavailable("No input devices are observed.")
        if isinstance(sample, Unavailable):
            self._stop(sample)
        return sample

    def _stop(self, lost: Unavailable) -> None:
        self._seat = lost
        for descriptor in self._descriptors.values():
            descriptor.close()
        self._descriptors.clear()
        self._ready.close()

    def _follow(self, deadline: float) -> Unavailable | None:
        """Open and close devices as they join and leave the seat."""
        if isinstance(self._seat, Unavailable):
            return self._seat

        def expired() -> bool:
            return self._clock() > deadline

        # Opening devices takes a while, in which others can leave the seat.
        while changes := self._seat.read(expired):
            if isinstance(changes, Unavailable):
                return changes
            for change in changes:
                if expired():
                    return TIMED_OUT
                if isinstance(change, Left):
                    self._leave(change.number)
                    continue
                lost = self._join(self._seat, change.device)
                if lost is not None:
                    return lost
        return None

    def _join(self, seat: SeatDevices, device: SeatDevice) -> Unavailable | None:
        descriptor = _Descriptor.open(device)
        if descriptor is not None:
            self._descriptors[device.number] = descriptor
        # Until this confirms the device, the descriptor may be another seat's.
        current = seat.recheck(device)
        if current is None:
            self._leave(device.number)
            return None
        if isinstance(current, Unavailable):
            return current
        if descriptor is None:
            return Unavailable("An input device could not be opened.")
        descriptor.start(self._ready)
        x = descriptor.axis(_ABS_X) if current.pointer else None
        y = descriptor.axis(_ABS_Y) if current.pointer else None
        self._input.add(device.number, descriptor, x=x, y=y)
        return None

    def _leave(self, number: int) -> None:
        self._input.remove(number)
        descriptor = self._descriptors.pop(number, None)
        if descriptor is not None:
            descriptor.close()
