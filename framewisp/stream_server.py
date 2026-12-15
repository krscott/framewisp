"""Serve independent pull requests from one headless capture worker."""

from __future__ import annotations

import array
import fcntl
import json
import os
import select
import socket
import termios
import time
from contextlib import suppress
from dataclasses import dataclass
from queue import Empty, Full, Queue
from threading import Event, Thread
from typing import TYPE_CHECKING

from framewisp.connection import HeadlessSessionMetadata, parse_request_fields, reply
from framewisp.recording import Recording
from framewisp.stream import MAX_MESSAGE, SEALS, FrameInfo

if TYPE_CHECKING:
    from framewisp.capture import Capture

MAX_SUBSCRIBERS = 8
PERIOD = 1 / 60


@dataclass(frozen=True)
class Request:
    after: int
    captured_after_ns: int
    deadline_ns: int | None

    @staticmethod
    def parse(message: bytes) -> Request:
        fields = parse_request_fields(message)
        if fields.keys() - {"after", "captured_after_ns", "deadline_ns"} or (
            "after" in fields and "captured_after_ns" in fields
        ):
            raise ValueError("Expected at most one stream condition")
        after = fields.get("after", 0)
        timestamp = fields.get("captured_after_ns", 0)
        deadline = fields.get("deadline_ns")
        if (
            type(after) is not int
            or type(timestamp) is not int
            or deadline is not None
            and type(deadline) is not int
            or not all(0 <= n < 2**63 for n in (after, timestamp, deadline or 0))
        ):
            raise ValueError("Expected nonnegative sequence and monotonic nanoseconds")
        return Request(after, timestamp, deadline)


@dataclass
class Subscriber:
    connection: socket.socket
    starting: bool = True
    partial: bytes = b""
    pending: Request | None = None

    def receive(self) -> None:
        chunk = self.connection.recv(MAX_MESSAGE - len(self.partial))
        if not chunk:
            raise ConnectionError("Subscriber disconnected")
        # An unread reply pins its sealed frame in the Unix socket queue.
        # Even a reader that keeps writing must never queue a history of frames.
        queued = array.array("i", [0])
        fcntl.ioctl(self.connection, termios.TIOCOUTQ, queued)
        if self.pending is not None or queued[0]:
            raise ValueError("Read each stream reply before requesting another")
        self.partial += chunk
        if b"\n" in self.partial:
            if self.partial.index(b"\n") != len(self.partial) - 1:
                raise ValueError("Send one stream request at a time")
            self.pending = Request.parse(self.partial)
            self.partial = b""
        elif len(self.partial) >= MAX_MESSAGE:
            raise ValueError("Stream request too large")

    def send(self, data: dict[str, object] | None, fd: int | None = None) -> None:
        message = (json.dumps({"data": data, "error": None}) + "\n").encode()
        try:
            sent = (
                self.connection.send(message)
                if fd is None
                else socket.send_fds(self.connection, [message], [fd])
            )
        except OSError as error:
            raise ConnectionError(str(error)) from error
        if sent != len(message):
            raise ConnectionError("Subscriber stopped reading")
        self.pending = None

    def close(self, error: str | None = None) -> None:
        with self.connection:
            if error:
                with suppress(OSError):
                    reply(self.connection, error=error)


def publish(source: Capture) -> int:
    """Copy once on first demand. Sending the same fd shares the sealed pages."""
    fd = os.memfd_create("framewisp-frame", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        if os.pwrite(fd, source.pixels, 0) != len(source.pixels):
            raise OSError("Incomplete frame copy")
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, SEALS)
        return fd
    except BaseException:
        os.close(fd)
        raise


