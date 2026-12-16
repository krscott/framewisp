"""Capture the portal's approved monitor and track native pointer coordinates."""

# pyright: reportMissingModuleSource=false
from __future__ import annotations

import os
import secrets
import stat
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Event, Lock
from typing import Literal, cast

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import GLib, Gst, GstVideo

from framewisp.connection import AttachedScreenshot
from framewisp.portal import DesktopPortal
from framewisp.stream import MAX_FRAME_BYTES, STARTUP_SECONDS, FrameInfo
from framewisp.stream_server import PERIOD

COMMAND_CANCELLED = "Session stopped; command cancelled."


class AttachedGeometry:
    """Latest verified mapping for this share. Shared by input, screenshots and the stream."""

    def __init__(self, portal: DesktopPortal, log: Path, *, low_latency: bool = False):
        self.low_latency = low_latency
        self.portal = portal
        self.log = log
        self.current: AttachedScreenshot | None = None
        self._lock = Lock()
        self._live: DesktopSource | None = None

    @contextmanager
    def stream(self, subscribed: Callable[[], bool]) -> Generator[DesktopSource]:
        stop = self.portal.stop
        deadline = time.monotonic() + STARTUP_SECONDS
        Gst.init(None)
        with capture_source(self.portal) as source:
            pipeline, sink = capture_pipeline(
                source, mode="low-latency" if self.low_latency else "stream"
            )
            with playing(pipeline):
                # Do not pin the startup sample across yield. A two-buffer
                # producer needs it back as soon as the next sample arrives.
                live = DesktopSource(
                    self,
                    pipeline,
                    sink,
                    *settled_frame(
                        pipeline, sink, stop, self.log, deadline, subscribed=subscribed
                    ),
                )
                with self._lock:
                    self._live = live
                try:
                    yield live
                finally:
                    with self._lock:
                        self._live = None

    def observe(self, pixels: tuple[int, int]) -> AttachedScreenshot:
        with self._lock:
            return self._observe(pixels)

    def _observe(self, pixels: tuple[int, int]) -> AttachedScreenshot:
        width, height = pixels
        if self.portal.layout_changed.is_set() or self.portal.size is None:
            self.current = AttachedScreenshot(width, height, None)
        elif self.current is None or pixels != (
            self.current.width,
            self.current.height,
        ):
            w, h = self.portal.size
            # Allow each logical dimension to round by a unit. A rotated or
            # cropped frame cannot safely be mapped by scaling alone.
            compatible = abs(width * h - height * w) <= width + height
            # Separate CLI invocations can address a replacement share. Keep
            # the identifier exactly representable by JSON readers.
            generation = secrets.randbelow(2**53 - 1) + 1 if compatible else None
            self.current = AttachedScreenshot(width, height, generation)
        return self.current

    def prepare(self, expected: int | None) -> AttachedScreenshot:
        if self.portal.size is None:
            raise ValueError(
                "The portal did not provide a usable monitor size. Cannot map pointer coordinates."
            )
        self.check_layout()
        with self._lock:
            current = self.current if self._live is not None else None
        if current is None:
            # Without a live stream the video size can change between commands.
            try:
                with capture_source(self.portal) as source:
                    with latest_sample(source, self.portal.stop, self.log) as frame:
                        current = self.observe(frame_size(frame))
            except InterruptedError:
                raise
            except (GLib.Error, OSError) as error:
                raise CaptureError(str(error)) from error
        self.check_current(current)
        if current.geometry_generation is None:
            raise ValueError(
                "Frame and portal dimensions disagree. Cannot safely scale pointer coordinates."
            )
        if expected is not None and expected != current.geometry_generation:
            raise ValueError(
                "Stale geometry generation. Take a new screenshot before sending pointer input."
            )
        return current

    def check_current(self, display: AttachedScreenshot) -> None:
        self.check_layout()
        # A format change reaches the sink before the worker pulls its frame.
        # Refuse input in that interval, including during a long drag.
        with self._lock:
            if self.current != display or (
                self._live is not None and not self._live.matches(display)
            ):
                raise ValueError(
                    "Display size changed. Check a new frame before sending input."
                )

    def check_layout(self) -> None:
        if self.portal.layout_changed.is_set():
            raise ValueError(
                "Monitor layout changed or cannot be monitored. Attach again from the desktop terminal."
            )


