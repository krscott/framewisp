"""Serve independent pull requests from one capture worker."""

from __future__ import annotations

import array
import fcntl
import json
import mmap
import os
import select
import socket
import termios
import time
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING, Protocol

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
    captured_after_ns: int | None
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
        return Request(
            after, timestamp if "captured_after_ns" in fields else None, deadline
        )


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


class Source(Protocol):
    """One worker owns the source. Poll on fd readiness or at next_poll."""

    fd: int

    @property
    def next_poll(self) -> float | None: ...

    def advance(self, readable: bool) -> bool: ...
    def info(self, sequence: int) -> FrameInfo: ...
    def pixels(self) -> bytes | mmap.mmap: ...


class HeadlessSource:
    def __init__(self, source: Capture, recording: Recording):
        self.source = source
        self.recording = recording
        self.fd = source.display.get_fd()
        self._due = time.monotonic() + PERIOD

    @property
    def next_poll(self) -> float | None:
        return None if self.source.pending else self._due

    def advance(self, readable: bool) -> bool:
        if readable:
            self.source.display.read()
            self.source.display.dispatch()
            if self.source.complete():
                return True
        now = time.monotonic()
        if not self.source.pending and now >= self._due:
            self.source.request()
            # Keep a fixed cadence across small scheduling delays, without
            # trying to make up for missed frames after an idle interval.
            self._due = (self._due if now - self._due < PERIOD else now) + PERIOD
        return False

    def pixels(self) -> mmap.mmap:
        return self.source.pixels

    def info(self, sequence: int) -> FrameInfo:
        source = self.source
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


def publish(source: Source) -> int:
    """Copy once on first demand. Sending the same fd shares the sealed pages."""
    fd = os.memfd_create("framewisp-frame", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        pixels = source.pixels()
        if os.pwrite(fd, pixels, 0) != len(pixels):
            raise OSError("Incomplete frame copy")
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, SEALS)
        return fd
    except BaseException:
        os.close(fd)
        raise


class StreamServer:
    """The runner submits sockets. Only the worker handles capture and readers."""

    @classmethod
    def headless(
        cls, session: HeadlessSessionMetadata, recording: Recording
    ) -> StreamServer:
        stop = Event()

        @contextmanager
        def open_source(_subscribed: Callable[[], bool]) -> Generator[HeadlessSource]:
            # Load the Wayland bindings only for a headless subscription.
            from framewisp.capture import capture

            with capture(session, stop) as source:
                yield HeadlessSource(source, recording)

        return cls(open_source, stop)

    def __init__(
        self,
        open_source: Callable[[Callable[[], bool]], AbstractContextManager[Source]],
        stop: Event,
    ):
        self._open_source = open_source
        self._lock = Lock()
        self._incoming: Queue[socket.socket] = Queue(MAX_SUBSCRIBERS)
        self._stop = stop
        self._worker: Thread | None = None
        self._read, self._write = socket.socketpair()

    def subscribe(self, connection: socket.socket) -> None:
        # Attached commands arrive on independent threads, including during stop.
        with self._lock:
            if self._stop.is_set():
                connection.close()
                return
            self._submit(connection)

    def _submit(self, connection: socket.socket) -> None:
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

    def close(self, *, timeout: float | None = None) -> None:
        self._stop.set()
        with self._lock:
            self._write.close()
        if self._worker is None:
            self._read.close()
        else:
            self._worker.join(timeout=timeout)

    def _discard_pending(self) -> None:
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
        with self._read:
            while not self._stop.is_set() and self._read.recv(1):
                if not self._stop.is_set():
                    self._stream()
            with self._lock:
                self._discard_pending()

    def _stream(self) -> None:
        # Drop the source and its last buffer before waiting for a new reader.
        readers: dict[socket.socket, Subscriber] = {}
        self._accept(readers)

        def subscribed() -> bool:
            if self._stop.is_set():
                return False
            # Before ready, readability means EOF or a premature request.
            for connection in select.select(list(readers), [], [], 0)[0]:
                readers.pop(connection).close("Wait for the stream to be ready")
            # Join an ongoing startup, but never let a replacement inherit
            # an abandoned attempt and its deadline.
            if not readers:
                return False
            with suppress(BlockingIOError):
                for _ in self._read.recv(MAX_SUBSCRIBERS, socket.MSG_DONTWAIT):
                    self._accept(readers)
            return True

        error = "Session stopped"
        try:
            if not subscribed():
                return
            with self._open_source(subscribed) as source:
                self._serve(source, readers)
        except Exception as failure:
            # A broken capture must never tear down the session.
            if not self._stop.is_set():
                error = (
                    f"Cannot stream the display ({type(failure).__name__}): {failure}"
                )
        finally:
            for reader in readers.values():
                reader.close(error)

    def _serve(self, source: Source, readers: dict[socket.socket, Subscriber]) -> None:
        info = source.info(1)
        readable_source = False
        published: int | None = None
        try:
            while readers and not self._stop.is_set():
                if source.advance(readable_source):
                    if published is not None:
                        os.close(published)
                        published = None
                    info = source.info(info.sequence + 1)
                due = source.next_poll
                for connection, reader in list(readers.items()):
                    try:
                        if reader.starting:
                            reader.send({"ready": True})
                            reader.starting = False
                        request = reader.pending
                        if request is None:
                            continue
                        timestamp = request.captured_after_ns
                        if timestamp is not None and info.captured_ns is None:
                            readers.pop(connection).close(
                                "Capture time unavailable. Use after instead."
                            )
                            continue
                        if info.sequence > request.after and (
                            timestamp is None
                            or (
                                info.captured_ns is not None
                                and info.captured_ns > timestamp
                            )
                        ):
                            if published is None:
                                published = publish(source)
                            if self._stop.is_set():
                                return
                            reader.send(vars(info), published)
                        elif request.deadline_ns is not None:
                            if request.deadline_ns <= time.monotonic_ns():
                                reader.send(None)
                            else:
                                deadline = request.deadline_ns / 1e9
                                due = deadline if due is None else min(due, deadline)
                    except ConnectionError:
                        readers.pop(connection).close()
                if not readers or self._stop.is_set():
                    return
                # Publishing a large frame can consume most of a refresh period.
                # Only sleep for the time left after serving all the readers.
                delay = (
                    None
                    if due is None
                    else min(86400, max(0.0, due - time.monotonic()))
                )
                waiting: list[socket.socket | int] = [self._read, source.fd, *readers]
                readable, _, _ = select.select(waiting, [], [], delay)
                readable_source = source.fd in readable
                if self._stop.is_set():
                    return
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
