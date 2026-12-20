import socket
import struct
import time
from collections.abc import Callable, Iterator
from math import inf, nan
from select import select
from threading import Thread

import pytest

from framewisp import activity_transport
from framewisp.activity import ActivityReporter, Report, ReportSample, ReportSource
from framewisp.activity_transport import MAX_REPORTS, RemoteReports, answer
from framewisp.physical_input import InputSample, Unavailable
from framewisp.takeover import ActionGate

REQUEST = b"\x01"
INVALID = Unavailable("The activity service gave an invalid answer.")

Pair = tuple[socket.socket, socket.socket]
Serve = Callable[[ReportSource], RemoteReports]


def encode(now: float, *reports: tuple[float, int], quiet: int = 0) -> bytes:
    return struct.pack("=dB", now, quiet) + b"".join(
        struct.pack("=dB", at, held) for at, held in reports
    )


class SimulatedInput:
    """A physical input source whose state the test sets."""

    def __init__(self) -> None:
        self.active = False
        self.held = False
        self.lost: Unavailable | None = None

    def read(self) -> InputSample | Unavailable:
        active, self.active = self.active, False
        return self.lost or InputSample(time.monotonic(), active, self.held)


class Samples:
    """A report source that returns the given samples in turn."""

    def __init__(self, *samples: ReportSample | Unavailable) -> None:
        self._samples = iter(samples)

    def read(self) -> ReportSample | Unavailable:
        return next(self._samples)


class Clock:
    """Return the given times in turn, then keep returning the last."""

    def __init__(self, *times: float) -> None:
        self._times = list(times)

    def __call__(self) -> float:
        return self._times.pop(0) if len(self._times) > 1 else self._times[0]


@pytest.fixture
def pair() -> Iterator[Pair]:
    client, service = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with client, service:
        yield client, service


@pytest.fixture
def serve(pair: Pair) -> Iterator[Serve]:
    """Answer the client in a thread until the connection must close."""
    client, service = pair
    threads: list[Thread] = []

    def start(source: ReportSource) -> RemoteReports:
        def run() -> None:
            with service:
                while answer(service, source) is None:
                    select([service], [], [])

        threads.append(Thread(target=run))
        threads[-1].start()
        return RemoteReports(client)

    yield start
    client.close()
    for thread in threads:
        thread.join()


def test_each_read_takes_a_fresh_sample(serve: Serve) -> None:
    physical = SimulatedInput()
    reports = serve(ActivityReporter(physical))
    before = time.monotonic()
    sample = reports.read()
    assert isinstance(sample, ReportSample)
    assert before <= sample.now <= time.monotonic()
    assert sample.quiet and not sample.reports

    physical.active = physical.held = True
    later = reports.read()
    assert isinstance(later, ReportSample)
    (report,) = later.reports
    assert report.held and not later.quiet
    assert sample.now < report.at <= later.now


def test_losing_the_service_blocks_actions(serve: Serve) -> None:
    # R-TAKEOVER-10
    physical = SimulatedInput()
    gate = ActionGate()
    gate.start_observing(serve(ActivityReporter(physical)))
    gate.resume()
    assert gate.state() == "resuming"
    physical.lost = Unavailable("An input device could not be read.")
    assert gate.state() == "suspended"
    # The service does not say why.
    assert gate.lost() == "The activity service ended the connection."


