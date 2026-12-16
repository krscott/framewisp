"""Headless display subscriptions and their wire contract."""

import fcntl
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import NoReturn

import pytest
from PIL import Image

from framewisp.capture import capture
from framewisp.client import Client, read_session
from framewisp.connection import (
    COMMAND_PROTOCOL,
    HeadlessSessionMetadata,
    session_command,
)
from framewisp.errors import SessionError
from framewisp.stream import SEALS, Frame, FrameInfo, Stream
from framewisp.stream_server import MAX_SUBSCRIBERS, Request, StreamServer, Subscriber


@pytest.fixture
def private_display(tmp_path: Path) -> Iterator[HeadlessSessionMetadata]:
    directory = tmp_path / "session"
    target = Path(__file__).parents[1] / "docs" / "latency_target.py"
    with subprocess.Popen(
        [
            "framewisp",
            str(directory),
            "run",
            "--width",
            "640",
            "--height",
            "360",
            "--",
            sys.executable,
            str(target),
            "21845",
        ]
    ) as runner:
        try:
            deadline = time.monotonic() + 20
            while not (directory / "session.json").exists():
                assert runner.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            metadata = read_session(directory)
            assert isinstance(metadata, HeadlessSessionMetadata)
            yield metadata
            if (directory / "session.json").exists():
                # R-STREAM-1: all contexts are closed, even if views survive.
                deadline = time.monotonic() + 3
                maps = Path(f"/proc/{runner.pid}/maps")
                while "memfd:framewisp-capture" in maps.read_text():
                    assert (
                        time.monotonic() < deadline
                    ), "Capture still running without subscribers"
                    time.sleep(0.01)
        finally:
            if (directory / "session.json").exists():
                runner.terminate()
            try:
                assert runner.wait(timeout=20) == 0
            except subprocess.TimeoutExpired:
                runner.kill()
                raise


def image(frame: Frame) -> Image.Image:
    return Image.frombytes(
        "RGB", (frame.width, frame.height), frame.pixels, "raw", "BGRX"
    )


def counter(stream: Stream, expected: int) -> Frame:
    deadline = time.monotonic() + 5
    frame = stream.latest()
    while True:
        actual = sum(
            1 << i
            for i in range(16)
            if frame.pixels[180 * frame.stride + 4 * (20 + 40 * i)] > 127
        )
        if actual == expected:
            return frame
        assert time.monotonic() < deadline, actual
        following = stream.after(frame, timeout=5)
        assert following is not None, actual
        frame = following


# R-STREAM-1, R-STREAM-2, R-STREAM-3, R-STREAM-4
@pytest.mark.integration
def test_shared_display_and_retained_pixels(
    private_display: HeadlessSessionMetadata,
) -> None:
    client = Client(private_display.session_directory)
    with client.stream() as first, client.stream() as second:
        before = counter(first, 21845)
        assert (
            before.width,
            before.height,
            before.stride,
            before.format,
            before.geometry_generation,
        ) == (640, 360, 2560, "BGRx", 1)
        assert before.captured_ns is not None
        assert 0 < before.captured_ns <= before.received_ns <= time.monotonic_ns()
        assert before.pixels.readonly
        saved = before.pixels[:]
        original = bytes(saved)
        with pytest.raises(TypeError):
            saved[0] = 0
        other = second.latest()
        assert (before.sequence, before.received_ns) == (
            other.sequence,
            other.received_ns,
        )
        with pytest.raises(ValueError, match="subscription"):
            second.after(before, timeout=0)
        assert first.after(before, timeout=0.1) is None
        assert first.captured_after(before.captured_ns, timeout=0) is None
        assert first.captured_after(before.captured_ns - 1, timeout=0) == before
        click = time.monotonic_ns()
        client.click(320, 180)
        changed = second.captured_after(click, timeout=3)
        assert (
            changed and changed.captured_ns is not None and changed.captured_ns > click
        )
        assert counter(first, 21846).sequence > before.sequence
        for i in range(3):
            client.click(320, 180)
            counter(first, 21847 + i)
        latest = second.after(other, timeout=0)
        assert latest and latest.sequence >= before.sequence + 4
        del before
        with pytest.raises(ValueError):
            first.captured_after(-1)
        with pytest.raises(ValueError):
            second.after(latest, timeout=float("nan"))
    with pytest.raises(SessionError):
        second.latest()
    with client.stream() as replacement:
        with pytest.raises(ValueError, match="subscription"):
            replacement.after(other)
    session_command(private_display, "stop", timeout=10)
    assert bytes(saved) == original


