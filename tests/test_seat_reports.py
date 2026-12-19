"""One client's reports of a seat, with simulated input and a fake clock."""

from collections.abc import Iterable

import pytest

from framewisp.activity import Report, ReportSample
from framewisp.activity_transport import MAX_REPORTS
from framewisp.physical_input import InputSample, Unavailable
from framewisp.seat_reports import SeatReports
from framewisp.takeover import ActionGate


class SimulatedSeat:
    """A seat's physical input and the clock, both set by the test."""

    def __init__(self) -> None:
        self.now = 100.0
        self.active = False
        self.held = False
        self.lost: Unavailable | None = None
        # Seconds that the first read takes to open the devices.
        self.opening = 0.0

    def clock(self) -> float:
        return self.now

    def read(self) -> InputSample | Unavailable:
        self.now, self.opening = self.now + self.opening, 0.0
        active, self.active = self.active, False
        return self.lost or InputSample(self.now, active, self.held)

    def connect(self) -> SeatReports:
        reports = SeatReports.start(self)
        assert isinstance(reports, SeatReports), reports
        return reports

    def input(self, reports: SeatReports, at: float, *, held: bool = False) -> None:
        """Simulate one input, which the service reads as it arrives."""
        self.now, self.active, self.held = at, True, held
        reports.observe()


@pytest.fixture
def seat() -> SimulatedSeat:
    return SimulatedSeat()


@pytest.fixture
def reports(seat: SimulatedSeat) -> SeatReports:
    """Reports of a seat that has been observed without input until it is quiet."""
    reports = seat.connect()
    seat.now = 101.0
    assert reports.read() == ReportSample(101, (), quiet=True)
    return reports


def test_client_gets_every_report_once(
    seat: SimulatedSeat, reports: SeatReports
) -> None:
    # R-ACTIVITY-7
    seat.input(reports, 102)
    seat.input(reports, 102.125)
    seat.input(reports, 102.375)
    seat.now = 102.5
    assert reports.read() == ReportSample(
        102.5,
        (Report(102, False), Report(102.25, False), Report(102.5, False)),
        quiet=False,
    )
    # Reading samples the seat even if nothing else does.
    seat.now, seat.active = 102.625, True
    assert reports.read() == ReportSample(102.625, (), quiet=False)
    seat.now = 102.75
    assert reports.read() == ReportSample(102.75, (Report(102.75, False),), quiet=False)
    seat.now = 103.75
    assert reports.read() == ReportSample(103.75, (), quiet=True)


@pytest.mark.parametrize(
    "inputs, state",
    [
        pytest.param([102], "enabled", id="one takeover"),
        pytest.param([102, 108, 114], "suspended", id="repeated takeovers"),
        pytest.param(range(102, 118), "suspended", id="sustained input"),
    ],
)
def test_unread_reports_tell_the_gate_how_input_went(
    seat: SimulatedSeat, reports: SeatReports, inputs: Iterable[float], state: str
) -> None:
    # R-ACTIVITY-7
    gate = ActionGate(seat.clock)
    gate.start_observing(reports)
    gate.resume()
    seat.now = 102
    assert gate.state() == "enabled"
    for at in inputs:
        seat.input(reports, at)
    # The pause after the latest input is over.
    seat.now = 125
    assert gate.state() == state


def test_reconnecting_does_not_reveal_when_input_occurred(seat: SimulatedSeat) -> None:
    # R-ACTIVITY-7
    samples: list[ReportSample | Unavailable] = []
    for offset in [0.0625, 0.1875]:
        # The seat was not observed before, so nothing is known about its input.
        seat.now = 200.0
        reports = seat.connect()
        seat.input(reports, 200 + offset)
        seat.now = 200.25
        samples.append(reports.read())
    assert samples == [ReportSample(200.25, (Report(200.25, False),), quiet=False)] * 2


