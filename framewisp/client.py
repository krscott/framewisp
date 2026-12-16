"""Control a session and observe its display from one Python process."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import EllipsisType

from framewisp.actions import InputAction
from framewisp.connection import (
    DesktopSessionMetadata,
    SessionMetadata,
    desktop_command,
    read_session_metadata,
    session_command,
    session_disconnected,
    teaching_refusal,
)
from framewisp.errors import SessionError, recorded_app_exit
from framewisp.input_log import log_input
from framewisp.recovery import headless_runner_stopped, stopped_runner_message
from framewisp.screenshots import screenshot
from framewisp.stream import Stream, subscribe

_TIMEOUT = 15.0


def read_session(directory: Path) -> SessionMetadata:
    error = recorded_app_exit(directory)
    if error is not None:
        if headless_runner_stopped(directory):
            error = f"{error}\n{stopped_runner_message(directory)}"
        raise SessionError(error)
    session = read_session_metadata(directory)
    if isinstance(session, str):
        if session == session_disconnected(directory) and headless_runner_stopped(
            directory
        ):
            raise SessionError(
                f"Session {directory}: {stopped_runner_message(directory)}"
            )
        raise SessionError(session)
    return session


def send_input(
    session: SessionMetadata,
    command: str,
    parameters: dict[str, object],
    *,
    timeout: float | None = None,
) -> int:
    if not isinstance(session, DesktopSessionMetadata):
        if "geometry_generation" in parameters:
            raise SessionError("A geometry generation requires an attached session.")
        return session_command(session, command, parameters=parameters, timeout=timeout)
    if session.kind == "teaching":
        raise SessionError(teaching_refusal(command))
    parameters.pop("move_duration", None)
    directory = session.session_directory
    try:
        with log_input(directory, command, parameters) as logged:
            desktop_command(session, command, parameters, timeout=timeout)
            logged.returncode = 0
    except OSError as error:
        raise SessionError(
            f"Cannot write {directory / 'inputs.jsonl'}: {error}. "
            "The input may already have reached the desktop."
        ) from error
    return 0


class Client:
    """Control a running session by directory."""

    def __init__(self, directory: Path):
        self._directory = directory.resolve()
        self._initial = read_session(self._directory)

    def _session(self) -> SessionMetadata:
        # Check the protocol and current clip destination on every call. Never
        # follow a directory from a headless session into a desktop share.
        session = read_session(self._directory)
        if isinstance(self._initial, DesktopSessionMetadata) or isinstance(
            session, DesktopSessionMetadata
        ):
            if session != self._initial:
                raise SessionError("Desktop share changed. Create a new client.")
        return session

    @contextmanager
    def stream(self) -> Generator[Stream]:
        """Open one subscription to the current headless session."""
        session = self._session()
        if isinstance(session, DesktopSessionMetadata):
            raise SessionError("Display streaming requires a headless session.")
        with subscribe(session) as stream:
            yield stream

    def click(
        self, x: int, y: int, *, geometry_generation: int | None | EllipsisType = ...
    ) -> None:
        """Send one left click, optionally checking an attached screenshot's mapping."""
        session = self._session()
        action = InputAction.parse(
            "click", dict(x=x, y=y, button="left", count=1, modifier=[])
        )
        if geometry_generation is None:
            raise SessionError("The screenshot has no verified geometry generation.")
        if geometry_generation is not ...:
            action.parameters["geometry_generation"] = geometry_generation
        send_input(session, "click", action.parameters, timeout=_TIMEOUT)

    def screenshot(self, destination: Path) -> int | None:
        """Save a PNG and return the attached geometry generation when available."""
        session = self._session()
        path = destination.resolve()
        if isinstance(session, DesktopSessionMetadata):
            data = desktop_command(
                session, "screenshot", {"path": str(path)}, timeout=_TIMEOUT
            )
            if data is not None:
                return data.geometry_generation
        else:
            screenshot(session, path)
        return None
