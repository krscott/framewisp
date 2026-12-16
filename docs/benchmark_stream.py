"""Measure display streaming under motion, input and competing readers."""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event

from benchmark_control_loop import (
    Target,
    percentiles,
    read_counter,
    resources,
    target_options,
    target_session,
    verified_frame,
)

from framewisp.client import Client, send_input
from framewisp.connection import DesktopSessionMetadata
from framewisp.errors import SessionError
from framewisp.stream import Frame, Stream


@dataclass(frozen=True)
class Sample:
    sequence: int
    counter: int
    captured_ns: int | None
    received_ns: int
    start_ns: int
    delivered_ns: int


def checked_counter(frame: Frame, size: tuple[int, int]) -> int:
    if (frame.width, frame.height) != size:
        raise RuntimeError("Display size changed during benchmark")
    value = read_counter(frame)
    if value is None:
        raise RuntimeError("Counter obscured or invalid")
    return value


def observe(
    stream: Stream,
    size: tuple[int, int],
    deadline: float,
    *,
    latest: bool = False,
    period: float = 0,
) -> dict[str, object]:
    frame = stream.latest()
    initial = frame.sequence
    received = frame.received_ns
    previous = checked_counter(frame, size)
    changes = 0
    samples: list[Sample] = []
    start = time.monotonic()
    due = start
    while (remaining := deadline - time.monotonic()) > 0:
        begin = time.monotonic_ns()
        result = stream.latest() if latest else stream.after(frame, timeout=remaining)
        end = time.monotonic_ns()
        if result is None:
            break
        frame = result
        value = checked_counter(frame, size)
        changes += value != previous
        previous = value
        samples.append(
            Sample(
                frame.sequence, value, frame.captured_ns, frame.received_ns, begin, end
            )
        )
        if period:
            due = max(due + period, time.monotonic())
            time.sleep(max(0, min(due, deadline) - time.monotonic()))
    elapsed = time.monotonic() - start
    unique = len({s.sequence for s in samples if s.sequence > initial})
    source = frame.sequence - initial
    ages = [
        (s.delivered_ns - s.captured_ns) / 1e6
        for s in samples
        if s.captured_ns is not None
    ]
    return dict(
        seconds=elapsed,
        # The initial frame may predate this workload by an entire idle phase.
        source_fps=source / elapsed,
        delivered_fps=unique / elapsed,
        changed_fps=changes / elapsed,
        initial_sequence=initial,
        initial_received_ns=received,
        skipped=source - unique,
        request_ms=(
            percentiles((s.delivered_ns - s.start_ns) / 1e6 for s in samples)
            if samples
            else None
        ),
        frame_age_ms=percentiles(ages) if ages else None,
        samples=[asdict(s) for s in samples],
    )


def move_pointer(
    target: Target,
    size: tuple[int, int],
    generation: int | None,
    deadline: float,
    stop: Event,
) -> int:
    moves = 0
    while time.monotonic() < deadline and not stop.is_set():
        target.check()
        parameters: dict[str, object] = dict(
            x=size[0] // 4 + moves % 60 * size[0] // 120,
            y=size[1] // 4,
            move_duration=0,
        )
        if isinstance(target.session, DesktopSessionMetadata):
            if generation is None:
                raise RuntimeError("Missing pointer mapping")
            parameters["geometry_generation"] = generation
        send_input(target.session, "move", parameters, timeout=10)
        moves += 1
        stop.wait(1 / 60)
    return moves


def capture_mapped(target: Target) -> bool:
    return "memfd:framewisp-capture" in (target.runner / "maps").read_text()


def unused(target: Target, seconds: float) -> dict[str, float]:
    if not isinstance(target.session, DesktopSessionMetadata):
        deadline = time.monotonic() + 3
        while capture_mapped(target):
            if time.monotonic() >= deadline:
                raise RuntimeError("Capture still mapped without subscribers")
            time.sleep(0.01)
    with resources(target.runner) as usage:
        time.sleep(seconds)
    return usage


