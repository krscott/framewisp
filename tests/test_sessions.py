import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from framewisp.connection import COMMAND_PROTOCOL
from framewisp.errors import SessionError
from framewisp.sessions import create_session_dir, resolve_session_dir


def git(directory: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-C", str(directory), *arguments],
        check=True,
        capture_output=True,
        timeout=5,
    )


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    directory = tmp_path / "project"
    directory.mkdir()
    git(directory, "init")
    git(
        directory,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "Initial commit",
    )
    return directory


def test_outside_git_scopes_to_canonical_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    expected = tmp_path.resolve() / ".framewisp" / "browser"
    assert resolve_session_dir("browser") == expected
    child = tmp_path / "child"
    child.mkdir()
    monkeypatch.chdir(child)
    assert resolve_session_dir("browser") != expected
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.chdir(alias)
    assert resolve_session_dir("browser") == expected
    assert not expected.exists()


# R-SESSION-1, R-SESSION-2
def test_git_subdirectories_symlinks_and_worktrees(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repository)
    expected = resolve_session_dir("browser")
    child = repository / "nested" / "child"
    child.mkdir(parents=True)
    monkeypatch.chdir(child)
    assert resolve_session_dir("browser") == expected
    alias = tmp_path / "alias"
    alias.symlink_to(repository, target_is_directory=True)
    monkeypatch.chdir(alias / "nested" / "child")
    assert resolve_session_dir("browser") == expected
    other = tmp_path / "other-worktree"
    git(repository, "worktree", "add", "-b", "other", str(other))
    monkeypatch.chdir(other)
    assert resolve_session_dir("browser") != expected
    other_child = other / "child"
    other_child.mkdir()
    monkeypatch.chdir(other_child)
    assert resolve_session_dir("browser") == resolve_in_process(other, "browser")
    assert resolve_in_process(child, "browser") == expected


def resolve_in_process(directory: Path, argument: str) -> Path:
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys; sys.path.insert(0, {str(root)!r}); "
            "from framewisp.sessions import resolve_session_dir; "
            "print(resolve_session_dir(sys.argv[1]))",
            argument,
        ],
        cwd=directory,
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    return Path(result.stdout.strip())


def test_git_overrides_do_not_select_another_project(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repository)
    expected = resolve_session_dir("browser")
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_COMMON_DIR", str(other / ".git"))
    assert resolve_session_dir("browser") == expected


def test_git_errors_do_not_change_project_scope(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = repository / "child"
    child.mkdir()
    monkeypatch.chdir(child)
    (repository / ".git" / "config").write_text("[unterminated")
    with pytest.raises(ValueError, match="Fix Git configuration"):
        resolve_session_dir("browser")


@pytest.mark.parametrize("name", [b"project-\xff", b"root\rname", b"root\nname"])
def test_git_root_preserves_filesystem_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: bytes
) -> None:
    directory = tmp_path / os.fsdecode(name)
    directory.mkdir()
    git(directory, "init")
    monkeypatch.chdir(directory)
    assert (
        resolve_session_dir("browser") == directory.resolve() / ".framewisp" / "browser"
    )


@pytest.mark.parametrize(
    "argument", ["./browser", "sessions/browser", "browser/", "./", "../"]
)
def test_explicit_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argument: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "")
    assert resolve_session_dir(argument) == (tmp_path / argument).resolve()


def test_explicit_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "")
    assert resolve_session_dir(str(tmp_path)) == tmp_path.resolve()


# R-SESSION-4
@pytest.mark.parametrize("argument", ["", ".", "..", "bad\0name", "a" * 256, "é" * 128])
def test_invalid_names(argument: str) -> None:
    with pytest.raises(ValueError):
        resolve_session_dir(argument)


def test_names_require_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "")
    with pytest.raises(
        ValueError, match="Install git or give the session directory's path"
    ):
        resolve_session_dir("browser")


# R-SESSION-3
@pytest.mark.parametrize("attached", [False, True])
def test_cli_resolves_named_session_without_local_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    session_dir = resolve_session_dir("browser")
    session_dir.mkdir(parents=True)
    metadata = (
        {
            "kind": "attached",
            "command_protocol": COMMAND_PROTOCOL,
            "command_socket": str(session_dir / "command.sock"),
            "share_token": "token",
        }
        if attached
        else {}
    )
    (session_dir / "session.json").write_text(json.dumps(metadata))
    local = tmp_path / "browser"
    local.mkdir()
    (local / "session.json").write_text("invalid local metadata")
    for argument in ["browser", str(session_dir)]:
        result = subprocess.run(
            [sys.executable, "-m", "framewisp", argument, "status"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        assert result.returncode == 1
        assert str(session_dir) in result.stderr
        assert (
            "The user ends this session with Ctrl+C in its terminal."
            if attached
            else "another version of framewisp"
        ) in result.stderr
        assert "--stop-sharing" not in result.stderr
    (session_dir / "session.json").unlink()
    result = subprocess.run(
        [sys.executable, "-m", "framewisp", "browser", "status"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert f"Session {session_dir} is disconnected" in result.stderr


# R-SESSION-8
def test_git_ignores_named_sessions(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repository)
    for name in ("browser", "editor"):
        session_dir = resolve_session_dir(name)
        create_session_dir(session_dir)
        (session_dir / "app.log").write_text("output")
    status = subprocess.run(
        ["git", "-C", str(repository), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    assert status.stdout == ""


def test_create_session_dir_keeps_an_existing_gitignore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ignore = tmp_path / ".framewisp" / ".gitignore"
    ignore.parent.mkdir()
    ignore.write_text("browser/\n")
    create_session_dir(resolve_session_dir("browser"))
    assert ignore.read_text() == "browser/\n"


def test_explicit_session_path_gets_no_gitignore(tmp_path: Path) -> None:
    create_session_dir(tmp_path / "sessions" / "browser")
    assert [path.name for path in tmp_path.rglob("*")] == ["sessions", "browser"]


# R-SESSION-8
def test_create_session_dir_fills_an_empty_gitignore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ignore = tmp_path / ".framewisp" / ".gitignore"
    ignore.parent.mkdir()
    ignore.touch()
    create_session_dir(resolve_session_dir("browser"))
    assert ignore.read_text() == "*\n"


def test_session_cannot_replace_the_gitignore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SessionError, match="Cannot create the session directory"):
        create_session_dir(resolve_session_dir(".gitignore"))
    create_session_dir(resolve_session_dir("browser"))
    assert (tmp_path / ".framewisp" / ".gitignore").read_text() == "*\n"


@pytest.mark.skipif(os.getuid() == 0, reason="Root can write to any directory")
@pytest.mark.parametrize("used_before", [False, True])
def test_run_in_unwritable_project_suggests_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, used_before: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    if used_before:
        create_session_dir(resolve_session_dir("browser"))
        (tmp_path / ".framewisp" / ".gitignore").chmod(0o400)
    tmp_path.chmod(0o500)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "framewisp", "browser", "run", "--", "true"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    finally:
        tmp_path.chmod(0o700)
    assert result.returncode == 1
    assert "Give the path of a session directory you can write" in result.stderr
    if not used_before:
        assert list(tmp_path.iterdir()) == []