def open_destination(destination: Path) -> int:
    """Open an empty regular file. Failing here fails only this command."""
    failure = f"Cannot save screenshot to {destination}"
    try:
        # Without O_NONBLOCK, a FIFO would hold the input lock until it has a reader.
        output = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK, 0o666)
    except OSError as error:
        raise ValueError(f"{failure}: {error}") from None
    try:
        if stat.S_ISREG(os.fstat(output).st_mode):
            os.ftruncate(output, 0)
            return output
        reason = "not a regular file."
    except OSError as error:
        reason = str(error)
    with suppress(OSError):
        os.close(output)
    raise ValueError(f"{failure}: {reason}")


@contextmanager
def capture_source(portal: DesktopPortal) -> Generator[str]:
    # Capture lives in the runner: even SIGKILL closes every capture FD.
    descriptor = portal.capture_fd()
    try:
        yield f"pipewiresrc name=monitor fd={descriptor} path={portal.node}"
    finally:
        os.close(descriptor)


def save_screenshot(
    geometry: AttachedGeometry, destination: Path
) -> AttachedScreenshot:
    portal = geometry.portal
    output = open_destination(destination)
    try:
        with capture_source(portal) as source:
            frame = newest_frame(source, portal.stop, geometry.log)
        # Observe even if encoding or closing the destination later fails.
        info = geometry.observe(frame_size(frame))
        write_png(frame, output, portal.stop, geometry.log)
    except BaseException:
        # A close failure must not hide why the screenshot failed.
        with suppress(OSError):
            os.close(output)
        raise
    try:
        os.close(output)
    except OSError as error:
        # Network filesystems can report a failed write only here.
        raise ValueError(f"Could not write the screenshot: {error}") from None
    return info


# Mutter can hand a new PipeWire connection a frame left from an earlier one
# before its current frames, and sets no timestamps to tell them apart.
FRAME_SETTLE = 0.1
SCREENSHOT_TIMEOUT = 10


class CaptureError(RuntimeError):
    """Desktop capture failed, as closing the desktop portal can make it."""


def frame_size(frame: Gst.Sample) -> tuple[int, int]:
    return dimensions(frame.get_caps())


def dimensions(caps: Gst.Caps | None) -> tuple[int, int]:
    if caps is not None and not caps.is_empty():
        raw = caps.get_structure(0)
        has_width, width = raw.get_int("width")
        has_height, height = raw.get_int("height")
        if has_width and has_height and width > 0 and height > 0:
            return width, height
    raise CaptureError("Desktop frame has no usable dimensions.")


def write_png(frame: Gst.Sample, output: int, stop: Event, log: Path) -> None:
    """Write a captured frame to a descriptor."""
    encoder = Gst.parse_launch(
        "appsrc name=frame ! videoconvert ! pngenc snapshot=true ! fdsink name=sink"
    )
    assert isinstance(encoder, Gst.Bin)
    sink = encoder.get_by_name("sink")
    source_element = encoder.get_by_name("frame")
    assert sink is not None and source_element is not None
    sink.set_property("fd", output)
    with playing(encoder):
        source_element.emit("push-sample", frame)
        source_element.emit("end-of-stream")
        deadline = time.monotonic() + SCREENSHOT_TIMEOUT
        while not finished(encoder, sink, stop, log, deadline):
            pass


def newest_frame(source: str, stop: Event, log: Path) -> Gst.Sample:
    with latest_sample(source, stop, log) as frame:
        # Stopping the source may release the memory behind its buffers.
        buffer = frame.get_buffer()
        assert buffer is not None
        return Gst.Sample.new(buffer.copy_deep(), frame.get_caps(), None, None)