def test_reads_every_report_since_the_previous_sample(pair: Pair) -> None:
    client, service = pair
    reports = RemoteReports(client, clock=lambda: 100.0)
    most = tuple((i / 4, i % 2) for i in range(MAX_REPORTS))
    service.send(encode(100, *most))
    service.send(encode(100))
    assert reports.read() == ReportSample(
        100, tuple(Report(at, bool(held)) for at, held in most), quiet=False
    )
    assert reports.read() == ReportSample(100, (), quiet=False)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(REQUEST, id="short"),
        pytest.param(encode(100)[:-1], id="truncated sample"),
        pytest.param(encode(100, (99, 0))[:-1], id="truncated report"),
        pytest.param(encode(100, *[(99, 0)] * (MAX_REPORTS + 1)), id="too long"),
        pytest.param(encode(99.9), id="before the request"),
        pytest.param(encode(100.1), id="in the future"),
        pytest.param(encode(nan), id="no time"),
        pytest.param(encode(100, (nan, 0)), id="no report time"),
        pytest.param(encode(100, (-inf, 0)), id="infinite report time"),
        pytest.param(encode(100, (100.1, 0)), id="report after the sample"),
        pytest.param(encode(100, (99, 0), (98, 0)), id="unordered reports"),
        pytest.param(encode(100, (90, 2)), id="held"),
        pytest.param(encode(100, quiet=2), id="quiet"),
        pytest.param(encode(100, (99.1, 0), quiet=1), id="quiet after a report"),
        pytest.param(encode(100, (90, 1), quiet=1), id="quiet while held"),
    ],
)
def test_invalid_answer_ends_observation(pair: Pair, data: bytes) -> None:
    # R-TAKEOVER-10
    client, service = pair
    reports = RemoteReports(client, clock=lambda: 100.0)
    service.send(data)
    service.send(encode(100, quiet=1))
    assert reports.read() == INVALID
    assert reports.read() == INVALID
    assert client.fileno() == -1


def test_answers_must_agree_with_earlier_ones(pair: Pair) -> None:
    client, service = pair
    held = RemoteReports(client, clock=lambda: 100.0)
    service.send(encode(100, (90, 1)))
    service.send(encode(100, quiet=1))
    assert isinstance(held.read(), ReportSample)
    assert held.read() == INVALID


@pytest.mark.parametrize("taken_over", [False, True])
def test_missing_report_blocks_actions(pair: Pair, taken_over: bool) -> None:
    # R-TAKEOVER-10
    client, service = pair
    now = 100.0

    def clock() -> float:
        return now

    gate = ActionGate(clock)
    gate.start_observing(RemoteReports(client, clock=clock))
    service.send(encode(now, quiet=1))
    gate.resume()
    now = 101.0
    service.send(encode(now, quiet=1))
    assert gate.state() == "enabled"
    if taken_over:
        now = 102.0
        service.send(encode(now, (now, 0)))
        assert gate.state() == "paused"
    # The source is not quiet, so it must have reported input since then.
    now = 107.0
    service.send(encode(now))
    assert gate.state() == "suspended"
    assert gate.lost() == INVALID.reason


def test_report_from_before_the_previous_sample_is_invalid(pair: Pair) -> None:
    client, service = pair
    reports = RemoteReports(client, clock=lambda: 100.0)
    service.send(encode(100))
    service.send(encode(100, (99, 0)))
    assert isinstance(reports.read(), ReportSample)
    assert reports.read() == INVALID


def test_asks_again_when_an_answer_arrives_late(pair: Pair) -> None:
    client, service = pair
    # When it first asks, then when each answer arrives.
    clock = Clock(10, 10.5, 10.6)
    reports = RemoteReports(client, clock=clock)
    service.send(encode(10, (9, 0), quiet=1))
    service.send(encode(10.5, (10.5, 1)))
    assert reports.read() == ReportSample(
        10.5, (Report(9, held=False), Report(10.5, held=True)), quiet=False
    )


@pytest.mark.parametrize("taken", [10.5, 10.99])
def test_late_answers_end_observation(pair: Pair, taken: float) -> None:
    # R-TAKEOVER-10: even when the last sample is recent
    client, service = pair
    reports = RemoteReports(client, clock=Clock(10, 10.5, 11.01))
    service.send(encode(10, quiet=1))
    service.send(encode(taken, quiet=1))
    lost = reports.read()
    assert lost == Unavailable("The activity service took over 1 s.")


