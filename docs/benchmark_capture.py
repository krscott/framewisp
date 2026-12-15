"""Probe ext-image-copy-capture on a private Sway display, without a subscriber."""

import argparse
import json
import math
import signal
import statistics
import sys
import tempfile
import time
from pathlib import Path
from threading import Event

from benchmark_control_loop import matches, running_target
from PIL import Image

from framewisp.capture import Capture, capture
from framewisp.client import Client, read_session
from framewisp.connection import HeadlessSessionMetadata, session_command

# The mixed pattern distinguishes the target from a blank display.
INITIAL = 0x5555


def measure(
    source: Capture,
    client: Client,
    reference: Image.Image,
    samples: int,
) -> dict[str, object]:
    width, height = reference.size
    stop = Event()
    with memoryview(source.pixels) as view:
        first = Image.frombytes("RGB", (width, height), view, "raw", "BGRX")
    # A composited cursor can appear in both capture paths during recording.
    # The static target has just two cell colors and a solid background.
    if first.getcolors(3) is None:
        raise RuntimeError(
            "Unexpected colors in the first capture. Check for a cursor."
        )
    if first != reference:
        raise RuntimeError("First capture differs from the grim screenshot")
    idle = 0
    deadline = time.monotonic() + 1
    while True:
        source.request()
        if not source.wait(deadline, stop):
            break
        idle += 1

    # Keep the outstanding request across the idle-to-motion transition.
    client.click(width // 2, height // 2)
    measured: list[dict[str, int]] = []
    deadline = time.monotonic() + 10
    while len(measured) < samples:
        if not source.wait(deadline, stop):
            raise TimeoutError("No animated counter frame within 10 seconds")
        counter = sum(
            1 << i
            for i in range(16)
            if source.pixels[(height // 2 * width + (2 * i + 1) * width // 32) * 4]
            > 127
        )
        if counter != INITIAL:
            measured.append(
                dict(
                    counter=counter,
                    presented_ns=source.captured_ns,
                    received_ns=source.received_ns,
                )
            )
            deadline = time.monotonic() + 10
        if len(measured) < samples:
            source.request()

    gaps = [
        b["presented_ns"] - a["presented_ns"] for a, b in zip(measured, measured[1:])
    ]
    ages = sorted((s["received_ns"] - s["presented_ns"]) / 1e6 for s in measured)
    changes = sum(a["counter"] != b["counter"] for a, b in zip(measured, measured[1:]))
    if min(gaps) < 0 or not sum(gaps) or not changes:
        raise RuntimeError("Missing counter changes or invalid presentation clock")
    return dict(
        size=[width, height],
        stride=width * 4,
        format="XRGB8888",
        idle_frames_per_second=idle,
        changed_fps=changes * 1e9 / sum(gaps),
        fps=(samples - 1) * 1e9 / sum(gaps),
        max_gap_ms=max(gaps) / 1e6,
        age_ms=dict(
            p50=statistics.median(ages), p95=ages[math.ceil(samples * 0.95) - 1]
        ),
        frames=measured,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument("--samples", type=int, default=120)
    args = parser.parse_args()
    width, height = args.width, args.height
    size = width * height * 4
    if (
        width < 320
        or height < 200
        or size > 128 * 1024 * 1024
        or not 2 <= args.samples <= 32767
    ):
        parser.error(
            "Use at least 320x200, at most 128 MiB per frame and 2 to 32767 samples"
        )
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGHUP, signal.default_int_handler)
    with tempfile.TemporaryDirectory(prefix="fw-probe-") as tmp:
        directory = Path(tmp) / "session"
        command = [
            sys.executable,
            "-m",
            "framewisp",
            str(directory),
            "run",
            "--width",
            str(width),
            "--height",
            str(height),
            "--",
            sys.executable,
            str(Path(__file__).with_name("latency_target.py")),
            str(INITIAL),
            "--animate-on-click",
        ]
        with running_target(command, directory):
            session = read_session(directory)
            if not isinstance(session, HeadlessSessionMetadata):
                raise RuntimeError("Expected a private headless session")
            client = Client(directory)
            screenshot = Path(tmp) / "reference.png"
            deadline = time.monotonic() + 10
            while True:
                client.screenshot(screenshot)
                with Image.open(screenshot) as image:
                    reference = image.convert("RGB")
                if matches(reference, INITIAL):
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError("GTK counter did not appear")
            session_command(
                session,
                "move",
                parameters={"x": width // 2, "y": height // 2, "move_duration": 0},
                timeout=10,
            )
            with capture(session, Event(), double_buffer=False) as source:
                result = measure(source, client, reference, args.samples)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
