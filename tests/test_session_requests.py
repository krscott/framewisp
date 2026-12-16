"""How the runner tells a bad session request from a runner bug."""

import errno
import json
import socket
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Event
from typing import cast

import pytest

from framewisp import connection
from framewisp.actions import InputAction
from framewisp.console import ConsoleCapture
from framewisp.errors import SessionError, display_command
from framewisp.inputs import InputWorker
from framewisp.recording import Recording
from framewisp.session_requests import RecordStart, handle_session_command, parse_batch
from framewisp.stream_server import StreamServer

SECRET = "typed secret"


@pytest.mark.parametrize("value", [None, 1, "true"])
def test_private_input_requires_a_boolean(value: object) -> None:
    with pytest.raises(ValueError, match="private must be a boolean"):
        InputAction.parse("key", {"chord": "Return", "private": value})


def test_pointer_input_rejects_keyboard_privacy_marker() -> None:
    with pytest.raises(ValueError, match="only for key and type"):
        InputAction.parse("move", {"x": 10, "y": 10, "private": True})


@pytest.mark.parametrize("raw", [None, 1, "yes", {"before": 1, "after": 2}])
def test_record_start_requires_a_boolean_compact(raw: object) -> None:
    with pytest.raises(ValueError, match="compact must be true or false"):
        RecordStart.parse(
            {
                "clip_destination": "/tmp/clip.mp4",
                "key_captions": "non-text",
                "compact": raw,
            }
        )


@pytest.fixture
def recording(tmp_path: Path) -> Recording:
    return Recording(tmp_path, {}, Event(), (1280, 720), ConsoleCapture(tmp_path))


@pytest.fixture
def listener(tmp_path: Path) -> Iterator[socket.socket]:
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(tmp_path / "command.sock"))
        server.listen()
        yield server


def handle_bytes(
    listener: socket.socket,
    recording: Recording,
    message: bytes,
    status: Callable[[], dict[str, object]] = dict,
) -> dict[str, object]:
    """Run one request to completion and return the reply."""
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(cast(str, listener.getsockname()))
        client.sendall(message)
        handle_session_command(
            listener,
            recording,
            lambda: None,
            status,
            # A request rejected or failed before queueing never reaches the worker.
            cast(InputWorker, None),
            cast(StreamServer, None),
        )
        return cast(dict[str, object], json.loads(client.makefile().readline()))


def handle(
    listener: socket.socket,
    recording: Recording,
    request: dict[str, object],
    status: Callable[[], dict[str, object]] = dict,
) -> dict[str, object]:
    message = {"session_directory": str(recording.session_dir)} | request
    encoded = (json.dumps(message) + "\n").encode()
    return handle_bytes(listener, recording, encoded, status)


def start_request(tmp_path: Path) -> dict[str, object]:
    return {
        "command": "record-start",
        "clip_destination": str(tmp_path / "clip.mp4"),
        "key_captions": "non-text",
    }