def test_silent_service_ends_observation(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R-TAKEOVER-10
    monkeypatch.setattr(activity_transport, "READ_TIMEOUT", 0.05)
    client, service = pair
    reports = RemoteReports(client)
    start = time.monotonic()
    lost = reports.read()
    assert time.monotonic() - start < 1
    assert lost == Unavailable("The activity service took over 0.05 s.")
    assert reports.read() == lost
    # The service can tell, and a late answer has nowhere to go.
    assert answer(service, Samples(ReportSample(1, (), quiet=True))) is not None


def test_first_answer_may_take_longer_and_keeps_its_reports(pair: Pair) -> None:
    # R-TAKEOVER-10
    client, service = pair
    # When it starts, when the first answer arrives, then a normal read.
    reports = RemoteReports(client, clock=Clock(10, 13, 13, 13.01))
    service.send(encode(11, (11, 1)))
    assert reports.start(lambda: False) is None
    service.send(encode(13, (12, 0), quiet=1))
    # The first answer is too old to act on, but its report is not lost.
    assert reports.read() == ReportSample(
        13, (Report(11, held=True), Report(12, held=False)), quiet=True
    )
    # Later reads have the usual deadline.
    assert service.recv(8) == service.recv(8) == REQUEST
    service.send(encode(13.01, quiet=1))
    assert reports.read() == ReportSample(13.01, (), quiet=True)


def test_gives_up_on_a_first_answer_that_never_comes(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R-TAKEOVER-10
    monkeypatch.setattr(activity_transport, "START_TIMEOUT", 0.1)
    client, _ = pair
    reports = RemoteReports(client)
    lost = reports.start(lambda: False)
    assert lost == Unavailable("The activity service took over 0.1 s.")
    assert client.fileno() == -1
    assert reports.read() == lost


def test_stops_waiting_for_the_first_answer_when_interrupted(pair: Pair) -> None:
    client, _ = pair
    began = time.monotonic()
    assert isinstance(RemoteReports(client).start(lambda: True), Unavailable)
    assert time.monotonic() - began < 1
    assert client.fileno() == -1


@pytest.mark.parametrize("data", [None, b"", encode(1)])
def test_starts_only_with_a_valid_answer(pair: Pair, data: bytes | None) -> None:
    # R-TAKEOVER-10
    client, service = pair
    if data is None:
        service.close()
    else:
        service.send(data)
    assert isinstance(RemoteReports(client).start(lambda: False), Unavailable)
    assert client.fileno() == -1


def test_disconnected_service_ends_observation(pair: Pair) -> None:
    # R-TAKEOVER-10
    client, service = pair
    service.close()
    assert isinstance(RemoteReports(client).read(), Unavailable)


def test_answers_only_requests(pair: Pair) -> None:
    client, service = pair
    source = Samples(ReportSample(2, (Report(1, held=False),), quiet=True))
    assert answer(service, source) is None
    client.send(REQUEST)
    assert answer(service, source) is None
    assert client.recv(1024) == encode(2, (1, 0), quiet=1)


@pytest.mark.parametrize("request_", [b"", b"\x02", REQUEST * 2])
def test_refuses_unknown_requests(pair: Pair, request_: bytes) -> None:
    client, service = pair
    client.send(request_)
    assert answer(service, Samples()) is not None


def test_refuses_to_drop_reports(pair: Pair) -> None:
    client, service = pair
    reports = tuple(Report(i, held=False) for i in range(MAX_REPORTS + 1))
    client.send(REQUEST)
    assert answer(service, Samples(ReportSample(100, reports, quiet=True))) is not None


def test_does_not_wait_for_a_client_that_reads_no_answers(pair: Pair) -> None:
    client, service = pair
    client.setblocking(False)
    reason = None
    while reason is None:
        client.send(REQUEST)
        reason = answer(service, Samples(ReportSample(1, (), quiet=True)))
