"""Resolve session names, create session directories and refuse their reserved paths."""

import os
import subprocess
from pathlib import Path
from typing import Literal

from framewisp.errors import SessionError
from framewisp.recovery import JOURNAL, JOURNAL_TEMPORARY, LOCK, PRIVATE_CLIP

NAMED_SESSIONS = ".framewisp"


def project_directory() -> Path:
    directory = Path.cwd().resolve()
    # Git's repository overrides must not select a different project than cwd.
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"}
    }
    env["LC_ALL"] = "C"
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
            env=env,
            capture_output=True,
            check=False,
            timeout=5,
        )
    except FileNotFoundError:
        raise ValueError(
            "Git is required to resolve session names. Install git or give the session directory's path."
        ) from None
    if result.returncode == 0:
        return Path(os.fsdecode(result.stdout.removesuffix(b"\n"))).resolve()
    if result.stderr.startswith(b"fatal: not a git repository"):
        return directory
    raise ValueError(
        "Cannot determine project directory: "
        + os.fsdecode(result.stderr).strip()
        + ". Fix Git configuration or give the session directory's path."
    )


def resolve_session_dir(argument: str) -> Path:
    if not argument or "\0" in argument or argument in {".", ".."}:
        raise ValueError(
            "Session name must be nonempty and cannot be '.' or '..'. "
            "Use an explicit path such as ./browser for a local directory."
        )
    if "/" in argument:
        return Path(argument).resolve()
    if len(os.fsencode(argument)) > 255:
        raise ValueError("Session name must fit in 255 bytes.")
    # Not under TMPDIR: each `nix develop` sets its own, so a name would not reach a
    # session started in another shell.
    return (project_directory() / NAMED_SESSIONS / argument).resolve()


def create_session_dir(session_dir: Path) -> None:
    """Create the directory if needed, keeping named sessions out of Git's view."""
    parent = session_dir.parent
    try:
        if parent.name == NAMED_SESSIONS:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Appending also repairs a file left empty by an interrupted write, and
            # fails here if the project has become read-only. Writing it before the
            # session directory keeps a session from taking its name.
            with (parent / ".gitignore").open("a") as ignore:
                if ignore.tell() == 0:
                    ignore.write("*\n")
        session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        raise SessionError(
            f"Cannot create the session directory: {error}. Give the path of a "
            "session directory you can write, such as /tmp/browser."
        ) from None


def new_file_error(
    session_dir: Path,
    path: Path,
    kind: Literal["clip destination", "screenshot path"],
) -> str | None:
    """Refuse a path for a new file that exists or that the session uses."""
    reserved = {
        (session_dir / name).resolve()
        for name in (
            LOCK,
            JOURNAL,
            JOURNAL_TEMPORARY,
            PRIVATE_CLIP,
            "session.json",
            ".session.json",
            "app-exit.json",
            ".app-exit.json",
            "sway.log",
            "wayvnc.log",
            "recorder.log",
            "app.log",
            "console.jsonl",
            "inputs.jsonl",
            "activity.jsonl",
            "finalization.log",
            "dbus.log",
            "accessibility.log",
            "registry.log",
        )
    }
    if path in reserved:
        return f"{path} is reserved for session files. Choose a new {kind}."
    if path.exists():
        return f"{path} already exists. Choose a new {kind}."
    return None