class StreamServer:
    """The runner submits sockets. Only the worker touches Wayland or readers."""

    def __init__(self, session: HeadlessSessionMetadata, recording: Recording):
        self.session = session
        self.recording = recording
        self._incoming: Queue[socket.socket] = Queue(MAX_SUBSCRIBERS)
        self._stop = Event()
        self._worker: Thread | None = None
        self._read, self._write = socket.socketpair()

    def subscribe(self, connection: socket.socket) -> None:
        if self._worker is None:
            worker = Thread(target=self._run, name="framewisp-stream", daemon=True)
            try:
                worker.start()
            except RuntimeError as failure:
                with connection:
                    reply(
                        connection, error=f"Cannot start display streaming: {failure}"
                    )
                return
            self._worker = worker
        try:
            self._incoming.put_nowait(connection)
        except Full:
            reply(connection, error="Too many pending subscriptions")
            connection.close()
        else:
            self._write.send(b"+")

    def close(self) -> None:
        self._stop.set()
        self._write.close()
        if self._worker is not None:
            self._worker.join()
        self._read.close()
        while True:
            try:
                self._incoming.get_nowait().close()
            except Empty:
                return

    def _accept(self, readers: dict[socket.socket, Subscriber]) -> None:
        connection = self._incoming.get_nowait()
        connection.setblocking(False)
        reader = Subscriber(connection)
        if len(readers) >= MAX_SUBSCRIBERS:
            reader.close(f"At most {MAX_SUBSCRIBERS} display subscriptions per session")
            return
        readers[connection] = reader

    def _run(self) -> None:
        while self._read.recv(1) and not self._stop.is_set():
            readers: dict[socket.socket, Subscriber] = {}
            self._accept(readers)
            error = "Session stopped"
            try:
                # Load the Wayland bindings only for a headless subscription.
                from framewisp.capture import capture

                with capture(self.session, self._stop) as source:
                    self._serve(source, readers)
            except Exception as failure:
                # A broken capture must never tear down the session.
                if not self._stop.is_set():
                    error = f"Cannot stream the headless display ({type(failure).__name__}): {failure}"
            finally:
                for reader in readers.values():
                    reader.close(error)

    def _serve(self, source: Capture, readers: dict[socket.socket, Subscriber]) -> None:
        display = source.display
        wayland = display.get_fd()
        sequence = 1
        next_request = time.monotonic() + PERIOD
        info = self._info(source, sequence)
        published: int | None = None
        try:
            while readers and not self._stop.is_set():
                now = time.monotonic()
                if not source.pending and now >= next_request:
                    source.request()
                    next_request = now + PERIOD
                delay = None if source.pending else max(0.0, next_request - now)
                for connection, reader in list(readers.items()):
                    try:
                        if reader.starting:
                            reader.send({"ready": True})
                            reader.starting = False
                        request = reader.pending
                        if request is None:
                            continue
                        if (
                            sequence > request.after
                            and info.captured_ns > request.captured_after_ns
                        ):
                            if published is None:
                                published = publish(source)
                            reader.send(vars(info), published)
                        elif request.deadline_ns is not None:
                            remaining = (
                                request.deadline_ns - time.monotonic_ns()
                            ) / 1e9
                            if remaining <= 0:
                                reader.send(None)
                            else:
                                delay = min(
                                    remaining, delay if delay is not None else 86400
                                )
                    except ConnectionError:
                        readers.pop(connection).close()
                if not readers:
                    return
                readable, _, _ = select.select(
                    [self._read, wayland, *readers], [], [], delay
                )
                if wayland in readable:
                    display.read()
                    display.dispatch()
                    if source.complete():
                        if published is not None:
                            os.close(published)
                            published = None
                        sequence += 1
                        info = self._info(source, sequence)
                for connection in list(readers):
                    if connection in readable:
                        try:
                            readers[connection].receive()
                        except (OSError, ValueError) as failure:
                            readers.pop(connection).close(str(failure))
                if self._read in readable:
                    if not self._read.recv(1):
                        return
                    self._accept(readers)
        finally:
            if published is not None:
                os.close(published)

    def _info(self, source: Capture, sequence: int) -> FrameInfo:
        return FrameInfo(
            sequence,
            source.captured_ns,
            source.received_ns,
            source.width,
            source.height,
            source.width * 4,
            cursor_may_be_embedded=self.recording.cursor_may_be_embedded,
            format="BGRx",
            geometry_generation=1,
        )
