"""Pull immutable display frames over a dedicated session connection."""

from __future__ import annotations

import array
import fcntl
import json
import math
import mmap
import os
import socket
import sys
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Literal, cast

from framewisp.connection import (
    DesktopSessionMetadata,
    SessionMetadata,
    parse_request_fields,
    teaching_refusal,
)
from framewisp.errors import SessionError

MAX_FRAME_BYTES = 128 * 1024 * 1024
MAX_MESSAGE = 4096
STARTUP_SECONDS = 10
SEALS = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL


@dataclass(frozen=True)
class FrameInfo:
    sequence: int
    captured_ns: int | None
    received_ns: int
    width: int
    height: int
    stride: int
    cursor_may_be_embedded: bool
    format: Literal["BGRx"]
    geometry_generation: int | None

    def __post_init__(self) -> None:
        for value in (
            self.sequence,
            self.received_ns,
            self.width,
            self.height,
            self.stride,
        ):
            if type(value) is not int or value <= 0:
                raise ValueError("Expected positive integer frame metadata")
        if (
            (
                self.captured_ns is not None
                and (
                    type(self.captured_ns) is not int
                    or not 0 < self.captured_ns <= self.received_ns
                )
            )
            or (
                self.geometry_generation is not None
                and (
                    type(self.geometry_generation) is not int
                    or self.geometry_generation <= 0
                )
            )
            or self.format != "BGRx"
            or self.stride != self.width * 4
            or self.stride * self.height > MAX_FRAME_BYTES
            or type(self.cursor_may_be_embedded) is not bool
        ):
            raise ValueError("Invalid frame metadata")


@dataclass(frozen=True, kw_only=True)
class Frame(FrameInfo):
    """A read-only view. Keeping even a slice keeps its pixels alive."""

    pixels: memoryview = field(repr=False, compare=False)
    subscription: object = field(repr=False)


@contextmanager
def _response(connection: socket.socket) -> Generator[tuple[object, int | None]]:
    # SCM_RIGHTS can arrive with just the first byte of a stream reply.
    with ExitStack() as stack:
        message = bytearray()
        descriptors = array.array("i")
        while b"\n" not in message:
            data, ancillary, flags, _ = connection.recvmsg(
                MAX_MESSAGE - len(message),
                socket.CMSG_LEN(descriptors.itemsize),
                socket.MSG_CMSG_CLOEXEC,
            )
            for level, kind, payload in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    descriptors.frombytes(payload)
                    stack.callback(os.close, descriptors[-1])
            if flags & socket.MSG_CTRUNC or len(descriptors) > 1:
                raise ValueError("Unexpected frame descriptors")
            if not data:
                raise SessionError(
                    "Display stream disconnected. Open a new subscription."
                )
            message.extend(data)
            if len(message) >= MAX_MESSAGE and b"\n" not in message:
                raise ValueError("Oversized stream reply")
        # A terminal capture error can arrive in the same read as the ready
        # or timeout reply. Preserve the cause when both lines are complete.
        lines = bytes(message).split(b"\n")
        reply = parse_request_fields(lines[-2])
        if reply["error"] is not None:
            raise SessionError(str(reply["error"]))
        if len(lines) != 2 or lines[-1]:
            raise ValueError("Unexpected data after stream reply")
        yield reply["data"], descriptors[0] if descriptors else None


def _deadline(timeout: float | None) -> int | None:
    if timeout is None:
        return None
    if (
        type(timeout) not in (int, float)
        or not 0 <= timeout <= 2**31 - 1
        or not math.isfinite(timeout)
    ):
        raise ValueError("Use a finite, nonnegative timeout in seconds")
    return time.monotonic_ns() + int(timeout * 1e9)


