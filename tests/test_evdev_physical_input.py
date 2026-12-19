"""Simulated events only: no test opens an input device.

Thresholds and event codes use the specified values, not the module's constants.
"""

import struct
from collections.abc import Iterable
from dataclasses import dataclass, field

import pytest

from framewisp.activity import ActivityReporter, Report, ReportSample
from framewisp.evdev_physical_input import AbsoluteAxis, EvdevPhysicalInput
from framewisp.physical_input import InputSample, Unavailable

SYN, KEY, REL, ABS, MSC = range(5)
REPORT, DROPPED = 0, 3
BTN_LEFT, BTN_TOOL_PEN, BTN_TOOL_FINGER, BTN_TOUCH = 0x110, 0x140, 0x145, 0x14A
# 10 device units are one unit on each axis.
TABLET_X, TABLET_Y = AbsoluteAxis(19200, 9000), AbsoluteAxis(10800, 9000)

Event = tuple[int, int, int]


def packet(*events: Event, ms: int = 0) -> bytes:
    """Encode events as the kernel does, ending with SYN_REPORT."""
    return b"".join(
        struct.pack("@llHHi", ms // 1000, ms % 1000 * 1000, *event)
        for event in (*events, (SYN, REPORT, 0))
    )


@dataclass
class Clock:
    """A clock that only tests advance."""

    now: float = 100.0

    def __call__(self) -> float:
        return self.now


@dataclass
class FakeDevice:
    """Queued reads, then nothing; `None` is a failed read.

    Reading a key event updates `down`. Tests change `down` themselves for
    events that are hidden or dropped.
    """

    reads: list[bytes | None] = field(default_factory=list[bytes | None])
    down: frozenset[int] | None = frozenset()
    # How many reads were queued at each call of `held`.
    checks: list[int] = field(default_factory=list[int])

    def read(self) -> bytes | None:
        data = self.reads.pop(0) if self.reads else b""
        if data is not None and len(data) % 24 == 0 and self.down is not None:
            for _, _, kind, code, value in struct.iter_unpack("@llHHi", data):
                if (kind, code) == (SYN, DROPPED):
                    break
                if kind == KEY:
                    self.down = self.down - {code} if value == 0 else self.down | {code}
        return data

    def held(self) -> frozenset[int] | None:
        self.checks.append(len(self.reads))
        return self.down


@dataclass
class SlowDevice(FakeDevice):
    """Takes time to read, and sends `flood` whenever nothing else is queued."""

    clock: Clock = field(default_factory=Clock)
    # How long each `read` and `held` takes.
    seconds: float = 0.0
    held_seconds: float = 0.0
    flood: bytes = b""

    def read(self) -> bytes | None:
        self.clock.now += self.seconds
        data = super().read()
        return self.flood if data == b"" else data

    def held(self) -> frozenset[int] | None:
        self.clock.now += self.held_seconds
        return super().held()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def device() -> FakeDevice:
    return FakeDevice()


@pytest.fixture
def source(device: FakeDevice, clock: Clock) -> EvdevPhysicalInput:
    source = EvdevPhysicalInput(clock=clock)
    source.add(1, device)
    return source


def observe(source: EvdevPhysicalInput) -> tuple[bool, bool]:
    """Return whether input occurred since the last call and whether it is held."""
    sample = source.read()
    assert isinstance(sample, InputSample), sample
    return sample.active, sample.held


def moves(
    source: EvdevPhysicalInput, device: FakeDevice, packets: Iterable[bytes]
) -> list[bool]:
    """Return whether each packet counts as input."""
    counted: list[bool] = []
    for data in packets:
        device.reads.append(data)
        counted.append(observe(source)[0])
    return counted


@pytest.mark.parametrize("code", [30, BTN_LEFT, BTN_TOUCH])
def test_presses_and_releases_count_and_hold(
    source: EvdevPhysicalInput, device: FakeDevice, code: int
) -> None:
    # R-ACTIVITY-2
    assert observe(source) == (False, False)
    device.reads.append(packet((MSC, 4, 7), (KEY, code, 1)))
    assert observe(source) == (True, True)
    # A repeat adds nothing to the hold.
    device.reads.append(packet((KEY, code, 2)))
    assert observe(source) == (False, True)
    device.reads.append(packet((KEY, code, 0)))
    assert observe(source) == (True, False)
    # A press and release between two samples still counts.
    device.reads += [packet((KEY, code, 1)), packet((KEY, code, 0))]
    assert observe(source) == (True, False)


def test_presses_with_unusual_values_hold(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    # R-ACTIVITY-2: the kernel passes on the value the device reported.
    device.reads.append(packet((KEY, 30, 3)))
    assert observe(source) == (True, True)


def test_holds_on_each_device_are_separate(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    other = FakeDevice()
    source.add(2, other)
    device.reads.append(packet((KEY, 42, 1)))
    other.reads.append(packet((KEY, 42, 1)))
    assert observe(source) == (True, True)
    other.reads.append(packet((KEY, 42, 0)))
    assert observe(source) == (True, True)
    source.remove(1)
    assert observe(source) == (False, False)


def test_input_held_before_observing_holds_until_released() -> None:
    # R-ACTIVITY-2
    device = FakeDevice(down=frozenset({30, BTN_LEFT}))
    source = EvdevPhysicalInput(clock=Clock())
    source.add(1, device)
    assert observe(source) == (False, True)
    device.reads.append(packet((KEY, 30, 0)))
    assert observe(source) == (True, True)
    device.reads.append(packet((KEY, BTN_LEFT, 0)))
    assert observe(source) == (True, False)


@pytest.mark.parametrize("code", [28, BTN_LEFT, BTN_TOUCH])
def test_the_next_read_notices_a_hidden_release(code: int) -> None:
    # R-ACTIVITY-2: a grab hides the release of a key held at startup.
    device, other = FakeDevice(down=frozenset({code})), FakeDevice()
    source = EvdevPhysicalInput(clock=Clock())
    source.add(1, device)
    source.add(2, other)
    assert observe(source) == (False, True)
    device.down = frozenset()
    assert observe(source) == (True, False)
    # Devices that hold nothing are not checked.
    assert observe(source) == (False, False)
    assert (len(device.checks), len(other.checks)) == (3, 1)


def test_a_hidden_release_leaves_other_holds(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    # R-ACTIVITY-2
    other = FakeDevice(down=frozenset({30, 42}))
    source.add(2, other)
    device.reads.append(packet((KEY, 30, 1)))
    assert observe(source) == (True, True)
    for down in ([42], [42, 31], [31], []):
        other.down = frozenset[int](down)
        assert observe(source) == (True, True)
        assert observe(source) == (False, True)
    device.down = frozenset()
    assert observe(source) == (True, False)


def test_queued_events_are_read_before_checking_holds(device: FakeDevice) -> None:
    # R-ACTIVITY-2: checking them would discard a queued press and release.
    device.down = frozenset({42})
    source = EvdevPhysicalInput(clock=Clock())
    source.add(1, device)
    device.reads += [packet((KEY, 30, 1)), packet((KEY, 30, 0))]
    assert observe(source) == (True, True)
    assert device.checks == [0, 0]


@pytest.mark.parametrize("released", [False, True])
def test_checking_holds_keeps_motion(
    source: EvdevPhysicalInput, device: FakeDevice, released: bool
) -> None:
    # R-ACTIVITY-2
    device.reads.append(packet((KEY, BTN_LEFT, 1)))
    assert observe(source) == (True, True)
    data = packet((REL, 0, 2), ms=1100)
    device.reads += [packet((REL, 0, 3), ms=1000), data[:24]]
    if released:
        device.down = frozenset()
    assert observe(source) == (released, not released)
    device.reads.append(data[24:])
    assert observe(source) == (True, not released)


def test_tools_near_a_tablet_are_not_input() -> None:
    device = FakeDevice(down=frozenset({BTN_TOOL_PEN}))
    source = EvdevPhysicalInput(clock=Clock())
    source.add(1, device, x=TABLET_X, y=TABLET_Y)
    device.reads.append(packet((KEY, BTN_TOOL_FINGER, 1)))
    assert observe(source) == (False, False)


@pytest.mark.parametrize("code", [6, 7, 8, 11, 12])
def test_scrolling_counts_at_once(
    source: EvdevPhysicalInput, device: FakeDevice, code: int
) -> None:
    # R-ACTIVITY-2
    assert moves(source, device, [packet((REL, code, -1))]) == [True]


def test_relative_motion_counts_after_5_units_within_250_ms(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    # R-ACTIVITY-2
    assert moves(
        source,
        device,
        [
            packet((REL, 0, 3), ms=1000),
            packet((REL, 1, 4), ms=1250),
            packet((REL, 0, 4), ms=2000),
            packet((REL, 0, 4), ms=2251),
        ],
    ) == [False, True, False, False]


def test_jitter_does_not_count(source: EvdevPhysicalInput, device: FakeDevice) -> None:
    # R-ACTIVITY-2
    jitter = [packet((REL, 0, (-1) ** n * 4), ms=10 * n) for n in range(50)]
    assert not any(moves(source, device, jitter))
    # Both axes of one packet move together: (0, 4) then (3, -4) is 3 units.
    assert moves(
        source,
        device,
        [packet((REL, 1, 4), ms=3000), packet((REL, 0, 3), (REL, 1, -4), ms=3010)],
    ) == [False, False]


def test_absolute_motion_is_scaled_to_the_device() -> None:
    # R-ACTIVITY-2
    device = FakeDevice()
    source = EvdevPhysicalInput(clock=Clock())
    source.add(1, device, x=TABLET_X, y=TABLET_Y)
    assert moves(
        source,
        device,
        [
            packet((ABS, 0, 9049), ms=1100),
            packet((ABS, 0, 9050), ms=1200),
            packet((ABS, 1, 8951), ms=2000),
            packet((ABS, 1, 8950), ms=2100),
            # Pen pressure is neither position nor a wheel.
            packet((ABS, 24, 500), ms=2200),
        ],
    ) == [False, True, False, True, False]


def test_a_device_can_report_both_kinds_of_motion() -> None:
    # R-ACTIVITY-2
    device = FakeDevice()
    source = EvdevPhysicalInput(clock=Clock())
    source.add(1, device, x=TABLET_X, y=TABLET_Y)
    assert moves(
        source, device, [packet((REL, 0, 4)), packet((ABS, 0, 9010), ms=10)]
    ) == [False, True]


def test_axes_that_do_not_move_the_pointer_are_not_input(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    assert moves(source, device, [packet((ABS, 0, 128)), packet((ABS, 0, 255))]) == [
        False,
        False,
    ]


def test_a_packet_split_between_reads_is_one_motion(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    data = packet((REL, 0, 3), (REL, 1, 4))
    device.reads += [data[:24], data[24:]]
    assert observe(source) == (True, False)


def test_dropped_input_counts_and_held_keys_are_read_again(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    # R-ACTIVITY-3
    device.reads.append(packet((KEY, 30, 1)))
    assert observe(source) == (True, True)
    # The release of 30 was dropped. The events read with SYN_DROPPED are older
    # than the keys read after it.
    device.down = frozenset()
    device.reads.append(packet((SYN, DROPPED, 0), (KEY, 31, 1)))
    assert observe(source) == (True, False)
    device.down = frozenset({32})
    device.reads.append(packet((SYN, DROPPED, 0), (KEY, 32, 0)))
    # Later events apply to the keys read again.
    device.reads.append(packet((KEY, 33, 1)))
    device.reads.append(packet((KEY, 33, 0)))
    assert observe(source) == (True, True)
    device.reads.append(packet((KEY, 32, 0)))
    assert observe(source) == (True, False)


def test_motion_before_dropped_input_is_forgotten(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    device.reads.append(packet((REL, 0, 4), (SYN, DROPPED, 0)))
    assert observe(source) == (True, False)
    assert moves(source, device, [packet((REL, 0, 4))]) == [False]
    # Nor does it offset later motion.
    device.reads.append(packet((SYN, DROPPED, 0)))
    assert observe(source) == (True, False)
    assert moves(source, device, [packet((REL, 0, -5))]) == [True]


def test_failures_make_input_unavailable_for_good(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    # R-ACTIVITY-3
    other = FakeDevice()
    source.add(2, other)
    device.reads += [packet((KEY, 30, 1)), None]
    lost = source.read()
    assert isinstance(lost, Unavailable)
    source.remove(1)
    source.add(3, FakeDevice())
    other.reads.append(packet((KEY, 30, 1)))
    assert source.read() is lost


def test_partial_events_make_input_unavailable(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    # R-ACTIVITY-3
    device.reads.append(packet((KEY, 30, 1))[:-1])
    assert isinstance(source.read(), Unavailable)


def test_unreadable_held_keys_make_input_unavailable(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    # R-ACTIVITY-3
    device.down = None
    device.reads.append(packet((SYN, DROPPED, 0)))
    assert isinstance(source.read(), Unavailable)
    unreadable = EvdevPhysicalInput(clock=Clock())
    unreadable.add(1, device)
    assert isinstance(unreadable.read(), Unavailable)


def test_held_keys_that_become_unreadable_make_input_unavailable(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    # R-ACTIVITY-3
    device.reads.append(packet((KEY, 30, 1)))
    assert observe(source) == (True, True)
    device.down = None
    assert isinstance(source.read(), Unavailable)


@pytest.mark.parametrize(
    "flood",
    [
        packet((MSC, 4, 7)),
        packet((KEY, 30, 1), (KEY, 30, 0)),
        packet((SYN, DROPPED, 0)),
    ],
)
def test_a_flood_of_events_makes_input_unavailable(
    source: EvdevPhysicalInput, clock: Clock, flood: bytes
) -> None:
    # R-ACTIVITY-3
    flooding = SlowDevice(clock=clock, seconds=0.125, flood=flood)
    source.add(2, flooding)
    start = clock.now
    lost = source.read()
    assert isinstance(lost, Unavailable)
    assert clock.now - start == 1.125
    # It stays unavailable without reading again.
    flooding.flood = b""
    assert source.read() is lost
    assert clock.now - start == 1.125


def test_reading_all_devices_takes_at_most_1_second(
    source: EvdevPhysicalInput, clock: Clock
) -> None:
    # R-ACTIVITY-3: no single device takes long.
    for device_id in range(2, 6):
        source.add(device_id, SlowDevice(clock=clock, seconds=0.25))
    assert observe(source) == (False, False)
    # The limit applies to each read, not to all of them.
    assert observe(source) == (False, False)
    source.add(6, SlowDevice(clock=clock, seconds=0.25))
    assert isinstance(source.read(), Unavailable)


def test_checking_holds_counts_towards_the_read_time(
    source: EvdevPhysicalInput, clock: Clock
) -> None:
    # R-ACTIVITY-3
    device = SlowDevice(down=frozenset({30}), clock=clock, seconds=1.0)
    source.add(2, device)
    assert observe(source) == (False, True)
    device.held_seconds = 0.125
    lost = source.read()
    assert isinstance(lost, Unavailable)
    device.seconds = device.held_seconds = 0.0
    assert source.read() is lost


def test_no_devices_make_input_unavailable(source: EvdevPhysicalInput) -> None:
    # R-ACTIVITY-3
    assert isinstance(EvdevPhysicalInput(clock=Clock()).read(), Unavailable)
    source.remove(1)
    assert isinstance(source.read(), Unavailable)


def test_samples_and_reasons_never_show_devices_keys_or_positions(
    capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    # R-ACTIVITY-4
    caplog.set_level(0)
    device = FakeDevice()
    source = EvdevPhysicalInput(clock=Clock())
    source.add(7654, device, x=TABLET_X, y=TABLET_Y)
    device.reads.append(packet((KEY, 30, 1), (ABS, 0, 4321)))
    sample = source.read()
    assert isinstance(sample, InputSample)
    assert sample == InputSample(sample.now, active=True, held=True)
    device.reads.append(None)
    assert source.read() == Unavailable("An input device could not be read.")
    assert capfd.readouterr() == ("", "") and caplog.text == ""


def test_samples_become_activity_reports(
    source: EvdevPhysicalInput, clock: Clock
) -> None:
    # A report is never earlier than its input.
    device = SlowDevice(clock=clock, seconds=0.125)
    source.add(2, device)
    reporter = ActivityReporter(source)
    sample = reporter.read()
    assert isinstance(sample, ReportSample)
    assert sample.reports == ()
    device.reads.append(packet((KEY, 30, 1)))
    sample = reporter.read()
    assert isinstance(sample, ReportSample)
    assert sample.reports == (Report(clock.now, held=True),)
    device.reads.append(None)
    assert isinstance(reporter.read(), Unavailable)
