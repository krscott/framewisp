"""A seat's reports for several clients, with simulated input and a fake clock."""

import socket
from collections.abc import Iterator
from select import select
from threading import Thread

import pytest

from framewisp.activity import Report, ReportSample
from framewisp.activity_transport import MAX_REPORTS, RemoteReports, answer
from framewisp.physical_input import InputSample, Unavailable
from framewisp.seat_reports import ClientReports, SeatReports
from framewisp.takeover import ActionGate


class SimulatedSeat:
    """A seat's physical input and the clock, both set by the test."""

    def __init__(self) -> None:
        self.now = 100.0
        self.active = False
        self.held = False
        self.lost: Unavailable | None = None
        self.reads = 0

    def clock(self) -> float:
        return self.now

    def read(self) -> InputSample | Unavailable:
        self.reads += 1
        active, self.active = self.active, False
        return self.lost or InputSample(self.now, active, self.held)

    def observe(self) -> SeatReports:
        return SeatReports(self, clock=self.clock)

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
    reports = seat.observe()
    seat.now = 101.0
    sample = reports.observe()
    assert isinstance(sample, ReportSample) and sample.quiet
    return reports


def connect(reports: SeatReports) -> ClientReports:
    client = reports.connect()
    assert isinstance(client, ClientReports)
    return client


def test_each_client_gets_every_report(
    seat: SimulatedSeat, reports: SeatReports
) -> None:
    # R-ACTIVITY-7
    eager, slow = connect(reports), connect(reports)
    seat.input(reports, 102)
    first = Report(102, held=False)
    assert eager.read() == ReportSample(102, (first,), quiet=False)
    seat.input(reports, 102.125)
    assert eager.read() == ReportSample(102.125, (), quiet=False)
    seat.now = 102.5
    second = Report(102.25, held=False)
    assert eager.read() == ReportSample(102.5, (second,), quiet=False)
    assert slow.read() == ReportSample(102.5, (first, second), quiet=False)
    # Reading samples the seat even if nothing else does.
    seat.now = 103.25
    assert slow.read() == ReportSample(103.25, (), quiet=True)


def test_new_client_gets_no_earlier_reports_or_finer_timing(
    seat: SimulatedSeat, reports: SeatReports
) -> None:
    # R-ACTIVITY-7
    earlier = connect(reports)
    seat.input(reports, 102)
    seat.input(reports, 102.125)
    # A report is due but nobody has read the seat since.
    seat.now = 102.3
    later = connect(reports)
    assert later.read() == ReportSample(102.3, (), quiet=False)
    # Input goes on the grid that began before the client connected.
    seat.input(reports, 102.4)
    seat.now = 102.5
    assert later.read() == ReportSample(102.5, (Report(102.5, False),), quiet=False)
    assert earlier.read() == ReportSample(
        102.5,
        (Report(102, False), Report(102.25, False), Report(102.5, False)),
        quiet=False,
    )


def test_reconnecting_does_not_reveal_when_input_occurred(seat: SimulatedSeat) -> None:
    # R-ACTIVITY-7
    samples: list[ReportSample | Unavailable] = []
    for offset in [0.0625, 0.1875]:
        # The seat was not observed before, so nothing is known about its input.
        seat.now = 200.0
        reports = seat.observe()
        client = connect(reports)
        seat.input(reports, 200 + offset)
        seat.now = 200.25
        samples.append(client.read())
        client.end("The client ended the connection.")
    assert samples == [ReportSample(200.25, (Report(200.25, False),), quiet=False)] * 2


def test_hold_spans_connections(seat: SimulatedSeat, reports: SeatReports) -> None:
    seat.input(reports, 102, held=True)
    client = connect(reports)
    # Refreshing a hold neither reports it again nor makes the seat quiet.
    for now in [102.25, 103, 110]:
        seat.now = now
        assert client.read() == ReportSample(now, (), quiet=False)
    # A release that no event announced shows in the next refresh.
    seat.now, seat.held = 110.125, False
    reports.observe()
    seat.now = 110.25
    assert client.read() == ReportSample(110.25, (Report(110.25, False),), quiet=False)
    seat.now = 111.25
    assert client.read() == ReportSample(111.25, (), quiet=True)


def test_key_held_when_observing_starts_is_not_quiet(seat: SimulatedSeat) -> None:
    seat.held = True
    client = connect(seat.observe())
    assert client.read() == ReportSample(100, (), quiet=False)
    seat.now = 102
    assert client.read() == ReportSample(102, (Report(100.25, True),), quiet=False)


def test_client_with_too_many_unread_reports_is_lost(
    seat: SimulatedSeat, reports: SeatReports
) -> None:
    # R-ACTIVITY-7
    slow, eager = connect(reports), connect(reports)
    seat.input(reports, 102)
    for i in range(1, MAX_REPORTS + 1):
        sample = eager.read()
        assert isinstance(sample, ReportSample) and len(sample.reports) == 1
        assert slow.lost is None
        seat.input(reports, 102 + i / 4 - 0.125)
        seat.now = 102 + i / 4
    reports.observe()
    assert slow.lost == Unavailable("The client did not ask for reports often enough.")
    assert slow.read() == slow.lost
    assert eager.read() == ReportSample(seat.now, (Report(seat.now, False),), False)


def test_losing_the_seat_ends_every_client(
    seat: SimulatedSeat, reports: SeatReports
) -> None:
    # R-TAKEOVER-10
    first, second = connect(reports), connect(reports)
    seat.input(reports, 102)
    lost = seat.lost = Unavailable("An input device could not be read.")
    assert first.read() == lost
    assert second.lost == lost
    # A source that recovers has missed input.
    seat.lost = None
    assert [second.read(), reports.observe(), reports.connect()] == [lost] * 3


def test_ended_client_no_longer_reads_the_seat(
    seat: SimulatedSeat, reports: SeatReports
) -> None:
    client, other = connect(reports), connect(reports)
    client.end("The client ended the connection.")
    reads = seat.reads
    assert client.read() == Unavailable("The client ended the connection.")
    assert seat.reads == reads
    seat.input(reports, 102)
    assert other.read() == ReportSample(102, (Report(102, False),), quiet=False)


@pytest.fixture
def remotes(
    seat: SimulatedSeat, reports: SeatReports
) -> Iterator[tuple[RemoteReports, RemoteReports]]:
    """Two attached sessions' ends of connections that one thread answers."""
    pairs = [socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET) for _ in "ab"]
    clients = {service: connect(reports) for _, service in pairs}

    def serve() -> None:
        while clients:
            for sock in select(list(clients), [], [])[0]:
                if answer(sock, clients[sock]) is not None:
                    sock.close()
                    del clients[sock]

    thread = Thread(target=serve)
    thread.start()
    first, second = (RemoteReports(sock, clock=seat.clock) for sock, _ in pairs)
    yield first, second
    first.close()
    second.close()
    thread.join()


def test_input_pauses_every_attached_session(
    seat: SimulatedSeat, remotes: tuple[RemoteReports, RemoteReports]
) -> None:
    # R-ACTIVITY-7
    gates = [ActionGate(seat.clock) for _ in remotes]
    for gate, remote in zip(gates, remotes):
        gate.start_observing(remote)
        gate.resume()
    seat.now = 102.0
    assert [gate.state() for gate in gates] == ["enabled"] * 2
    # The first session's request reads the input.
    seat.active = True
    assert [gate.state() for gate in gates] == ["paused"] * 2
    seat.lost = Unavailable("An input device could not be read.")
    assert [gate.state() for gate in gates] == ["suspended"] * 2