class Stream:
    """One synchronous subscription. Close from any thread to interrupt a wait."""

    def __init__(self, connection: socket.socket, size: tuple[int, int] | None):
        self._connection = connection
        self._size = size
        self._subscription = object()
        self._reading = Lock()

    def close(self) -> None:
        with suppress(OSError):
            self._connection.shutdown(socket.SHUT_RDWR)
        self._connection.close()

    def latest(self) -> Frame:
        """Return the newest frame, even if already seen."""
        frame = self._request({}, 0)
        if frame is None:
            self.close()
            raise SessionError("Display stream returned no latest frame")
        return frame

    def after(self, frame: Frame, *, timeout: float | None = None) -> Frame | None:
        """Wait for a later sequence on this subscription, or return None on timeout."""
        if getattr(frame, "subscription", None) is not self._subscription:
            raise ValueError("Use a frame from this subscription")
        return self._request({"after": frame.sequence}, timeout)

    def captured_after(
        self, timestamp_ns: int, *, timeout: float | None = None
    ) -> Frame | None:
        """Wait for presentation strictly after a monotonic timestamp in nanoseconds."""
        if self._size is None:
            raise ValueError(
                "Attached capture time is unknown. Use after(frame) and verify the pixels."
            )
        if type(timestamp_ns) is not int or not 0 <= timestamp_ns < 2**63:
            raise ValueError("Use nonnegative monotonic nanoseconds")
        return self._request({"captured_after_ns": timestamp_ns}, timeout)

    def _request(
        self, condition: dict[str, int], timeout: float | None
    ) -> Frame | None:
        deadline = _deadline(timeout)
        if not self._reading.acquire(blocking=False):
            raise ValueError("Only one request at a time per subscription")
        try:
            connection = self._connection
            connection.settimeout(
                None if timeout is None else timeout + STARTUP_SECONDS
            )
            # A capture error may already be waiting on a closed connection.
            with suppress(BrokenPipeError):
                connection.sendall(
                    (json.dumps(dict(condition, deadline_ns=deadline)) + "\n").encode()
                )
            with _response(connection) as (data, fd):
                if (
                    data is None
                    and fd is None
                    and deadline is not None
                    and time.monotonic_ns() >= deadline
                ):
                    return None
                if not isinstance(data, dict) or fd is None:
                    raise ValueError("Expected a frame and one descriptor")
                fields = cast(dict[str, Any], data)
                info = FrameInfo(**fields)
                if self._size is None:
                    if info.captured_ns is not None or not info.cursor_may_be_embedded:
                        raise ValueError("Invalid attached frame metadata")
                elif (
                    (info.width, info.height) != self._size
                    or info.geometry_generation != 1
                    or info.captured_ns is None
                    or info.captured_ns <= condition.get("captured_after_ns", 0)
                ):
                    raise ValueError("Invalid headless frame metadata")
                if info.sequence <= condition.get("after", 0):
                    raise ValueError("Frame does not match the request")
                size = info.height * info.stride
                if (
                    fcntl.fcntl(fd, fcntl.F_GET_SEALS) & SEALS != SEALS
                    or os.fstat(fd).st_size != size
                ):
                    raise ValueError("Expected a sealed frame of the advertised size")
                # Retained views need the mapping alone. Older Python versions
                # always duplicate the fd for mmap.size() and mmap.resize().
                if sys.version_info >= (3, 13):
                    mapping = mmap.mmap(
                        fd, size, access=mmap.ACCESS_READ, trackfd=False
                    )
                else:
                    mapping = mmap.mmap(fd, size, access=mmap.ACCESS_READ)
                pixels = memoryview(mapping)
                return Frame(**fields, pixels=pixels, subscription=self._subscription)
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
            self.close()
            raise SessionError(f"Cannot read display stream: {error}") from error
        except BaseException:
            # An interrupted request may still have a reply in flight.
            self.close()
            raise
        finally:
            self._reading.release()


@contextmanager
def subscribe(session: SessionMetadata) -> Generator[Stream]:
    size = None
    request: dict[str, object] = {"command": "stream"}
    if isinstance(session, DesktopSessionMetadata):
        if session.kind == "teaching":
            raise SessionError(teaching_refusal("stream"))
        request.update(share_token=session.share_token, parameters={})
    else:
        request["session_directory"] = str(session.session_directory)
        size = session.width, session.height
    with socket.socket(socket.AF_UNIX) as connection:
        try:
            connection.settimeout(STARTUP_SECONDS)
            connection.connect(str(session.command_socket))
            connection.sendall((json.dumps(request) + "\n").encode())
            with _response(connection) as (data, fd):
                if data != {"ready": True} or fd is not None:
                    raise ValueError("Invalid stream handshake")
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise SessionError(f"Cannot open display stream: {error}") from error
        stream = Stream(connection, size)
        try:
            yield stream
        finally:
            stream.close()