# R-STREAM-1, R-STREAM-4, R-STREAM-5
@pytest.mark.integration
def test_slow_and_waiting_readers(private_display: HeadlessSessionMetadata) -> None:
    client = Client(private_display.session_directory)
    with ExitStack() as stack:
        streams = [stack.enter_context(client.stream()) for _ in range(MAX_SUBSCRIBERS)]
        with pytest.raises(SessionError, match="8"), client.stream():
            pytest.fail("extra subscriber admitted")
        first, second = streams[:2]
        counter(first, 21845)
        with ThreadPoolExecutor() as pool:
            wait = pool.submit(first.captured_after, 2**63 - 1, timeout=5)
            try:
                client.click(320, 180)
                counter(second, 21846)
                assert not wait.done()
                with pytest.raises(ValueError, match="one request"):
                    first.latest()
            finally:
                first.close()
            with pytest.raises(SessionError):
                wait.result(timeout=2)
            waiting = pool.submit(second.captured_after, 2**63 - 1, timeout=5)
            session_command(private_display, "stop", timeout=10)
            with pytest.raises(SessionError):
                waiting.result(timeout=2)


# R-STREAM-6
@pytest.mark.integration
def test_recording_cursor(
    private_display: HeadlessSessionMetadata, tmp_path: Path
) -> None:
    client = Client(private_display.session_directory)
    with client.stream() as stream:
        counter(stream, 21845)
        client.click(320, 180)
        before = counter(stream, 21846)
        assert before.cursor_may_be_embedded is False
        assert image(before).getcolors(3) is not None
        clip = tmp_path / "clip.mp4"
        session_command(private_display, "record-start", clip, timeout=15)
        client.click(320, 180)
        during = counter(stream, 21847)
        assert during.cursor_may_be_embedded is True
        assert image(during).getcolors(3) is None
        session_command(private_display, "record-stop", timeout=30)
        assert clip.stat().st_size
        client.click(320, 180)
        after = counter(stream, 21848)
        assert after.cursor_may_be_embedded is True
        assert image(after).getcolors(5) is not None


# R-STREAM-1, R-STREAM-5, R-CONTROL-1, R-LIFE-6
@pytest.mark.integration
def test_bad_reader_isolated(private_display: HeadlessSessionMetadata) -> None:
    client = Client(private_display.session_directory)
    with client.stream() as stream:
        counter(stream, 21845)
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(5)
            peer.connect(str(private_display.command_socket))
            request = dict(
                command="stream",
                session_directory=str(private_display.session_directory),
            )
            peer.sendall((json.dumps(request) + "\n").encode())
            assert json.loads(peer.recv(4096))["data"]["ready"]
            # Both requests must refer to one sealed file for the same sequence.
            identities: set[int] = set()
            for _ in range(2):
                peer.sendall(b"{}\n")
                data, descriptors, _, _ = socket.recv_fds(peer, 4096, 1)
                assert len(descriptors) == 1
                with os.fdopen(descriptors[0], "rb") as pixels:
                    identities.add(os.fstat(pixels.fileno()).st_ino)
                    assert (
                        json.loads(data)["data"]["sequence"] == stream.latest().sequence
                    )
            assert len(identities) == 1
            peer.sendall(b'{"after":')
            client.click(320, 180)
            counter(stream, 21846)
            peer.sendall(b"true}\n")
            assert json.loads(peer.recv(4096))["error"]
        assert stream.latest().pixels.readonly
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(5)
            peer.connect(str(private_display.command_socket))
            peer.sendall(b'{"command":"stream","session_directory":"/wrong"}\n')
            assert "different session" in json.loads(peer.recv(4096))["error"]


