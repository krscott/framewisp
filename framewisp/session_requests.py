"""Parsing and handling requests from session commands to a headless session."""

import socket
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

from framewisp.actions import InputAction
from framewisp.batch import Batch
from framewisp.connection import (
    parse_request_fields,
    receive_request,
    reply,
    resolved_request_path,
    screenshot_path_error,
)
from framewisp.errors import SessionError
from framewisp.finalization import KEY_CAPTIONS, POINTER_CAPTIONS, CaptionOptions
from framewisp.inputs import InputWorker
from framewisp.layout import ConsolePanel
from framewisp.recording import Recording
from framewisp.sessions import new_file_error
from framewisp.stream_server import StreamServer


@dataclass(frozen=True)
class RecordStart:
    clip_destination: Path
    captions: CaptionOptions
    click_pings: bool
    console_panel: ConsolePanel | None
    compact: bool

    @staticmethod
    def parse(fields: dict[str, object]) -> "RecordStart":
        console_panel = ConsolePanel.parse(fields.get("console_panel"))
        clip_destination = fields.get("clip_destination")
        pointer_captions = fields.get("pointer_captions")
        key_captions = fields.get("key_captions")
        click_pings = fields.get("click_pings", True)
        compact = fields.get("compact", False)
        if not isinstance(clip_destination, str):
            raise ValueError("record-start requires a clip_destination")
        if pointer_captions is not None and pointer_captions not in POINTER_CAPTIONS:
            raise ValueError(
                f"pointer_captions must be one of {', '.join(POINTER_CAPTIONS)}"
            )
        if key_captions is not None and key_captions not in KEY_CAPTIONS:
            raise ValueError(f"key_captions must be one of {', '.join(KEY_CAPTIONS)}")
        if not isinstance(click_pings, bool):
            raise ValueError("click_pings must be true or false")
        if not isinstance(compact, bool):
            raise ValueError("compact must be true or false")
        path = Path(clip_destination)
        if not path.is_absolute():
            raise ValueError("clip_destination must be absolute in session requests.")
        return RecordStart(
            resolved_request_path(path, "clip_destination"),
            CaptionOptions(
                pointer=pointer_captions,
                key=key_captions,
            ),
            click_pings,
            console_panel,
            compact,
        )


ParameterlessCommand = Literal["stop", "status", "record-stop", "stream"]


PARAMETERLESS_COMMANDS: tuple[ParameterlessCommand, ...] = get_args(
    ParameterlessCommand
)


SessionRequest = ParameterlessCommand | RecordStart | InputAction | Batch


def parse_batch(raw: object, recording: Recording) -> Batch:
    batch = Batch.parse(raw)
    for kind, screenshot in (
        ("screenshot", batch.screenshot),
        ("failure_screenshot", batch.failure_screenshot),
    ):
        if screenshot is None:
            continue
        if not screenshot.path.parent.is_dir():
            raise ValueError(f"{kind}.path requires an existing parent directory.")
        resolved = resolved_request_path(screenshot.path, f"{kind}.path")
        path_error = new_file_error(recording.session_dir, resolved, "screenshot path")
        if path_error is not None:
            raise ValueError(path_error)
        error = screenshot_path_error(resolved, recording.clip_destination)
        if error is not None:
            raise ValueError(error)
    return batch


def parse_request(line: bytes, recording: Recording) -> SessionRequest:
    """Validate one request line, changing no session state."""
    fields = parse_request_fields(line)
    if fields.get("session_directory") != str(recording.session_dir):
        raise ValueError(
            "Session metadata points to a different session. Use the original session directory."
        )
    command = fields.get("command")
    if not isinstance(command, str):
        raise ValueError("command must be a string.")
    if command in PARAMETERLESS_COMMANDS:
        return command
    if command == "record-start":
        return RecordStart.parse(fields)
    if command == "batch":
        return parse_batch(fields.get("parameters"), recording)
    if command in {"move", "click", "drag", "scroll", "type", "key"}:
        return InputAction.parse(command, fields.get("parameters"))
    raise ValueError("Unsupported headless session command.")


def handle_session_command(
    listener: socket.socket,
    recording: Recording,
    write_metadata: Callable[[], None],
    status: Callable[[], dict[str, object]],
    inputs: InputWorker,
    streams: StreamServer,
) -> socket.socket | None:
    """Return a stop caller's connection for the runner to reply after cleanup.

    Execution is not guarded: an unexpected error in it is a runner failure and
    ends the session.
    """
    try:
        connection, _ = listener.accept()
    except TimeoutError:
        return None
    handed_off = False
    try:
        request: SessionRequest | None = receive_request(
            connection,
            lambda failure: reply(connection, error=failure),
            lambda line: parse_request(line, recording),
        )
        if request is None:
            return None
        if request == "stop":
            handed_off = True
            return connection
        if request == "stream":
            streams.subscribe(connection)
            handed_off = True
            return None
        if isinstance(request, (InputAction, Batch)):
            if inputs.submit(connection, request):
                # The worker now owns the socket until completion or cancellation.
                handed_off = True
            else:
                reply(
                    connection,
                    error="Input queue is full. Wait for queued input commands or batches to finish.",
                )
            return None
        error = None
        data = None
        if request == "status":
            data = status()
        elif request == "record-stop":
            try:
                error = recording.finish()
            except SessionError as failure:
                # The session still fails; the caller needs the reason and raw path.
                reply(connection, error=str(failure))
                raise
            if error is None:
                data = recording.last_summary
        else:
            error = recording.start(
                request.clip_destination,
                captions=request.captions,
                click_pings=request.click_pings,
                console_panel=request.console_panel,
                compact=request.compact,
            )
        write_metadata()
        reply(connection, error=error, data=data)
    finally:
        if not handed_off:
            connection.close()
    return None