def capture_pipeline(
    source: str, *, mode: Literal["screenshot", "stream", "low-latency"] = "screenshot"
) -> tuple[Gst.Bin, Gst.Element]:
    # PipeWire can describe output transforms with image-orientation tags.
    # Apply them before measuring pixels for either viewing or pointer input.
    # Convert first because videoflip accepts fewer formats than PipeWire.
    # Streams ignore byte four, so a BGRA source can pass through unchanged.
    # Screenshots need opaque pixels even when the monitor supplies alpha.
    formats = "{BGRx,BGRA}" if mode != "screenshot" else "BGRx"
    pipeline = Gst.parse_launch(
        f"{source} ! videoconvert ! video/x-raw,format={formats} ! videoflip video-direction=auto ! "
        "appsink name=frames caps=video/x-raw sync=false max-buffers=1 drop=true "
        "enable-last-sample=false wait-on-eos=false"
    )
    assert isinstance(pipeline, Gst.Bin)
    monitor = pipeline.get_by_name("monitor")
    if monitor is not None and mode != "screenshot":
        # Without this, removing the link can look like an idle monitor.
        monitor.set_property("on-disconnect", "error")
        if mode == "low-latency":
            properties = Gst.Structure.new_empty("props")
            properties.set_value("node.latency", "1/60")
            monitor.set_property("stream-properties", properties)
    sink = pipeline.get_by_name("frames")
    assert sink is not None
    return pipeline, sink


@contextmanager
def latest_sample(source: str, stop: Event, log: Path) -> Generator[Gst.Sample]:
    """Borrow the newest frame seen within FRAME_SETTLE of the first one."""
    Gst.init(None)
    pipeline, sink = capture_pipeline(source)
    with playing(pipeline):
        frame, _ = settled_frame(
            pipeline, sink, stop, log, time.monotonic() + SCREENSHOT_TIMEOUT
        )
        yield frame


def settled_frame(
    pipeline: Gst.Bin,
    sink: Gst.Element,
    stop: Event,
    log: Path,
    deadline: float,
    *,
    subscribed: Callable[[], bool] | None = None,
) -> tuple[Gst.Sample, int]:
    while (frame := sink.emit("try-pull-sample", 50 * Gst.MSECOND)) is None:
        if subscribed is not None and not subscribed():
            raise InterruptedError(COMMAND_CANCELLED)
        if finished(pipeline, None, stop, log, deadline):
            frame = sink.emit("try-pull-sample", 0)
            if frame is None or subscribed is not None:
                raise CaptureError("Desktop capture ended before startup.")
            break
    received = time.monotonic_ns()
    if stop.wait(FRAME_SETTLE):
        raise InterruptedError(COMMAND_CANCELLED)
    newer = sink.emit("try-pull-sample", 0)
    if newer is not None:
        frame, received = newer, time.monotonic_ns()
    # A leftover frame is unsafe if the source failed while settling.
    if finished(pipeline, None, stop, log, deadline) and subscribed is not None:
        raise CaptureError("Desktop stream ended during startup.")
    assert isinstance(frame, Gst.Sample)
    return frame, received


@contextmanager
def playing(pipeline: Gst.Element) -> Generator[None]:
    try:
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise CaptureError("Could not start desktop capture.")
        yield
    finally:
        pipeline.set_state(Gst.State.NULL)


def finished(
    pipeline: Gst.Element,
    sink: Gst.Element | None,
    stop: Event,
    log: Path,
    deadline: float,
) -> bool:
    """Check for end of stream. Raise on failure, timeout, or stop."""
    if stop.is_set():
        raise InterruptedError(COMMAND_CANCELLED)
    if time.monotonic() >= deadline:
        raise CaptureError("Desktop capture timed out.")
    bus = pipeline.get_bus()
    assert bus is not None
    # Capture already waits for samples. Only encoding waits on the bus.
    timeout = 0 if sink is None else 50 * Gst.MSECOND
    message = bus.timed_pop_filtered(
        timeout, Gst.MessageType.EOS | Gst.MessageType.ERROR
    )
    if message is None:
        return False
    if message.type == Gst.MessageType.ERROR:
        error, detail = message.parse_error()
        if sink is not None and message.src == sink:
            # A full disk fails this command, not the desktop share, and the log
            # may be on that disk.
            raise ValueError(f"Could not write the screenshot: {error.message}")
        try:
            log.write_text(f"{error}\n{detail}\n", encoding="utf-8")
        except OSError as write_error:
            reason = write_error.strerror or write_error
            raise CaptureError(
                f"Desktop capture failed: {error.message} (could not write {log}: {reason})"
            ) from None
        raise CaptureError(f"Desktop capture failed. See {log}")
    return True


