"""Time a single click through visual verification on a GTK counter."""

from __future__ import annotations

import argparse
import json
import math
import os
import resource
import secrets
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator, Iterable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from framewisp.client import Client, read_session
from framewisp.connection import DesktopSessionMetadata, SessionMetadata
from framewisp.errors import SessionError
from framewisp.stream import Frame, Stream


def read_counter(image: Image.Image | Frame) -> int | None:
    # Sample all three channels at cell centers, clear of the centered pointer.
    value = 0
    for index in range(16):
        x = (2 * index + 1) * image.width // 32
        y = image.height // 2
        if isinstance(image, Frame):
            offset = y * image.stride + x * 4
            channels = tuple(image.pixels[offset : offset + 3])
        else:
            pixel = image.getpixel((x, y))
            if not isinstance(pixel, tuple):
                return None
            channels = pixel[:3]
        if min(channels) >= 206 and max(channels) <= 238:
            value |= 1 << index
        elif min(channels) < 16 or max(channels) > 48:
            return None
    return value


def percentiles(values: Iterable[float]) -> dict[str, float]:
    data = sorted(values)
    return dict(p50=statistics.median(data), p95=data[math.ceil(0.95 * len(data)) - 1])


@contextmanager
def running_target(
    command: list[str], session: Path
) -> Generator[subprocess.Popen[bytes]]:
    # Let the benchmark translate terminal hangup into a graceful SIGTERM.
    with subprocess.Popen(
        command, stdout=subprocess.DEVNULL, start_new_session=True
    ) as process:
        try:
            deadline = time.monotonic() + 20
            while not (session / "session.json").exists():
                if process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("Headless session did not start")
                time.sleep(0.01)
            yield process
        finally:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                raise


@dataclass(frozen=True)
class Target:
    initial: int
    session: SessionMetadata
    process: subprocess.Popen[bytes]
    runner: Path

    def check(self) -> None:
        if self.process.poll() is not None:
            raise RuntimeError("Latency target exited")
        if isinstance(self.session, DesktopSessionMetadata):
            if read_session(self.session.session_directory) != self.session:
                raise RuntimeError("Desktop share changed. Restart the benchmark.")


def target_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--height", type=int, choices=(720, 1080, 1440, 2160), default=720
    )
    group.add_argument(
        "--attached", type=Path, help="Move and click on this approved desktop share"
    )