# R-STREAM-4, R-CONTROL-3
@pytest.mark.parametrize("kind", ["teaching", "attached", "old"])
def test_refused_before_connect(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "session.json"
    metadata = dict(
        kind="headless",
        command_protocol=COMMAND_PROTOCOL,
        accessibility_bus="private",
        command_socket=str(tmp_path / "absent"),
        runtime_directory=str(tmp_path),
        wayland_display="wayland-1",
        width=640,
        height=360,
        x11_display=None,
        clip_destination=None,
    )
    path.write_text(json.dumps(metadata))
    client = Client(tmp_path)
    if kind == "old":
        metadata.update(command_protocol=COMMAND_PROTOCOL - 1)
    else:
        metadata.update(kind=kind, share_token="share")
    path.write_text(json.dumps(metadata))
    with pytest.raises(SessionError, match="protocol|share changed"), client.stream():
        pytest.fail("opened incompatible subscription")
    if kind == "teaching":
        with pytest.raises(SessionError, match="teaching"), Client(tmp_path).stream():
            pytest.fail("opened desktop subscription")


# R-STREAM-2, R-STREAM-5
@pytest.mark.parametrize(
    "fault",
    [
        "short",
        "unsealed",
        "missing",
        "extra",
        "size",
        "clock",
        "format",
        "geometry_generation",
        "invalid",
        "eof",
    ],
)
def test_broken_transport(fault: str) -> None:
    client, server = socket.socketpair()
    info = FrameInfo(1, 2, 3, 1, 1, 4, False, "BGRx", 1)
    if fault == "size":
        info = replace(info, width=2, stride=8)
    fields = vars(info).copy()
    if fault in ("format", "geometry_generation"):
        fields.pop(fault)
    if fault == "clock":
        fields["captured_ns"] = 4
    message = (json.dumps(dict(data=fields, error=None)) + "\n").encode()
    with (
        client,
        server,
        os.fdopen(os.memfd_create("sample", os.MFD_ALLOW_SEALING), "wb") as backing,
    ):
        fd = backing.fileno()
        os.write(fd, b"abc" if fault == "short" else b"abcd")
        if fault != "unsealed":
            fcntl.fcntl(fd, fcntl.F_ADD_SEALS, SEALS)
        if fault == "eof":
            server.close()
        else:
            fds = [] if fault == "missing" else [fd, fd] if fault == "extra" else [fd]
            socket.send_fds(server, [b"!\n" if fault == "invalid" else message], fds)
        stream = Stream(client, (1, 1))
        with pytest.raises(SessionError):
            stream.latest()
        assert client.fileno() == -1


@pytest.mark.parametrize(
    "bad",
    [
        b'{"after":true}',
        b'{"after":-1}',
        b'{"captured_after_ns":0,"after":1}',
        b'{"deadline_ns":"oops"}',
        b'{"future":0}',
    ],
)
def test_invalid_wait(bad: bytes) -> None:
    with pytest.raises(ValueError):
        Request.parse(bad)


# R-STREAM-1, R-STREAM-5
@pytest.mark.integration
def test_observe_during_input(private_display: HeadlessSessionMetadata) -> None:
    client = Client(private_display.session_directory)
    with client.stream() as stream:
        counter(stream, 21845)
        # Hold the input worker in a second action after the first one paints.
        batch = dict(
            command="batch",
            session_directory=str(private_display.session_directory),
            parameters={
                "steps": [
                    {"action": "click", "x": 320, "y": 180},
                    {"action": "move", "x": 500, "y": 180, "move_duration": 10},
                ]
            },
        )
        with socket.socket(socket.AF_UNIX) as pending:
            pending.connect(str(private_display.command_socket))
            pending.sendall((json.dumps(batch) + "\n").encode())
            counter(stream, 21846)
            pending.setblocking(False)
            with pytest.raises(BlockingIOError):
                pending.recv(1)
        client.click(320, 180)
        counter(stream, 21847)


# R-STREAM-5
def test_frame_bound_before_connect(tmp_path: Path) -> None:
    metadata = HeadlessSessionMetadata(
        tmp_path,
        tmp_path / "absent",
        tmp_path,
        "private",
        "wayland-1",
        8192,
        4097,
        None,
        None,
    )
    with pytest.raises(ValueError, match="128 MiB"), capture(metadata, Event()):
        pytest.fail("oversized frame")


# R-STREAM-5
@pytest.mark.integration
def test_resize_ends_stream_only(private_display: HeadlessSessionMetadata) -> None:
    client = Client(private_display.session_directory)
    (ipc,) = private_display.runtime_directory.glob("sway-ipc.*.sock")

    def resize(width: int) -> None:
        subprocess.run(
            ["swaymsg", "-s", str(ipc), "output", "HEADLESS-1", "mode", f"{width}x360"],
            check=True,
            timeout=5,
        )

    with client.stream() as stream:
        counter(stream, 21845)
        resize(800)
        with pytest.raises(SessionError):
            stream.captured_after(time.monotonic_ns(), timeout=3)
    with pytest.raises(SessionError, match="640x360"), client.stream():
        pytest.fail("opened with stale dimensions")
    resize(640)
    with client.stream() as restored:
        counter(restored, 21845)
        client.click(320, 180)
        counter(restored, 21846)


# R-STREAM-1, R-STREAM-5
@pytest.mark.parametrize("overlap", [True, False])
def test_share_startup_only_while_subscribed(overlap: bool) -> None:
    first, initial = socket.socketpair()
    second, incoming = socket.socketpair()
    attempts = 0

    def open_source(subscribed: Callable[[], bool]) -> NoReturn:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if not overlap:
                first.close()
            streams.subscribe(incoming)
            subscribed()
            first.close()
            if not subscribed():
                raise InterruptedError
        raise RuntimeError(f"failure on attempt {attempts}")

    streams = StreamServer(open_source, Event())
    with first, second:
        try:
            streams.subscribe(initial)
            second.settimeout(2)
            expected = 1 if overlap else 2
            assert (
                f"failure on attempt {expected}"
                in json.loads(second.recv(4096))["error"]
            )
        finally:
            streams.close()


def test_capture_error_queued_after_timeout() -> None:
    client, server = socket.socketpair()
    with client, server:
        server.sendall(
            b'{"data":null,"error":null}\n' b'{"data":null,"error":"Capture stopped"}\n'
        )
        with pytest.raises(SessionError, match="Capture stopped"):
            Stream(client, (1, 1)).captured_after(1, timeout=0)


@pytest.mark.parametrize("timeout", [None, 30])
def test_wait_cannot_time_out_early(timeout: float | None) -> None:
    client, server = socket.socketpair()
    with client, server:
        server.sendall(b'{"data":null,"error":null}\n')
        with pytest.raises(SessionError):
            Stream(client, (1, 1)).captured_after(1, timeout=timeout)


# R-STREAM-1
def test_no_queued_frame_history() -> None:
    peer, connection = socket.socketpair()
    with peer, connection:
        reader = Subscriber(connection)
        peer.sendall(b"{}\n")
        reader.receive()
        reader.send({"sequence": 1})
        peer.sendall(b"{}\n")
        with pytest.raises(ValueError, match="Read each"):
            reader.receive()


# R-STREAM-2
@pytest.mark.skipif(
    sys.version_info < (3, 13), reason="mmap always duplicates its descriptor"
)
def test_live_views_need_no_open_descriptor() -> None:
    client, server = socket.socketpair()
    with (
        client,
        server,
        os.fdopen(os.memfd_create("retained", os.MFD_ALLOW_SEALING), "wb") as backing,
    ):
        fd = backing.fileno()
        os.write(fd, b"abcd")
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, SEALS)
        info = FrameInfo(1, 2, 3, 1, 1, 4, False, "BGRx", 1)
        message = (json.dumps(dict(data=vars(info), error=None)) + "\n").encode()
        socket.send_fds(server, [message[:1]], [fd])
        server.sendall(message[1:])
        view = Stream(client, (1, 1)).latest().pixels[:1]
        assert bytes(view) == b"a"
        backing_path = Path("/proc/self/fd") / str(fd)
        assert [
            path
            for path in backing_path.parent.iterdir()
            if path.exists() and path.samefile(backing_path)
        ] == [backing_path]


