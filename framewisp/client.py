"""Issue repeated clicks and screenshots from one Python process."""

from pathlib import Path

from framewisp.actions import InputAction
from framewisp.connection import (
    DesktopSessionMetadata,
    SessionMetadata,
    desktop_command,
    read_session_metadata,
    session_command,
    teaching_refusal,
)
from framewisp.errors import SessionError, recorded_app_exit
from framewisp.input_log import log_input
from framewisp.screenshots import screenshot

_TIMEOUT = 15.0


def _read(directory: Path) -> SessionMetadata:
    error = recorded_app_exit(directory)
    if error is not None:
        raise SessionError(error)
    session = read_session_metadata(directory)
    if isinstance(session, str):
        raise SessionError(session)
    return session


class Client:
    """Control a running session by directory. Each socket carries one request."""

    def __init__(self, directory: Path):
        self._directory = directory.resolve()
        self._initial = _read(self._directory)

    def _session(self) -> SessionMetadata:
        # Check the protocol and current clip destination on every call. Never
        # follow a directory from a headless session into a desktop share.
        session = _read(self._directory)
        if isinstance(self._initial, DesktopSessionMetadata) or isinstance(
            session, DesktopSessionMetadata
        ):
            if session != self._initial:
                raise SessionError("Desktop share changed. Create a new client.")
        return session

    def click(self, x: int, y: int) -> None:
        """Send one left click at display coordinates."""
        session = self._session()
        if isinstance(session, DesktopSessionMetadata) and session.kind == "teaching":
            raise SessionError(teaching_refusal("click"))
        action = InputAction.parse(
            "click", dict(x=x, y=y, button="left", count=1, modifier=[])
        )
        parameters = action.parameters
        if isinstance(session, DesktopSessionMetadata):
            parameters.pop("move_duration")
            with log_input(self._directory, "click", parameters) as logged:
                desktop_command(session, "click", parameters, timeout=_TIMEOUT)
                logged.returncode = 0
        else:
            session_command(session, "click", parameters=parameters, timeout=_TIMEOUT)

    def screenshot(self, destination: Path) -> None:
        """Save a full-display PNG to a file."""
        session = self._session()
        path = destination.resolve()
        if isinstance(session, DesktopSessionMetadata):
            desktop_command(
                session, "screenshot", {"path": str(path)}, timeout=_TIMEOUT
            )
        else:
            screenshot(session, path)
