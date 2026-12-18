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
class FakeDevice:
    """Queued reads, then nothing; `None` is a failed read."""

    reads: list[bytes | None] = field(default_factory=list[bytes | None])
    down: frozenset[int] | None = frozenset()

    def read(self) -> bytes | None:
        return self.reads.pop(0) if self.reads else b""

    def held(self) -> frozenset[int] | None:
        return self.down


@pytest.fixture
def device() -> FakeDevice:
    return FakeDevice()


@pytest.fixture
def source(device: FakeDevice) -> EvdevPhysicalInput:
    source = EvdevPhysicalInput()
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
    source = EvdevPhysicalInput()
    source.add(1, device)
    assert observe(source) == (False, True)
    device.reads.append(packet((KEY, 30, 0)))
    assert observe(source) == (True, True)
    device.reads.append(packet((KEY, BTN_LEFT, 0)))
    assert observe(source) == (True, False)


def test_tools_near_a_tablet_are_not_input() -> None:
    device = FakeDevice(down=frozenset({BTN_TOOL_PEN}))
    source = EvdevPhysicalInput()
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
    source = EvdevPhysicalInput()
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
    source = EvdevPhysicalInput()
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
    device.reads.append(packet((SYN, DROPPED, 0)))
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
    unreadable = EvdevPhysicalInput()
    unreadable.add(1, device)
    assert isinstance(unreadable.read(), Unavailable)


def test_no_devices_make_input_unavailable(source: EvdevPhysicalInput) -> None:
    # R-ACTIVITY-3
    assert isinstance(EvdevPhysicalInput().read(), Unavailable)
    source.remove(1)
    assert isinstance(source.read(), Unavailable)


def test_samples_and_reasons_never_show_devices_keys_or_positions(
    capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    # R-ACTIVITY-4
    caplog.set_level(0)
    device = FakeDevice()
    source = EvdevPhysicalInput()
    source.add(7654, device, x=TABLET_X, y=TABLET_Y)
    device.reads.append(packet((KEY, 30, 1), (ABS, 0, 4321)))
    sample = source.read()
    assert isinstance(sample, InputSample)
    assert sample == InputSample(sample.now, active=True, held=True)
    device.reads.append(None)
    assert source.read() == Unavailable("An input device could not be read.")
    assert capfd.readouterr() == ("", "") and caplog.text == ""


def test_samples_become_activity_reports(
    source: EvdevPhysicalInput, device: FakeDevice
) -> None:
    reporter = ActivityReporter(source)
    sample = reporter.read()
    assert isinstance(sample, ReportSample)
    assert sample.reports == ()
    device.reads.append(packet((KEY, 30, 1)))
    sample = reporter.read()
    assert isinstance(sample, ReportSample)
    assert sample.reports == (Report(sample.now, held=True),)
    device.reads.append(None)
    assert isinstance(reporter.read(), Unavailable)