@contextmanager
def target_session(
    directory: Path, attached: Path | None, height: int, *, animate: bool = False
) -> Generator[Target]:
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGHUP, signal.default_int_handler)
    session = attached.resolve() if attached else directory / "session"
    initial = secrets.randbelow(1 << 14) + (1 << 14)
    command = [
        sys.executable,
        str(Path(__file__).with_name("latency_target.py")),
        str(initial),
    ]
    if animate:
        command.append("--animate-on-click")
    try:
        metadata = read_session(session) if attached else None
    except SessionError as error:
        raise SystemExit(str(error)) from None
    if metadata is not None:
        if (
            not isinstance(metadata, DesktopSessionMetadata)
            or metadata.kind != "attached"
        ):
            raise SystemExit("Expected an attached session")
    else:
        command = [
            sys.executable,
            "-m",
            "framewisp",
            str(session),
            "run",
            "--width",
            str(height * 16 // 9),
            "--height",
            str(height),
            "--",
            *command,
        ]
    with running_target(command, session) as process:
        pid = process.pid
        if metadata is None:
            metadata = read_session(session)
        else:
            # In attached mode our child is only the GTK target.
            with socket.socket(socket.AF_UNIX) as peer:
                peer.settimeout(2)
                peer.connect(str(metadata.command_socket))
                pid, _, _ = struct.unpack(
                    "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                )
        yield Target(initial, metadata, process, Path(f"/proc/{pid}"))


@contextmanager
def resources(runner: Path) -> Generator[dict[str, float]]:
    def snapshot() -> tuple[float, float, float]:
        fields = (runner / "stat").read_text().rsplit(")", 1)[1].split()
        cpu = sum(map(int, fields[11:15])) / os.sysconf("SC_CLK_TCK")
        rss = int(fields[21]) * os.sysconf("SC_PAGE_SIZE") / 2**20
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        return cpu, rss, time.process_time() + children.ru_utime + children.ru_stime

    before, start_rss, client = snapshot()
    start = time.monotonic()
    result: dict[str, float] = {}
    yield result
    seconds = time.monotonic() - start
    after, end_rss, end_client = snapshot()
    result.update(
        seconds=seconds,
        runner_cpu_pct=100 * (after - before) / seconds,
        client_cpu_pct=100 * (end_client - client) / seconds,
        runner_start_mib=start_rss,
        runner_end_mib=end_rss,
    )


def verified_frame(
    stream: Stream, value: int, previous: Frame | None = None
) -> tuple[Frame, int, int]:
    deadline = time.monotonic() + 10
    attempts = 0
    skipped = 0
    while (remaining := deadline - time.monotonic()) > 0:
        frame = (
            stream.latest()
            if previous is None
            else stream.after(previous, timeout=remaining)
        )
        if frame is None:
            break
        attempts += 1
        if previous is not None:
            skipped += frame.sequence - previous.sequence - 1
        if read_counter(frame) == value:
            return frame, attempts, skipped
        previous = frame
    raise TimeoutError(
        f"Counter {value} not visible. Check the shared monitor and target window."
    )


def measure(
    target: Target, screenshot: Path, samples: int, mode: str
) -> dict[str, object]:
    session = target.session.session_directory
    cli = [sys.executable, "-m", "framewisp", str(session)]
    attached = isinstance(target.session, DesktopSessionMetadata)
    client = Client(session)
    generation: int | None = None

    def run(*args: str) -> bytes:
        return subprocess.run(
            [*cli, *args], check=True, stdout=subprocess.PIPE, timeout=15
        ).stdout

    def wait_png(value: int) -> tuple[int, int, int]:
        nonlocal generation
        deadline = time.monotonic() + 10
        attempts = 0
        while time.monotonic() < deadline:
            attempts += 1
            if mode == "cli":
                if attached:
                    generation = json.loads(
                        run("screenshot", "--json", str(screenshot))
                    )["geometry_generation"]
                else:
                    run("screenshot", str(screenshot))
            else:
                generation = client.screenshot(screenshot)
            with Image.open(screenshot) as image:
                if read_counter(image) == value:
                    return image.width, image.height, attempts
        raise TimeoutError(
            f"Counter {value} not visible. Check the shared monitor and target window."
        )

    timings: list[dict[str, float]] = []
    captures: list[int] = []
    frames: list[dict[str, int | None]] = []
    frame: Frame | None = None
    with client.stream() if mode == "stream" else nullcontext() as stream:
        if stream is None:
            width, height, _ = wait_png(target.initial)
        else:
            frame, _, _ = verified_frame(stream, target.initial)
            width, height, generation = (
                frame.width,
                frame.height,
                frame.geometry_generation,
            )
        x, y = width // 2, height // 2
        with resources(target.runner) as usage:
            for index in range(samples + 1):
                target.check()
                if attached and generation is None:
                    raise RuntimeError("Cannot verify attached pointer mapping")
                expected = target.initial + index + 1
                start = time.monotonic_ns()
                if mode == "cli":
                    guard = (
                        ["--geometry-generation", str(generation)] if attached else []
                    )
                    run("click", str(x), str(y), *guard)
                elif attached:
                    client.click(x, y, geometry_generation=generation)
                else:
                    client.click(x, y)
                clicked = time.monotonic_ns()
                skipped = 0
                if stream is None:
                    w, h, attempts = wait_png(expected)
                else:
                    frame, attempts, skipped = verified_frame(stream, expected, frame)
                    w, h, generation = (
                        frame.width,
                        frame.height,
                        frame.geometry_generation,
                    )
                end = time.monotonic_ns()
                if (w, h) != (width, height):
                    raise RuntimeError("Display size changed during benchmark")
                if index:
                    captures.append(attempts)
                    timings.append(
                        dict(
                            click=(clicked - start) / 1e6,
                            observe_and_verify=(end - clicked) / 1e6,
                            total=(end - start) / 1e6,
                        )
                    )
                    if frame is not None:
                        if frame.captured_ns is not None:
                            timings[-1]["frame_age"] = (end - frame.captured_ns) / 1e6
                        frames.append(
                            dict(
                                sequence=frame.sequence,
                                captured_ns=frame.captured_ns,
                                received_ns=frame.received_ns,
                                verified_ns=end,
                                skipped=skipped,
                            )
                        )
    summary = {name: percentiles(s[name] for s in timings) for name in timings[0]}
    return dict(
        client=mode,
        session="attached" if attached else "headless",
        size=[width, height],
        summary_ms=summary,
        samples_ms=timings,
        observations_per_click=captures,
        frames=frames,
        resources=usage,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--python", action="store_true", help="Use the Python screenshot client"
    )
    modes.add_argument(
        "--stream", action="store_true", help="Verify pixels on one live subscription"
    )
    parser.add_argument("--samples", type=int, default=40)
    target_options(parser)
    args = parser.parse_args()
    if not 1 <= args.samples <= 32767:
        parser.error("--samples must be between 1 and 32767")
    mode = "stream" if args.stream else "python" if args.python else "cli"
    with tempfile.TemporaryDirectory(prefix="framewisp-loop-") as tmp:
        with target_session(Path(tmp), args.attached, args.height) as target:
            result = measure(target, Path(tmp) / "screen.png", args.samples, mode)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