class DesktopSource:
    """Keep the latest native sample in the runner until a reader needs it."""

    def __init__(
        self,
        geometry: AttachedGeometry,
        pipeline: Gst.Bin,
        sink: Gst.Element,
        frame: Gst.Sample,
        received: int,
    ):
        self.geometry = geometry
        self.pipeline = pipeline
        self.sink = sink
        bus = pipeline.get_bus()
        assert bus is not None
        self.fd = bus.get_pollfd().fd
        self.next_poll = time.monotonic() + PERIOD
        self._update(frame, received)

    def _update(self, frame: Gst.Sample, received: int) -> None:
        width, height = frame_size(frame)
        size = width * height * 4
        if size > MAX_FRAME_BYTES:
            raise CaptureError("Frame exceeds 128 MiB. Share a smaller monitor.")
        buffer = frame.get_buffer()
        if buffer is None:
            raise CaptureError("Desktop frame has no buffer.")
        meta = GstVideo.buffer_get_video_meta(buffer)
        row = width * 4
        offset, stride = (meta.offset[0], meta.stride[0]) if meta else (0, row)
        last = offset + (height - 1) * stride
        if (
            abs(stride) < row
            or min(offset, last) < 0
            or max(offset, last) + row > buffer.get_size()
            or (meta is None and buffer.get_size() != size)
        ):
            raise CaptureError("Invalid desktop frame stride or buffer size.")
        self.offset = offset
        self.stride = stride
        self.buffer = buffer
        self.received_ns = received
        self.display = self.geometry.observe((width, height))

    def matches(self, display: AttachedScreenshot) -> bool:
        pad = self.sink.get_static_pad("sink")
        assert pad is not None
        return self.display == display and dimensions(pad.get_current_caps()) == (
            display.width,
            display.height,
        )

    def advance(self, readable: bool) -> bool:
        if readable and finished(
            self.pipeline,
            None,
            self.geometry.portal.stop,
            self.geometry.log,
            float("inf"),
        ):
            raise CaptureError("Desktop stream ended.")
        if time.monotonic() < self.next_poll:
            return False
        self.next_poll = time.monotonic() + PERIOD
        frame = self.sink.emit("try-pull-sample", 0)
        if frame is None:
            return False
        assert isinstance(frame, Gst.Sample)
        self._update(frame, time.monotonic_ns())
        return True

    def pixels(self) -> bytes:
        row = self.display.width * 4
        height = self.display.height
        if (
            self.offset == 0
            and self.stride == row
            and self.buffer.get_size() == row * height
        ):
            # Avoid extract_dup's intermediate allocation for packed frames.
            # The GI stubs omit the unpacked result and MapInfo.data.
            ok, mapping = cast(
                tuple[bool, Gst.MapInfo], self.buffer.map(Gst.MapFlags.READ)
            )
            if not ok:
                raise CaptureError("Could not map the desktop frame for reading.")
            try:
                return bytes(getattr(mapping, "data"))
            finally:
                self.buffer.unmap(mapping)
        if self.stride == row:
            return self.buffer.extract_dup(self.offset, row * height)
        # Publish only visible pixels, never allocator padding.
        return b"".join(
            self.buffer.extract_dup(self.offset + y * self.stride, row)
            for y in range(height)
        )

    def info(self, sequence: int) -> FrameInfo:
        return FrameInfo(
            sequence,
            None,
            self.received_ns,
            self.display.width,
            self.display.height,
            self.display.width * 4,
            cursor_may_be_embedded=True,
            format="BGRx",
            geometry_generation=self.display.geometry_generation,
        )
