"""Probe ext-image-copy-capture on a private Sway display, without a subscriber."""

import argparse
import json
import math
import mmap
import os
import select
import signal
import socket
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from benchmark_control_loop import matches, running_target
from PIL import Image
from pywayland.client.display import Display
from pywayland.protocol.ext_image_capture_source_v1 import (
    ExtOutputImageCaptureSourceManagerV1,
    ExtOutputImageCaptureSourceManagerV1Proxy,
)
from pywayland.protocol.ext_image_copy_capture_v1 import (
    ExtImageCopyCaptureFrameV1Proxy,
    ExtImageCopyCaptureManagerV1,
    ExtImageCopyCaptureManagerV1Proxy,
    ExtImageCopyCaptureSessionV1Proxy,
)
from pywayland.protocol.wayland import (
    WlBufferProxy,
    WlOutput,
    WlOutputProxy,
    WlShm,
    WlShmProxy,
)
from pywayland.protocol_core.interface import Interface

from framewisp.client import Client, read_session
from framewisp.connection import HeadlessSessionMetadata, session_command

# The mixed pattern distinguishes the target from a blank display.
INITIAL = 0x5555


def dispatch(display: Display, deadline: float) -> bool:
    display.flush()
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not select.select([display.get_fd()], [], [], remaining)[0]:
        return False
    display.read()
    display.dispatch()
    return True


def setup(
    display: Display, width: int, height: int, fd: int
) -> tuple[ExtImageCopyCaptureSessionV1Proxy, WlBufferProxy]:
    registry = display.get_registry()
    names: dict[str, int] = {}

    def advertise(_: object, name: int, interface: str, version: int) -> None:
        names[interface] = name

    registry.dispatcher["global"] = advertise
    synced = False

    def on_sync(_: object, serial: int) -> None:
        nonlocal synced
        synced = True

    sync = display.sync()
    sync.dispatcher["done"] = on_sync
    deadline = time.monotonic() + 10
    while not synced:
        if not dispatch(display, deadline):
            raise TimeoutError("Timed out waiting for the Wayland registry")

    # Registry.bind returns Any because each interface creates a different proxy.
    def bind(interface: type[Interface]) -> Any:
        if interface.name not in names:
            raise RuntimeError(
                f"Private display lacks {interface.name}. Use the pinned Sway."
            )
        return registry.bind(names[interface.name], interface, 1)

    shm: WlShmProxy = bind(WlShm)
    output: WlOutputProxy = bind(WlOutput)
    sources: ExtOutputImageCaptureSourceManagerV1Proxy = bind(
        ExtOutputImageCaptureSourceManagerV1
    )
    manager: ExtImageCopyCaptureManagerV1Proxy = bind(ExtImageCopyCaptureManagerV1)
    source = sources.create_source(output)
    session = manager.create_session(source, 0)  # Leave the cursor out.
    sizes: list[tuple[int, int]] = []
    formats: list[int] = []
    done: list[bool] = []

    def on_size(_: object, w: int, h: int) -> None:
        sizes.append((w, h))

    def on_format(_: object, fmt: int) -> None:
        formats.append(fmt)

    def on_done(_: object) -> None:
        done.append(True)

    def on_stop(_: object) -> None:
        done.append(False)

    session.dispatcher["buffer_size"] = on_size
    session.dispatcher["shm_format"] = on_format
    session.dispatcher["done"] = on_done
    session.dispatcher["stopped"] = on_stop
    while not done:
        if not dispatch(display, deadline):
            raise TimeoutError("No capture buffer constraints")
    if (
        not done[-1]
        or sizes != [(width, height)]
        or WlShm.format.xrgb8888 not in formats
    ):
        raise RuntimeError(
            f"Expected XRGB8888 at {width}x{height}, got {sizes=} {formats=} {done=}"
        )
    pool = shm.create_pool(fd, width * height * 4)
    buffer = pool.create_buffer(0, width, height, width * 4, WlShm.format.xrgb8888)
    pool.destroy()
    return session, buffer


def measure(
    display: Display,
    pixels: mmap.mmap,
    fd: int,
    client: Client,
    reference: Image.Image,
    samples: int,
) -> dict[str, object]:
    width, height = reference.size
    session, buffer = setup(display, width, height, fd)
    stopped = False
    presented_ns = 0
    received_ns = 0
    failure: int | None = None

    def on_stop(_: object) -> None:
        nonlocal stopped
        stopped = True

    def presented(_: object, hi: int, lo: int, ns: int) -> None:
        nonlocal presented_ns
        presented_ns = ((hi << 32) | lo) * 1_000_000_000 + ns

    def received(_: object) -> None:
        nonlocal received_ns
        received_ns = time.monotonic_ns()

    def failed(_: object, reason: int) -> None:
        nonlocal failure
        failure = reason

    session.dispatcher["stopped"] = on_stop

    def request() -> ExtImageCopyCaptureFrameV1Proxy:
        nonlocal received_ns, presented_ns
        received_ns = presented_ns = 0
        frame = session.create_frame()
        frame.dispatcher["presentation_time"] = presented
        frame.dispatcher["ready"] = received
        frame.dispatcher["failed"] = failed
        frame.attach_buffer(buffer)
        # Exercise full-frame copies even when only a few cells changed.
        frame.damage_buffer(0, 0, width, height)
        frame.capture()
        return frame

    def wait(deadline: float) -> bool:
        while not received_ns and failure is None and not stopped:
            if not dispatch(display, deadline):
                return False
        if failure is not None or stopped:
            raise RuntimeError(f"Capture ended: {failure=} {stopped=}")
        if not 0 < presented_ns <= received_ns:
            raise RuntimeError(
                f"Invalid monotonic timestamp: {presented_ns=} {received_ns=}"
            )
        return True

    frame = request()
    if not wait(time.monotonic() + 10):
        raise TimeoutError("Initial capture timed out")
    frame.destroy()
    with memoryview(pixels) as view:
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
        frame = request()
        if not wait(deadline):
            break
        idle += 1
        frame.destroy()

    # Keep the outstanding request across the idle-to-motion transition.
    client.click(width // 2, height // 2)
    measured: list[dict[str, int]] = []
    deadline = time.monotonic() + 10
    while len(measured) < samples:
        if not wait(deadline):
            raise TimeoutError("No animated counter frame within 10 seconds")
        frame.destroy()
        counter = sum(
            1 << i
            for i in range(16)
            if pixels[(height // 2 * width + (2 * i + 1) * width // 32) * 4] > 127
        )
        if counter != INITIAL:
            measured.append(
                dict(
                    counter=counter, presented_ns=presented_ns, received_ns=received_ns
                )
            )
            deadline = time.monotonic() + 10
        if len(measured) < samples:
            frame = request()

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
            with (
                socket.socket(socket.AF_UNIX) as connection,
                os.fdopen(os.memfd_create("capture-probe"), "w+b") as backing,
            ):
                connection.connect(
                    str(session.runtime_directory / session.wayland_display)
                )
                backing.truncate(size)
                with (
                    Display(connection.detach()) as display,
                    mmap.mmap(backing.fileno(), size) as pixels,
                ):
                    result = measure(
                        display,
                        pixels,
                        backing.fileno(),
                        client,
                        reference,
                        args.samples,
                    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