def interrupt(client: Client, initial: int) -> float | None:
    # Close during a pending read. An active desktop can win the race.
    with ThreadPoolExecutor() as pool, client.stream() as warmup:
        first, _, _ = verified_frame(warmup, initial)
        pending = pool.submit(warmup.after, first, timeout=3)
        time.sleep(0.05)
        if pending.done():
            pending.result()
        started = time.monotonic_ns()
        warmup.close()
        error = pending.exception(timeout=5)
        if isinstance(error, SessionError):
            return (time.monotonic_ns() - started) / 1e6
        if error is not None:
            raise error
        return None


def start_animation(
    client: Client, target: Target, stream: Stream, size: tuple[int, int]
) -> None:
    frame, _, _ = verified_frame(stream, target.initial)
    checked_counter(frame, size)
    target.check()
    x, y = frame.width // 2, frame.height // 2
    if isinstance(target.session, DesktopSessionMetadata):
        client.click(x, y, geometry_generation=frame.geometry_generation)
    else:
        client.click(x, y)
    deadline = time.monotonic() + 10
    while (remaining := deadline - time.monotonic()) > 0:
        change = stream.after(frame, timeout=remaining)
        if change is None:
            break
        if checked_counter(change, size) != target.initial:
            return
        frame = change
    raise TimeoutError("Click did not start the animation")


def second_reader(
    stream: Stream, size: tuple[int, int], deadline: float, slow: bool
) -> dict[str, object]:
    result = observe(stream, size, deadline, period=0.2 if slow else 0)
    stream.close()
    result["disconnected_ns"] = time.monotonic_ns()
    return result


def workloads(client: Client, target: Target, seconds: float) -> dict[str, object]:
    result: dict[str, object] = {}
    with ThreadPoolExecutor(max_workers=2) as workers, client.stream() as stream:
        frame, _, _ = verified_frame(stream, target.initial)
        size = frame.width, frame.height
        result["size"] = size
        result["frame_mib"] = frame.stride * frame.height / 2**20
        if not isinstance(
            target.session, DesktopSessionMetadata
        ) and not capture_mapped(target):
            raise RuntimeError("Cannot find active capture buffers in the runner")
        generation = frame.geometry_generation
        del frame
        for name in (
            "static",
            "cursor",
            "animated",
            "latest",
            "multiple",
            "slow",
            "disconnected",
        ):
            target.check()
            if name == "animated":
                start_animation(client, target, stream, size)
            phase: dict[str, object] = {}
            with ExitStack() as stack:
                stop = Event()
                stack.callback(stop.set)
                other = (
                    stack.enter_context(client.stream())
                    if name in ("multiple", "slow", "disconnected")
                    else None
                )
                with resources(target.runner) as usage:
                    end = time.monotonic() + seconds
                    moves = (
                        workers.submit(
                            move_pointer, target, size, generation, end, stop
                        )
                        if name == "cursor"
                        else None
                    )
                    reader = (
                        workers.submit(
                            second_reader,
                            other,
                            size,
                            end - seconds / 2 if name == "disconnected" else end,
                            name == "slow",
                        )
                        if other
                        else None
                    )
                    phase["reader"] = observe(
                        stream,
                        size,
                        end,
                        latest=name == "latest",
                        period=1 / 60 if name == "latest" else 0,
                    )
                    if moves:
                        phase["moves"] = moves.result()
                    if reader:
                        phase["other"] = reader.result()
                phase["resources"] = usage
            result[name] = phase
    return result


def measure(target: Target, seconds: float) -> dict[str, object]:
    client = Client(target.session.session_directory)
    attached = isinstance(target.session, DesktopSessionMetadata)
    result: dict[str, object] = dict(session="attached" if attached else "headless")
    result["interrupt_ms"] = interrupt(client, target.initial)
    result["unused"] = unused(target, seconds)
    result.update(workloads(client, target, seconds))
    result["stopped"] = unused(target, seconds)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    target_options(parser)
    parser.add_argument("--seconds", type=float, default=2, help="Seconds per workload")
    args = parser.parse_args()
    if not 0.25 <= args.seconds <= 60:
        parser.error("Use 0.25 to 60 seconds per workload")
    with tempfile.TemporaryDirectory(prefix="framewisp-stream-") as tmp:
        with target_session(
            Path(tmp), args.attached, args.height, animate=True
        ) as target:
            result = measure(target, args.seconds)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