# R-STREAM-1, R-STREAM-3
@pytest.mark.integration
@pytest.mark.parametrize("mode", ["cli", "python", "stream", "workloads"])
def test_display_benchmark(mode: str) -> None:
    docs = Path(__file__).parents[1] / "docs"
    if mode == "workloads":
        command = [str(docs / "benchmark_stream.py"), "--seconds", "0.5"]
    else:
        command = [str(docs / "benchmark_control_loop.py"), "--samples", "2"]
        if mode != "cli":
            command.append(f"--{mode}")
    # A pytest node's full path can exceed the Unix socket limit.
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        with subprocess.Popen(
            [sys.executable, *command],
            stdout=subprocess.PIPE,
            env={**os.environ, "TMPDIR": root},
        ) as benchmark:
            try:
                output, _ = benchmark.communicate(timeout=60)
            finally:
                # Give the benchmark time to stop its detached runner.
                if benchmark.poll() is None:
                    benchmark.terminate()
                    try:
                        benchmark.wait(timeout=25)
                    except subprocess.TimeoutExpired:
                        benchmark.kill()
                        raise
            assert benchmark.returncode == 0
        assert not list(Path(root).glob("framewisp-*"))
    result = json.loads(output)
    assert result["session"] == "headless" and result["size"] == [1280, 720]
    if mode == "workloads":
        assert result["cursor"]["moves"] > 0
        for name in ("animated", "multiple", "slow", "disconnected"):
            samples = result[name]["reader"]["samples"]
            assert len({s["counter"] for s in samples}) > 1
            assert all(
                s["captured_ns"] <= s["received_ns"] <= s["delivered_ns"]
                for s in samples
            )
        assert result["latest"]["reader"]["samples"]
        assert result["multiple"]["other"]["samples"]
        assert result["slow"]["other"]["samples"]
        disconnected = result["disconnected"]
        assert (
            disconnected["reader"]["samples"][-1]["delivered_ns"]
            > disconnected["other"]["disconnected_ns"]
        )
        for name in ("static", "cursor", "animated", "latest", "slow"):
            reader = result[name]["reader"]
            assert reader["source_fps"] == pytest.approx(
                reader["delivered_fps"] + reader["skipped"] / reader["seconds"]
            )
    else:
        assert result["client"] == mode
        assert len(result["samples_ms"]) == 2
        assert all(count >= 1 for count in result["observations_per_click"])
        if mode == "stream":
            a, b = result["frames"]
            assert a["sequence"] < b["sequence"]
            assert a["captured_ns"] <= a["received_ns"] <= a["verified_ns"]
