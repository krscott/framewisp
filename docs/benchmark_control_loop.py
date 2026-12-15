"""Time a click through the first screenshot showing its counter value."""

import argparse
import json
import math
import secrets
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from PIL import Image

from framewisp.client import Client
from framewisp.connection import DesktopSessionMetadata, read_session_metadata


def matches(image: Image.Image, value: int) -> bool:
    # Read cell centers, away from the pointer at the screen center.
    for index in range(16):
        x = (2 * index + 1) * image.width // 32
        pixel = image.getpixel((x, image.height // 2))
        expected = 222 if value & (1 << index) else 32
        if not isinstance(pixel, tuple) or any(
            abs(c - expected) > 16 for c in pixel[:3]
        ):
            return False
    return True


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


def measure(
    directory: Path, attached: Path | None, samples: int, use_python: bool
) -> None:
    session = attached or directory / "session"
    cli = [sys.executable, "-m", "framewisp", str(session)]
    # Start at a random mixed pattern so a blank screen cannot arm the first click.
    initial = secrets.randbelow(1 << 14) + (1 << 14)
    target = [
        sys.executable,
        str(Path(__file__).with_name("latency_target.py")),
        str(initial),
    ]
    command = target if attached else [*cli, "run", "--", *target]
    screenshot = directory / "screen.png"

    def run(*args: str) -> None:
        subprocess.run([*cli, *args], check=True, stdout=subprocess.PIPE, timeout=15)

    def wait_for(value: int) -> tuple[int, int, int]:
        deadline = time.monotonic() + 10
        attempts = 0
        while time.monotonic() < deadline:
            attempts += 1
            if client is None:
                run("screenshot", str(screenshot))
            else:
                client.screenshot(screenshot)
            with Image.open(screenshot) as image:
                if matches(image, value):
                    return image.width, image.height, attempts
        raise RuntimeError(
            f"Counter {value} not visible. Check the shared monitor and target window."
        )

    timings: list[dict[str, float]] = []
    captures: list[int] = []
    with running_target(command, session) as process:
        client = Client(session) if use_python else None
        width, height, _ = wait_for(initial)
        for index in range(samples + 1):
            if process.poll() is not None:
                raise RuntimeError("Latency target exited")
            start = time.perf_counter_ns()
            if client is None:
                run("click", str(width // 2), str(height // 2))
            else:
                client.click(width // 2, height // 2)
            clicked = time.perf_counter_ns()
            w, h, attempts = wait_for(initial + index + 1)
            end = time.perf_counter_ns()
            if (w, h) != (width, height):
                raise RuntimeError("Display size changed during benchmark")
            if index:
                captures.append(attempts)
                timings.append(
                    dict(
                        click=(clicked - start) / 1e6,
                        screenshot_and_verify=(end - clicked) / 1e6,
                        total=(end - start) / 1e6,
                    )
                )

    summary: dict[str, dict[str, float]] = {}
    for name in timings[0]:
        data = sorted(sample[name] for sample in timings)
        summary[name] = dict(
            p50=statistics.median(data), p95=data[math.ceil(0.95 * samples) - 1]
        )
    print(
        json.dumps(
            dict(
                client="python" if use_python else "cli",
                session="attached" if attached else "headless",
                size=[width, height],
                summary_ms=summary,
                samples_ms=timings,
                screenshots_per_click=captures,
            ),
            indent=2,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--python",
        action="store_true",
        help="Reuse one Python client instead of launching the CLI per command",
    )
    parser.add_argument("--samples", type=int, default=40)
    parser.add_argument(
        "--attached",
        type=Path,
        help="Click on the live desktop of this attached session directory",
    )
    args = parser.parse_args()
    if not 1 <= args.samples <= 32767:
        parser.error("--samples must be between 1 and 32767")
    attached: Path | None = args.attached
    if attached:
        attached = attached.resolve()
        metadata = read_session_metadata(attached)
        if (
            not isinstance(metadata, DesktopSessionMetadata)
            or metadata.kind != "attached"
        ):
            parser.error(
                metadata
                if isinstance(metadata, str)
                else "Expected an attached session"
            )
    # Unwind the target and temporary screenshots on termination as on Ctrl+C.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGHUP, signal.default_int_handler)
    with tempfile.TemporaryDirectory(prefix="framewisp-loop-") as tmp:
        measure(Path(tmp), attached, args.samples, args.python)


if __name__ == "__main__":
    main()