# R-CONTROL-1, R-CONTROL-2
def test_validator_bug_is_reported_without_ending_the_session(
    listener: socket.socket,
    recording: Recording,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    def parse(action: object, raw: object) -> InputAction:
        raise KeyError(SECRET)

    monkeypatch.setattr(InputAction, "parse", parse)
    response = handle(
        listener,
        recording,
        {"command": "type", "parameters": {"text": SECRET, "interval": 0}},
    )
    error = cast(str, response["error"])
    assert "Framewisp bug" in error and "KeyError" in error
    assert SECRET not in error
    stderr = capfd.readouterr().err
    assert "KeyError" in stderr and "in parse" in stderr
    assert SECRET not in stderr


class BrokenStderr:
    def __init__(self, failure: Exception) -> None:
        self.failure = failure

    def write(self, text: str) -> int:
        raise self.failure


# R-CONTROL-1, R-CONTROL-2
@pytest.mark.parametrize(
    "failure",
    [BrokenPipeError("stderr closed"), ValueError("I/O operation on closed file.")],
)
def test_validator_bug_with_a_closed_stderr_keeps_the_session(
    listener: socket.socket,
    recording: Recording,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    def parse(action: object, raw: object) -> InputAction:
        raise KeyError(SECRET)

    monkeypatch.setattr(InputAction, "parse", parse)
    monkeypatch.setattr(sys, "stderr", BrokenStderr(failure))
    response = handle(
        listener,
        recording,
        {"command": "type", "parameters": {"text": SECRET, "interval": 0}},
    )
    assert "Framewisp bug" in cast(str, response["error"])


@pytest.mark.parametrize("failure", [ValueError, TypeError, OSError, KeyError])
def test_error_while_recording_starts_is_a_runner_failure(
    listener: socket.socket,
    recording: Recording,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: type[Exception],
) -> None:
    def start(*args: object, **kwargs: object) -> str | None:
        raise failure("runner bug")

    monkeypatch.setattr(Recording, "start", start)
    with pytest.raises(failure, match="runner bug"):
        handle(listener, recording, start_request(tmp_path))


def test_error_while_reporting_status_is_a_runner_failure(
    listener: socket.socket, recording: Recording
) -> None:
    def status() -> dict[str, object]:
        raise ValueError("runner bug")

    with pytest.raises(ValueError, match="runner bug"):
        handle(listener, recording, {"command": "status"}, status)


# R-CONTROL-1
def test_deadline_also_stops_a_client_that_keeps_sending(
    listener: socket.socket,
    recording: Recording,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(connection, "REQUEST_SECONDS", 0)
    response = handle_bytes(listener, recording, b"{}\n")
    assert "Timed out waiting" in cast(str, response["error"])


# R-REC-21
@pytest.mark.parametrize("kind", ["screenshot", "failure_screenshot"])
def test_screenshot_through_a_symlink_cannot_be_the_active_clip_destination(
    recording: Recording, tmp_path: Path, kind: str
) -> None:
    recording.clip_destination = tmp_path / "clip.mp4"
    (tmp_path / "alias").symlink_to(tmp_path)
    action = {"action": "move", "x": 0, "y": 0}
    screenshot = {"path": str(tmp_path / "alias" / "clip.mp4")}
    with pytest.raises(ValueError, match="active recording"):
        parse_batch({"steps": [action], kind: screenshot}, recording)


def test_existing_screenshot_path_error_keeps_the_path_verbatim(
    recording: Recording, tmp_path: Path
) -> None:
    existing = tmp_path / "clip destination.png"
    existing.write_bytes(b"")
    action = {"action": "move", "x": 0, "y": 0}
    with pytest.raises(ValueError) as error:
        parse_batch(
            {"steps": [action], "screenshot": {"path": str(existing)}}, recording
        )
    assert str(error.value) == (
        f"{existing} already exists. Choose a new screenshot path."
    )


# R-CONTROL-1
def test_stalled_client_gets_an_error_reply(
    listener: socket.socket, recording: Recording
) -> None:
    response = handle_bytes(listener, recording, b'{"command"')
    assert "Timed out waiting" in cast(str, response["error"])


# R-CONTROL-1, R-CONTROL-2
def test_destination_lookup_failure_is_an_error_reply(
    listener: socket.socket,
    recording: Recording,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Python 3.14 hides this errno, but earlier `Path.exists` raises it."""

    def exists(self: Path, *, follow_symlinks: bool = True) -> bool:
        raise OSError(errno.ENAMETOOLONG, "File name too long", str(self))

    monkeypatch.setattr(Path, "exists", exists)
    response = handle(listener, recording, start_request(tmp_path))
    assert "File name too long" in cast(str, response["error"])


def test_tool_error_naming_a_non_utf8_path_stays_a_session_error(
    tmp_path: Path,
) -> None:
    with pytest.raises(SessionError, match="caf"):
        display_command(
            tmp_path,
            ["sh", "-c", r"printf 'caf\351' >&2; exit 1"],
            runtime_dir=Path("/run"),
            display="wayland-1",
            timeout=5,
        )


# R-STREAM-5
def test_stream_worker_failure_refuses_only_subscription(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(_: object) -> None:
        raise RuntimeError("cannot start thread")

    directory = recording.session_dir
    metadata = connection.HeadlessSessionMetadata(
        directory,
        directory / "command.sock",
        directory,
        "private",
        "wayland-1",
        1280,
        720,
        None,
        None,
    )
    server = StreamServer.headless(metadata, recording)
    client, peer = socket.socketpair()
    try:
        with client, peer:
            client.settimeout(2)
            monkeypatch.setattr("framewisp.stream_server.Thread.start", unavailable)
            server.subscribe(peer)
            assert "cannot start thread" in json.loads(client.recv(4096))["error"]
    finally:
        server.close()