def test_opening_devices_does_not_count_as_quiet(seat: SimulatedSeat) -> None:
    # R-ACTIVITY-7
    seat.opening = 0.875
    reports = seat.connect()
    # QUIET has passed since the connection began, but not since the first read.
    seat.input(reports, 101.0625)
    assert reports.read() == ReportSample(101.0625, (), quiet=False)
    seat.now = 101.125
    assert reports.read() == ReportSample(
        101.125, (Report(101.125, False),), quiet=False
    )


def test_input_in_the_first_read_is_reported_later(seat: SimulatedSeat) -> None:
    # R-ACTIVITY-7
    seat.active = True
    reports = seat.connect()
    assert reports.read() == ReportSample(100, (), quiet=False)
    seat.now = 100.25
    assert reports.read() == ReportSample(100.25, (Report(100.25, False),), quiet=False)


def test_hold_is_not_quiet(seat: SimulatedSeat, reports: SeatReports) -> None:
    seat.input(reports, 102, held=True)
    assert reports.read() == ReportSample(102, (Report(102, True),), quiet=False)
    # Refreshing a hold neither reports it again nor makes the seat quiet.
    for now in [102.25, 103, 110]:
        seat.now = now
        assert reports.read() == ReportSample(now, (), quiet=False)
    # A release that no event announced shows in the next refresh.
    seat.now, seat.held = 110.125, False
    assert reports.read() == ReportSample(110.125, (), quiet=False)
    seat.now = 110.25
    assert reports.read() == ReportSample(110.25, (Report(110.25, False),), quiet=False)
    seat.now = 111.25
    assert reports.read() == ReportSample(111.25, (), quiet=True)


def test_key_held_when_observing_starts_is_not_quiet(seat: SimulatedSeat) -> None:
    seat.held = True
    reports = seat.connect()
    assert reports.read() == ReportSample(100, (), quiet=False)
    seat.now = 102
    assert reports.read() == ReportSample(102, (Report(100.25, True),), quiet=False)


def test_release_of_key_held_when_observing_starts_is_not_reported_at_once(
    seat: SimulatedSeat,
) -> None:
    # R-ACTIVITY-7
    seat.held = True
    reports = seat.connect()
    # The client has asked for nothing when the release arrives.
    seat.input(reports, 104.0625)
    seat.now = 104.25
    assert reports.read() == ReportSample(
        104.25, (Report(100.25, True), Report(104.25, False)), quiet=False
    )


@pytest.mark.parametrize("unread", [MAX_REPORTS, MAX_REPORTS + 1, 3 * MAX_REPORTS])
def test_too_many_unread_reports_end_observation_at_the_next_request(
    seat: SimulatedSeat, reports: SeatReports, unread: int
) -> None:
    # R-ACTIVITY-7
    seat.input(reports, 102)
    for i in range(1, unread):
        seat.input(reports, 102 + i / 4 - 0.125)
        seat.now = 102 + i / 4
        # Nothing tells the service to close the connection as input arrives.
        assert isinstance(reports.observe(), ReportSample)
    if unread == MAX_REPORTS:
        every = tuple(Report(102 + i / 4, held=False) for i in range(MAX_REPORTS))
        assert reports.read() == ReportSample(seat.now, every, quiet=False)
    else:
        lost = Unavailable("The client did not ask for reports often enough.")
        assert [reports.read(), reports.read()] == [lost] * 2


def test_failed_first_read_is_returned(seat: SimulatedSeat) -> None:
    # R-TAKEOVER-10
    seat.lost = Unavailable("An input device could not be opened.")
    assert SeatReports.start(seat) == seat.lost


def test_losing_the_seat_ends_observation(
    seat: SimulatedSeat, reports: SeatReports
) -> None:
    # R-TAKEOVER-10
    seat.input(reports, 102)
    seat.lost = Unavailable("An input device could not be read.")
    # Unread reports must not hide the loss.
    assert [reports.observe(), reports.read()] == [seat.lost] * 2
