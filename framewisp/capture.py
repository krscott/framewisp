"""Full-resolution, single-display Wayland capture on the runner's private socket."""

import mmap
import os
import select
import socket
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from threading import Event
from typing import Any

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

from framewisp.connection import HeadlessSessionMetadata
from framewisp.stream import MAX_FRAME_BYTES, STARTUP_SECONDS


def dispatch(display: Display, deadline: float, stop: Event) -> bool:
    if display.flush() < 0:
        raise RuntimeError("Cannot flush display capture requests")
    while not stop.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if select.select([display.get_fd()], [], [], min(remaining, 0.1))[0]:
            display.read()
            display.dispatch()
            return True
    return False


def setup(
    display: Display, width: int, height: int, deadline: float, stop: Event
) -> tuple[ExtImageCopyCaptureSessionV1Proxy, WlShmProxy]:
    registry = display.get_registry()
    names: dict[str, int] = {}

    def advertise(_: object, name: int, interface: str, version: int) -> None:
        if interface == WlOutput.name and interface in names:
            names[interface] = -1
        else:
            names[interface] = name

    registry.dispatcher["global"] = advertise
    synced = False

    def on_sync(_: object, serial: int) -> None:
        nonlocal synced
        synced = True

    sync = display.sync()
    sync.dispatcher["done"] = on_sync
    while not synced:
        if not dispatch(display, deadline, stop):
            raise TimeoutError("Timed out waiting for the Wayland registry")

    # Registry.bind returns Any because each interface creates a different proxy.
    def bind(interface: type[Interface]) -> Any:
        if names.get(interface.name, -1) < 0:
            raise RuntimeError(
                f"Expected one {interface.name} on the private display. Check your Sway version."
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
        if not dispatch(display, deadline, stop):
            raise TimeoutError("No capture buffer constraints")
    if (
        not done[-1]
        or sizes != [(width, height)]
        or WlShm.format.xrgb8888 not in formats
    ):
        raise RuntimeError(
            f"Expected XRGB8888 at {width}x{height}, got {sizes=} {formats=} {done=}"
        )
    return session, shm


class Capture:
    """Keep the newest completed buffer separate from the one Sway owns."""

    def __init__(
        self,
        display: Display,
        session: ExtImageCopyCaptureSessionV1Proxy,
        buffers: list[tuple[WlBufferProxy, mmap.mmap]],
        width: int,
        height: int,
    ):
        self.display = display
        self.session = session
        self.buffers = buffers
        self.width = width
        self.height = height
        self.index = -1
        self.captured_ns = 0
        self.received_ns = 0
        self._presentation = 0
        self._ready = 0
        self._error = ""
        self._frame: ExtImageCopyCaptureFrameV1Proxy | None = None
        session.dispatcher["stopped"] = self._stopped
        session.dispatcher["done"] = self._changed

    def _changed(self, _: object) -> None:
        self._error = (
            "Display geometry or buffer constraints changed. Open a new stream."
        )

    def _stopped(self, _: object) -> None:
        self._error = "The compositor stopped display capture"

    def _failed(self, _: object, reason: int) -> None:
        self._error = f"Display capture failed (Wayland reason {reason})"

    def _transform(self, _: object, transform: int) -> None:
        if transform:
            self._error = "Cannot stream a transformed headless display"

    def _presented(self, _: object, hi: int, lo: int, ns: int) -> None:
        self._presentation = ((hi << 32) | lo) * 1_000_000_000 + ns

    def _received(self, _: object) -> None:
        self._ready = time.monotonic_ns()

    @property
    def pixels(self) -> mmap.mmap:
        return self.buffers[self.index][1]

    @property
    def pending(self) -> bool:
        return self._frame is not None

    def request(self) -> None:
        assert self._frame is None
        self._presentation = self._ready = 0
        frame = self._frame = self.session.create_frame()
        frame.dispatcher["presentation_time"] = self._presented
        frame.dispatcher["transform"] = self._transform
        frame.dispatcher["ready"] = self._received
        frame.dispatcher["failed"] = self._failed
        frame.attach_buffer(self.buffers[(self.index + 1) % len(self.buffers)][0])
        frame.damage_buffer(0, 0, self.width, self.height)
        frame.capture()
        if self.display.flush() < 0:
            raise RuntimeError("Cannot flush display capture requests")

    def complete(self) -> bool:
        if self._error:
            raise RuntimeError(self._error)
        if not self._ready or self._frame is None:
            return False
        self._frame.destroy()
        self._frame = None
        if (
            not 0 < self._presentation <= self._ready
            or self._presentation < self.captured_ns
        ):
            raise RuntimeError("Missing or invalid monotonic presentation time")
        self.index = (self.index + 1) % len(self.buffers)
        self.captured_ns, self.received_ns = self._presentation, self._ready
        return True

    def wait(self, deadline: float, stop: Event) -> bool:
        while dispatch(self.display, deadline, stop):
            if self.complete():
                return True
        return False


@contextmanager
def capture(
    metadata: HeadlessSessionMetadata, stop: Event, *, double_buffer: bool = True
) -> Generator[Capture]:
    width, height = metadata.width, metadata.height
    size = width * height * 4
    if size > MAX_FRAME_BYTES:
        raise ValueError("Frame exceeds 128 MiB. Start a smaller headless display.")
    deadline = time.monotonic() + STARTUP_SECONDS
    with ExitStack() as stack:
        connection = stack.enter_context(socket.socket(socket.AF_UNIX))
        connection.setblocking(False)
        connection.connect(str(metadata.runtime_directory / metadata.wayland_display))
        display = stack.enter_context(Display(connection.detach()))
        session, shm = setup(display, width, height, deadline, stop)
        buffers: list[tuple[WlBufferProxy, mmap.mmap]] = []
        for _ in range(2 if double_buffer else 1):
            with os.fdopen(os.memfd_create("framewisp-capture"), "w+b") as backing:
                backing.truncate(size)
                pool = shm.create_pool(backing.fileno(), size)
                buffer = pool.create_buffer(
                    0, width, height, width * 4, WlShm.format.xrgb8888
                )
                pool.destroy()
                buffers.append(
                    (buffer, stack.enter_context(mmap.mmap(backing.fileno(), size)))
                )
        source = Capture(display, session, buffers, width, height)
        source.request()
        if not source.wait(deadline, stop):
            raise TimeoutError("Initial display capture timed out")
        yield source
