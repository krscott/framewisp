"""Actionable failures from session processes and their display connections."""

import json
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

from framewisp.takeover import Blocked


class SessionError(RuntimeError):
    """An expected operational failure that the CLI can report without a traceback."""

    def __init__(
        self,
        message: str,
        *,
        returncode: int | None = None,
        input_message: str | None = None,
        unreachable: bool = False,
        blocked: Blocked | None = None,
    ):
        super().__init__(message)
        self.returncode = returncode
        # Why an attached session refused or cancelled an action.
        self.blocked = blocked
        # Only supply diagnostics constructed without literal or encoded input.
        self.input_message = input_message
        self.unreachable = unreachable


SOCKET_ACCESS_HINT = (
    "The runner and session commands both need access to the private display sockets. "
    "A sandbox can deny that access even if the runner started successfully; "
    "use your execution environment's normal permission process when needed."
)


def log_failure(message: str, log: Path, *, display: bool = False) -> SessionError:
    """Include a bounded tail without loading a potentially large component log."""
    with log.open("rb") as source:
        source.seek(0, 2)
        source.seek(max(0, source.tell() - 4096))
        tail = "\n".join(source.read().decode(errors="replace").splitlines()[-12:])
    detail = f"{message}. See {log}"
    if tail:
        detail += f"\n{tail}"
    if display:
        detail += f"\n{SOCKET_ACCESS_HINT}"
    return SessionError(detail)


def app_exit_message(session_dir: Path, returncode: int) -> str:
    exit_code = returncode if returncode >= 0 else 128 - returncode
    reason = f"exit {exit_code}"
    if returncode < 0:
        try:
            name = signal.Signals(-returncode).name
        except ValueError:
            name = f"signal {-returncode}"
        reason = f"{name} ({reason})"
    return f"App exited: {reason}; see {session_dir / 'app.log'}"


def recorded_app_exit(session_dir: Path) -> str | None:
    try:
        record = json.loads((session_dir / "app-exit.json").read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        return f"Cannot read app exit record: {error}"
    returncode = (
        cast(dict[str, object], record).get("returncode")
        if isinstance(record, dict)
        else None
    )
    if type(returncode) is not int:
        return f"Invalid app exit record: {session_dir / 'app-exit.json'}"
    return app_exit_message(session_dir, returncode)


def display_command(
    session_dir: Path,
    command: list[str],
    *,
    runtime_dir: Path,
    display: str,
    timeout: float,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    cancelled: Callable[[], bool] | None = None,
    input_content: bool = False,
) -> int:
    context = (
        f"{command[0]} failed for session {session_dir}, display {display}, "
        f"runtime directory {runtime_dir}"
    )
    try:
        with subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
        ) as process:
            deadline = time.monotonic() + timeout
            try:
                while True:
                    if cancelled is not None and cancelled():
                        raise InterruptedError(
                            "Input cancelled; caller disconnected or session stopped."
                        )
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(command, timeout)
                    try:
                        _, stderr = process.communicate(input_text, timeout=0.05)
                        break
                    except subprocess.TimeoutExpired:
                        input_text = None
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            result = subprocess.CompletedProcess(
                command, process.returncode, stderr=stderr
            )
    except InterruptedError:
        raise
    except (OSError, subprocess.TimeoutExpired) as error:
        detail = type(error).__name__ if input_content else str(error)
        message = f"{context}: {detail}\n{SOCKET_ACCESS_HINT}"
        raise SessionError(
            message,
            input_message=message if input_content else None,
            unreachable=True,
        ) from None
    if result.returncode:
        diagnostic = (
            "Input diagnostics omitted." if input_content else result.stderr.strip()
        )
        message = (
            f"{context} (exit {result.returncode}):\n{diagnostic}\n{SOCKET_ACCESS_HINT}"
        )
        raise SessionError(
            message,
            returncode=result.returncode,
            input_message=message if input_content else None,
            unreachable=True,
        )
    if result.stderr and not input_content:
        print(result.stderr, end="", file=sys.stderr)
    return 0
