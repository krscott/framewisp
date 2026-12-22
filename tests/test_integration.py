import ast
import json
import os
import re
import select
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from inspect import FrameInfo, getsource, stack
from pathlib import Path
from textwrap import dedent
from typing import Any, cast

import pytest
from PIL import Image, ImageChops

# Startup clips, one session each: position, size in pixels, caption mode.
CONSOLE_STARTS = {
    "console-left": ("left", 640, "non-text"),
    "console-right": ("right", 400, "none"),
    "console-top": ("top", 200, "non-text"),
    "console-bottom": ("bottom", 300, "none"),
}


def console_options(position: str, pixels: int, captions: str) -> list[str]:
    return [
        "--console",
        "--console-position",
        position,
        "--console-size",
        str(pixels),
        *(["--key-captions", captions] if captions != "none" else []),
    ]


@dataclass(frozen=True)
class HeadlessSession:
    directory: Path
    process: subprocess.Popen[bytes]
    runtime_dir: Path
    child_pids: list[int]
    clip: Path | None
    # Name of a control the app exports once its accessibility tree is ready.
    control: str | None


WAIT_TIMEOUT_SECONDS = 10


def wait_description(caller: FrameInfo, predicate: Callable[[], object]) -> str:
    for node in ast.walk(ast.parse(Path(caller.filename).read_text())):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "wait_until"
            and node.lineno == caller.lineno
        ):
            argument = node.args[0]
            if isinstance(argument, ast.Name):
                return dedent(getsource(predicate)).strip()
            return ast.unparse(
                argument.body if isinstance(argument, ast.Lambda) else argument
            )
    return "the condition"


def wait_timeout_message(
    caller: FrameInfo,
    predicate: Callable[[], object],
    elapsed: float,
    last_value: object,
    describe: Callable[[], str] | None,
) -> str:
    return (
        f"Timed out after {elapsed:.1f} s at "
        f"{Path(caller.filename).name}:{caller.lineno} "
        f"waiting for: {describe() if describe else wait_description(caller, predicate)}\n"
        f"Last returned: {last_value!r}"
    )


def wait_until(
    predicate: Callable[[], object], /, describe: Callable[[], str] | None = None
) -> None:
    """Poll until predicate is truthy; describe() replaces its source in errors."""
    started = time.monotonic()
    while not (last_value := predicate()):
        elapsed = time.monotonic() - started
        if elapsed >= WAIT_TIMEOUT_SECONDS:
            raise AssertionError(
                wait_timeout_message(
                    stack()[1], predicate, elapsed, last_value, describe
                )
            )
        time.sleep(0.05)


def cli(directory: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["framewisp", str(directory), *arguments],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert (
        result.returncode == 0
    ), f"{arguments}: {result.stdout}\n{result.stderr}\n" + "\n".join(
        f"{log.name}:\n{log.read_text()}" for log in directory.glob("*.log")
    )
    return result


def wait_for_demo_app_frame(
    headless_session: HeadlessSession, screenshot: Path
) -> None:
    def painted() -> bool:
        cli(headless_session.directory, "screenshot", str(screenshot))
        with Image.open(screenshot) as image:
            assert image.format == "PNG"
            assert image.size == (1280, 720)
            # The status label has text once GTK has painted the initial frame.
            return len(image.crop((40, 210, 440, 240)).getcolors() or []) > 1

    wait_until(painted)


@pytest.fixture
def headless_session(
    tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[HeadlessSession]:
    directory = tmp_path / "session with spaces"
    runner_log = tmp_path / "runner.log"
    mode = getattr(request, "param", None)
    x11 = isinstance(mode, str) and mode.startswith("x11")
    if x11:
        assert isinstance(mode, str)
        mode = {
            "x11": None,
            "x11-probe": "probe",
            "x11-record-probe": "record-probe",
            "x11-keys": "keys",
            "x11-record": True,
            "x11-console": "console",
            "x11-compact": "compact",
            "x11-clipboard": "clipboard",
            "x11-qt": "qt",
            "x11-qt-tree": "qt-tree",
            "x11-qt-coordinates": "qt-coordinates",
            "x11-waits": "waits",
            "x11-large-waits": "large-waits",
            "x11-deep": "deep",
        }[mode]
    clip = (
        tmp_path / "session.mp4"
        if mode is True
        or mode in {"large", "no-click-pings", "console", "record-probe", "compact"}
        or mode in CONSOLE_STARTS
        or (isinstance(mode, str) and mode.startswith("captions-"))
        else None
    )
    command = ["framewisp", str(directory), "run"]
    if x11:
        command.append("--x11")
    if clip is not None:
        command.extend(["--record", str(clip)])
        if mode == "console":
            command.append("--console")
        if mode in CONSOLE_STARTS:
            command.extend(console_options(*CONSOLE_STARTS[mode]))
        if mode == "no-click-pings":
            command.append("--no-click-pings")
        if mode in {"record-probe", "captions-pointer", "captions-all"}:
            command.extend(["--pointer-captions", "all"])
        if mode == "captions-modifiers":
            command.extend(["--pointer-captions", "modifiers"])
        if mode == "captions-keys":
            command.extend(["--key-captions", "non-text"])
        if mode == "captions-all":
            command.extend(["--key-captions", "all"])
        if mode == "compact":
            command.append("--compact")
    if mode in {"large", "odd"}:
        width, height = (1600, 900) if mode == "large" else (1601, 901)
        command.extend(["--width", str(width), "--height", str(height)])
    probes = {
        "probe": "input_probe.py",
        "record-probe": "input_probe.py",
        "keys": "input_probe.py",
        "waits": "wait_probe.py",
        "large-waits": "wait_probe.py",
        "deep": "deep_probe.py",
        "clipboard": "input_probe.py",
        "scroll": "scroll_probe.py",
        "large": "input_probe.py",
        "odd": "input_probe.py",
        "dialog": "dialog_probe.py",
        "dialog-untitled": "dialog_probe.py",
    } | dict.fromkeys(CONSOLE_STARTS, "input_probe.py")
    app = (
        [sys.executable, str(Path(__file__).with_name(probes[mode]))]
        if mode in probes
        else ["framewisp-demo"]
    )
    controls = {
        "waits": "Result",
        "large-waits": "Result",
        "deep": "Shallow",
        "dialog": "Activate General",
        "dialog-untitled": "Activate General",
        "qt": "Inspection button",
        "qt-tree": "Block main loop",
        "qt-coordinates": "Activate dialog",
    }
    control = (
        controls[mode]
        if isinstance(mode, str) and mode in controls
        else "Apply text" if app == ["framewisp-demo"] else None
    )
    if mode in {"qt", "qt-tree", "qt-coordinates"}:
        app = [
            "env",
            "QT_LOGGING_RULES=qml.debug=true",
            "QT_LOGGING_TO_CONSOLE=1",
            "qml",
            str(
                Path(__file__).with_name(
                    {
                        "qt-tree": "inspection_probe.qml",
                        "qt": "menu_probe.qml",
                        "qt-coordinates": "coordinates_probe.qml",
                    }[mode]
                )
            ),
        ]
    if mode == "large-waits":
        app.extend(["--nodes", "300", "--depth", "10"])
    if mode == "dialog-untitled":
        app.append("--untitled")
    if mode == "keys":
        app.append("--keys-only")
    command.extend(["--", *app])
    with runner_log.open("w") as output:
        process = subprocess.Popen(
            command,
            env=os.environ
            | ({"WAYLAND_DEBUG": "client"} if mode == "clipboard" else {})
            | (
                {
                    "DISPLAY": ":99999",
                    "WAYLAND_DISPLAY": "host-display-do-not-use",
                    "XAUTHORITY": str(tmp_path / "host-authority"),
                }
                if x11
                else {}
            ),
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    x11_children: list[int] = []
    try:

        def ready() -> bool:
            assert process.poll() is None, runner_log.read_text()
            return "Session ready:" in runner_log.read_text()

        wait_until(ready)
        metadata = json.loads((directory / "session.json").read_text())
        if x11:
            # wlroots double-forks Xwayland, so it is not a Sway child in /proc.
            for path in Path("/proc").glob("[0-9]*/cmdline"):
                try:
                    argv = path.read_bytes().split(b"\0")
                except OSError:
                    continue  # Other system processes can exit during enumeration.
                if b"Xwayland" in argv[0] and metadata["x11_display"].encode() in argv:
                    x11_children.append(int(path.parent.name))
            assert len(x11_children) == 1
            x11_socket = Path("/tmp/.X11-unix") / f"X{metadata['x11_display'][1:]}"
            assert x11_socket.is_socket()
            assert metadata["x11_display"] != ":99999"
            app_env = (
                Path(f"/proc/{metadata['processes']['app']}/environ")
                .read_bytes()
                .split(b"\0")
            )
            assert b"WAYLAND_DISPLAY=host-display-do-not-use" not in app_env
            assert b"XAUTHORITY=/dev/null" in app_env
            assert not any(item.startswith(b"WAYLAND_DISPLAY=") for item in app_env)
            if mode not in {
                "probe",
                "record-probe",
                "keys",
                "clipboard",
                "qt",
                "qt-tree",
                "qt-coordinates",
                "waits",
                "large-waits",
                "deep",
            }:
                wait_until(
                    lambda: "Display: X11Display" in (directory / "app.log").read_text()
                )
        yield HeadlessSession(
            directory=directory,
            process=process,
            runtime_dir=Path(metadata["runtime_directory"]),
            child_pids=list(metadata["processes"].values()),
            clip=clip,
            control=control,
        )
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=20)
        for pid in x11_children:
            wait_until(lambda: not Path(f"/proc/{pid}").exists())


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None, "x11"], indirect=True)
def test_agent_can_see_type_and_click(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    before = tmp_path / "before.png"
    after = tmp_path / "after.png"

    wait_for_demo_app_frame(headless_session, before)
    with Image.open(before) as image:
        original_entry = image.crop((50, 85, 400, 115))
        original_label = image.crop((40, 210, 440, 240))

    cli(headless_session.directory, "click", "120", "100")
    cli(headless_session.directory, "type", "Hello Wayland!")
    cli(headless_session.directory, "key", "BackSpace")
    cli(headless_session.directory, "key", "Return")
    wait_until(
        lambda: "Entered: Hello Wayland\n"
        in (headless_session.directory / "app.log").read_text()
    )
    cli(headless_session.directory, "click", "120", "170")
    wait_until(
        lambda: "Applied: Hello Wayland\n"
        in (headless_session.directory / "app.log").read_text()
    )

    def result_is_visible() -> bool:
        cli(headless_session.directory, "screenshot", str(after))
        with Image.open(after) as image:
            entry = image.crop((50, 85, 400, 115))
            label = image.crop((40, 210, 440, 240))
        return (
            ImageChops.difference(original_entry, entry).getbbox() is not None
            and ImageChops.difference(original_label, label).getbbox() is not None
        )

    wait_until(result_is_visible)
    # Shift+Tab moves back from Apply to the entry and selects its text.
    cli(headless_session.directory, "key", "Shift+Tab")
    cli(headless_session.directory, "type", "?")
    cli(headless_session.directory, "key", "Return")
    wait_until(
        lambda: "Entered: ?\n" in (headless_session.directory / "app.log").read_text()
    )

    # Drag across the entry to select its text, then replace the selection.
    cli(headless_session.directory, "type", "abcdef")
    cli(headless_session.directory, "drag", "400", "100", "50", "100")
    cli(headless_session.directory, "type", "dragged")
    cli(headless_session.directory, "click", "120", "170")
    wait_until(
        lambda: "Applied: dragged\n"
        in (headless_session.directory / "app.log").read_text()
    )

    headless_session.process.send_signal(signal.SIGTERM)
    assert headless_session.process.wait(timeout=20) == 0
    assert not (headless_session.directory / "session.json").exists()
    assert not headless_session.runtime_dir.exists()
    for pid in headless_session.child_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@pytest.mark.integration
def test_screenshot_waits_before_capture(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    destination = tmp_path / "delayed.png"
    started = time.time()
    cli(headless_session.directory, "screenshot", "--delay", "0.5", str(destination))
    # Check the file's write time so sleeping after capture would fail this test.
    assert destination.stat().st_mtime >= started + 0.5
    with Image.open(destination) as image:
        assert image.format == "PNG"
        assert image.size == (1280, 720)


# R-LIFE-2
@pytest.mark.integration
def test_interrupt_stops_session(headless_session: HeadlessSession) -> None:
    headless_session.process.send_signal(signal.SIGINT)
    assert headless_session.process.wait(timeout=20) == 0
    assert not headless_session.runtime_dir.exists()
    for pid in headless_session.child_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


# R-LIFE-2, R-REC-3
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [True, "x11-record"], indirect=True)
def test_status_and_stop_finalize_clip(headless_session: HeadlessSession) -> None:
    assert headless_session.clip is not None
    status = json.loads(cli(headless_session.directory, "status").stdout)
    assert status["status"] == "running"
    assert status["backend"] in {"wayland", "x11"}
    assert status["app"]["running"]
    assert status["recording"]["running"]
    assert status["recording"]["clip_destination"] == str(headless_session.clip)
    cli(headless_session.directory, "type", "stop test")
    stopped = json.loads(cli(headless_session.directory, "stop").stdout)
    assert stopped["status"] == "stopped"
    summary = stopped["clip"]
    assert summary["path"] == str(headless_session.clip)
    assert summary["width"] == 1280 and summary["height"] == 720
    assert summary["duration_seconds"] > 0
    assert summary["size_bytes"] == headless_session.clip.stat().st_size
    # The reply comes after cleanup, rather than merely acknowledging the request.
    assert not headless_session.runtime_dir.exists()
    assert not (headless_session.directory / "session.json").exists()
    for pid in headless_session.child_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert headless_session.process.wait(timeout=5) == 0
    clip_frames(headless_session.clip)
    assert not private_directories(headless_session.clip.parent)
    log = (headless_session.directory / "recorder.log").read_text()
    assert len(re.findall(r"zwlr_screencopy_frame_v1[#@]\d+\.ready", log)) == 1
    assert "get_registry" not in log
    assert "discarded wl_buffer" not in log
    assert "libx264" in log


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["compact", "x11-compact"], indirect=True)
def test_compact_run_cuts_idle_gaps_and_keeps_paced_input(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    assert headless_session.clip is not None
    wait_for_demo_app_frame(headless_session, tmp_path / "before.png")
    started = time.monotonic()
    time.sleep(5)
    cli(headless_session.directory, "type", "Compact demo", "--interval", "0.1")
    cli(headless_session.directory, "key", "Return")
    wait_until(
        lambda: "Entered: Compact demo"
        in (headless_session.directory / "app.log").read_text()
    )
    time.sleep(2)
    summary = json.loads(cli(headless_session.directory, "stop").stdout)["clip"]
    assert 4.5 <= summary["duration_seconds"] < time.monotonic() - started - 2
    clip_frames(headless_session.clip)
    assert headless_session.process.wait(timeout=5) == 0


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", [None, "x11"], indirect=True)
def test_compact_clip_preserves_failed_wait_and_screenshot_delay(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_for_demo_app_frame(headless_session, tmp_path / "before.png")
    clip = tmp_path / "compact console.mp4"
    cli(
        headless_session.directory,
        "record-start",
        "--compact",
        "--console",
        str(clip),
    )
    time.sleep(5)
    failure = tmp_path / "failure.png"
    batch = {
        "steps": [
            {
                "check": "wait",
                "timeout": 2,
                "condition": {
                    "role": "label",
                    "name": "never present",
                    "field": "name",
                    "equals": "secret condition",
                },
            }
        ],
        "failure_screenshot": {"path": str(failure), "delay": 1},
    }
    plan = tmp_path / "wait.json"
    plan.write_text(json.dumps(batch))
    result = subprocess.run(
        ["framewisp", str(headless_session.directory), "batch", "--file", str(plan)],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout)["failed_phase"] == "check"
    assert failure.exists()
    time.sleep(2)
    summary = json.loads(cli(headless_session.directory, "record-stop").stdout)
    assert 6.5 <= summary["duration_seconds"] < 8.5
    assert summary["width"] == 1920
    activity = (headless_session.directory / "activity.jsonl").read_text()
    assert "secret condition" not in activity
    assert len(activity.splitlines()) == 4
    clip_frames(clip, size=(1920, 720))
    assert json.loads(cli(headless_session.directory, "status").stdout)["app"][
        "running"
    ]

    # A later ordinary clip must not inherit compaction from the previous clip.
    ordinary = tmp_path / "ordinary.mp4"
    cli(headless_session.directory, "record-start", str(ordinary))
    time.sleep(1)
    assert (
        json.loads(cli(headless_session.directory, "record-stop").stdout)[
            "duration_seconds"
        ]
        >= 1
    )


# R-LIFE-6
@pytest.mark.integration
def test_status_and_stop_reject_copied_session_metadata(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    other = tmp_path / "copied-session"
    other.mkdir()
    (other / "session.json").write_bytes(
        (headless_session.directory / "session.json").read_bytes()
    )
    for command in ("status", "stop"):
        result = subprocess.run(
            ["framewisp", str(other), command],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        assert result.returncode == 1
        assert "different session" in result.stderr
        assert headless_session.process.poll() is None
    assert (
        json.loads(cli(headless_session.directory, "status").stdout)["recording"]
        is None
    )


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [True, "compact"], indirect=True)
def test_stop_reports_finalization_failure(headless_session: HeadlessSession) -> None:
    cli(headless_session.directory, "click", "120", "100")
    (headless_session.directory / "finalization.log").mkdir()
    result = subprocess.run(
        ["framewisp", str(headless_session.directory), "stop"],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 1
    assert "finalization.log" in result.stderr
    assert result.stdout == ""
    assert headless_session.process.wait(timeout=5) == 1
    assert not headless_session.runtime_dir.exists()
    assert not (headless_session.directory / "session.json").exists()
    assert headless_session.clip is not None
    clip_frames(headless_session.clip)


@pytest.mark.integration
def test_disconnected_display_error_has_context(tmp_path: Path) -> None:
    session_dir = tmp_path / "disconnected"
    session_dir.mkdir()
    (session_dir / "session.json").write_text(
        json.dumps(
            {
                "kind": "headless",
                # COMMAND_PROTOCOL; this file cannot import framewisp.
                "command_protocol": 17,
                "accessibility_bus": f"unix:path={tmp_path / 'accessibility.sock'}",
                "command_socket": str(tmp_path / "command.sock"),
                "runtime_directory": str(tmp_path),
                "wayland_display": "wayland-does-not-exist",
                "width": 1280,
                "height": 720,
                "x11_display": None,
                "clip_destination": None,
            }
        )
    )
    for arguments in (
        ("screenshot", str(tmp_path / "out.png")),
        ("status",),
        ("stop",),
    ):
        result = subprocess.run(
            ["framewisp", str(session_dir), *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert result.returncode == 1
        assert "another version" not in result.stderr
        assert str(session_dir) in result.stderr
        assert str(tmp_path) in result.stderr
        assert "sandbox" in result.stderr
        assert "Traceback" not in result.stderr


def private_directories(parent: Path) -> list[Path]:
    return list(parent.glob(".framewisp-clip-*"))


def private_clip(parent: Path) -> Path:
    [directory] = private_directories(parent)
    return directory / "clip.mp4"


def recorder_pid(parent: Path) -> int | None:
    """Find the recorder writing under `parent`."""
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = path.read_bytes().split(b"\0")
        except OSError:
            continue  # Other system processes can exit during enumeration.
        if argv[0].endswith(b"wf-recorder") and any(
            argument.startswith(str(parent).encode()) for argument in argv
        ):
            return int(path.parent.name)
    return None


@contextmanager
def recorder_before_first_frame(
    headless_session: HeadlessSession, destination: Path
) -> Generator[tuple[subprocess.Popen[str], int]]:
    """Hold `record-start` after validation, before the recorder opens its file.

    The recorder cannot receive a frame from a stopped Sway, so this window stays
    open until the block ends. Yields the waiting command and the recorder's PID.
    """
    metadata = json.loads((headless_session.directory / "session.json").read_text())
    sway_pid = metadata["processes"]["sway"]
    os.kill(sway_pid, signal.SIGSTOP)
    with subprocess.Popen(
        [
            "framewisp",
            str(headless_session.directory),
            "record-start",
            str(destination),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as start:
        try:
            wait_until(lambda: recorder_pid(destination.parent) is not None)
            pid = recorder_pid(destination.parent)
            assert pid is not None
            yield start, pid
        finally:
            os.kill(sway_pid, signal.SIGCONT)


def clip_frames(path: Path, *, size: tuple[int, int] = (1280, 720)) -> set[str]:
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    streams = json.loads(probe.stdout)["streams"]
    assert len(streams) == 1
    assert streams[0]["codec_name"] == "h264"
    assert (streams[0]["width"], streams[0]["height"]) == size
    decoded = subprocess.run(
        ["ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-f", "framemd5", "-"],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    frames = {
        line.rsplit(",", 1)[1].strip()
        for line in decoded.stdout.splitlines()
        if line and not line.startswith("#")
    }
    assert frames
    return frames


# R-REC-3
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [True, "captions-all"], indirect=True)
@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_clip_finalizes_on_shutdown(
    headless_session: HeadlessSession, stop_signal: signal.Signals
) -> None:
    assert headless_session.clip is not None
    screenshot = headless_session.directory / "visible.png"

    def app_is_visible() -> bool:
        cli(headless_session.directory, "screenshot", str(screenshot))
        with Image.open(screenshot) as image:
            return len(image.crop((40, 210, 440, 240)).getcolors() or []) > 1

    wait_until(app_is_visible)
    cli(headless_session.directory, "click", "120", "100")
    cli(headless_session.directory, "type", "recorded")
    cli(headless_session.directory, "key", "Return")
    cli(headless_session.directory, "screenshot", "--delay", "0.2", str(screenshot))
    headless_session.process.send_signal(stop_signal)
    assert headless_session.process.wait(timeout=20) == 0
    assert len(clip_frames(headless_session.clip)) > 1
    assert not private_directories(headless_session.clip.parent)
    # Check a uniform background patch against the screenshot. A range mismatch
    # can produce a playable video with visibly shifted brightness.
    with Image.open(screenshot) as image:
        expected = image.convert("RGB").crop((1000, 600, 1002, 602)).tobytes()
    samples = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(headless_session.clip),
            "-vf",
            "fps=10,crop=2:2:1000:600",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=20,
    ).stdout
    assert any(
        max(
            abs(a - b)
            for a, b in zip(samples[offset : offset + 12], expected, strict=True)
        )
        <= 3
        for offset in range(0, len(samples), 12)
    )
    assert not headless_session.runtime_dir.exists()
    assert not (headless_session.directory / "session.json").exists()
    for pid in headless_session.child_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@contextmanager
def paused_render(
    tmp_path: Path,
) -> Generator[
    tuple[subprocess.Popen[bytes], int, subprocess.Popen[bytes]], None, None
]:
    """Run a clip with a click ping, and hold its render FFmpeg stopped.

    The runner gets its own process group, as a terminal job does. Yield the
    runner, a pidfd for the stopped FFmpeg, and `record-stop`, which waits for
    the render.
    """
    directory = tmp_path / "session"
    clip = tmp_path / "clip.mp4"
    with (tmp_path / "runner.log").open("w") as output:
        runner = subprocess.Popen(
            ["framewisp", str(directory), "run", "--", "framewisp-demo"],
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        wait_until(lambda: (directory / "session.json").exists())
        cli(directory, "record-start", str(clip))
        cli(directory, "click", "120", "100")
        # A 3 s clip renders long enough for the scan below to catch it.
        time.sleep(3)
        with subprocess.Popen(
            ["framewisp", str(directory), "record-stop"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as stop:
            found: tuple[int, int] | None = None
            deadline = time.monotonic() + 20

            def is_render(pid: int) -> bool:
                try:
                    argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                except OSError:
                    return False  # Other processes can exit during enumeration.
                return (
                    argv[0].endswith(b"ffmpeg")
                    and any(arg.endswith(b"/rendered.mp4") for arg in argv)
                    and private_clip(tmp_path)
                    == Path(os.fsdecode(argv[argv.index(b"-i") + 1]))
                )

            while found is None and time.monotonic() < deadline:
                for path in Path("/proc").glob("[0-9]*"):
                    pid = int(path.name)
                    if not is_render(pid):
                        continue
                    try:
                        pidfd = os.pidfd_open(pid)
                    except ProcessLookupError:
                        continue
                    # The pidfd pins this PID, so a second check rules out reuse.
                    if is_render(pid):
                        signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
                        found = (pid, pidfd)
                        break
                    os.close(pidfd)
                time.sleep(0.01)
            assert found is not None, "render FFmpeg not seen"
            pid, render = found
            try:
                # A render that finished before SIGSTOP would test nothing.
                wait_until(lambda: not exited(render) and process_state(pid) == "T")
                yield runner, render, stop
            finally:
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(render, signal.SIGCONT)
                os.close(render)
                stop.communicate(timeout=60)
    finally:
        if runner.poll() is None:
            runner.terminate()
        runner.wait(timeout=60)


def process_state(pid: int) -> str | None:
    """Return the procfs state letter, or None once the process is reaped."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return None


def exited(pidfd: int) -> bool:
    return bool(select.select([pidfd], [], [], 0)[0])


# R-REC-3
@pytest.mark.integration
def test_terminal_interrupt_during_render_publishes_rendered_clip(
    tmp_path: Path,
) -> None:
    with paused_render(tmp_path) as (runner, render, stop):
        # A terminal's Ctrl+C signals the runner's whole process group.
        os.killpg(runner.pid, signal.SIGINT)
        signal.pidfd_send_signal(render, signal.SIGCONT)
        assert stop.wait(timeout=60) == 0
        assert runner.wait(timeout=60) == 0, (tmp_path / "runner.log").read_text()
    assert len(pointer_overlay_frames(tmp_path / "clip.mp4", 120, 100)) >= 8
    assert not private_directories(tmp_path)


# R-LIFE-4
@pytest.mark.integration
def test_recover_waits_for_render_of_killed_runner(tmp_path: Path) -> None:
    with paused_render(tmp_path) as (runner, render, _):
        runner.kill()
        runner.wait(timeout=5)

        def recovered() -> bool:
            return (
                subprocess.run(
                    ["framewisp", str(tmp_path / "session"), "recover"],
                    capture_output=True,
                    check=False,
                    timeout=30,
                ).returncode
                == 0
            )

        # The render's supervisor holds the session until FFmpeg has gone. A
        # stopped FFmpeg defers SIGTERM, so that waits for the supervisor's
        # SIGKILL after 5 s; allow well beyond that.
        deadline = time.monotonic() + 20
        while not recovered():
            assert time.monotonic() < deadline, "recover kept refusing"
            time.sleep(0.1)
        assert exited(render)


# R-REC-3
@pytest.mark.integration
def test_recording_starts_before_app_and_clip_finalizes_on_app_exit(
    tmp_path: Path,
) -> None:
    clip = tmp_path / "quick.mp4"
    result = subprocess.run(
        [
            "framewisp",
            str(tmp_path / "session"),
            "run",
            "--record",
            str(clip),
            "--",
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; "
            "[clip] = Path(sys.argv[1]).glob('.framewisp-clip-*/clip.mp4'); "
            "assert clip.stat().st_size > 0; "
            "assert not Path(sys.argv[2]).exists()",
            str(tmp_path),
            str(clip),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    clip_frames(clip)
    assert not private_directories(tmp_path)


@pytest.mark.integration
def test_recording_into_new_session_directory(tmp_path: Path) -> None:
    session_dir = tmp_path / "session"
    result = subprocess.run(
        [
            "framewisp",
            str(session_dir),
            "run",
            "--record",
            str(session_dir / "clip.mp4"),
            "--",
            sys.executable,
            "-c",
            "pass",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    clip_frames(session_dir / "clip.mp4")


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [True], indirect=True)
def test_recorder_failure_stops_session(headless_session: HeadlessSession) -> None:
    metadata = json.loads((headless_session.directory / "session.json").read_text())
    os.kill(metadata["processes"]["recorder"], signal.SIGKILL)
    assert headless_session.process.wait(timeout=20) != 0
    log = (headless_session.directory.parent / "runner.log").read_text()
    assert "recorder.log" in log
    assert headless_session.clip is not None
    assert not headless_session.clip.exists()
    kept = private_clip(headless_session.clip.parent)
    assert str(kept) in " ".join(log.split())
    assert (headless_session.directory / ".private-clip").readlink() == kept
    assert not headless_session.runtime_dir.exists()
    for pid in headless_session.child_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@pytest.mark.integration
def test_recording_startup_failure_does_not_launch_app(tmp_path: Path) -> None:
    session_dir = tmp_path / "session"
    marker = tmp_path / "app-started"
    result = subprocess.run(
        [
            "framewisp",
            str(session_dir),
            "run",
            "--record",
            str(tmp_path / "missing" / "capture.mp4"),
            "--",
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
            str(marker),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode != 0
    assert "Cannot record to" in result.stderr
    assert not marker.exists()
    assert not (session_dir / "session.json").exists()


def input_events(
    headless_session: HeadlessSession,
) -> list[dict[str, str | float | bool]]:
    return read_input_events(headless_session.directory / "app.log")


def read_input_events(log: Path) -> list[dict[str, str | float | bool]]:
    return [
        json.loads(line)
        for line in log.read_text().splitlines(keepends=True)
        if line.endswith("\n") and line.startswith('{"event":')
    ]


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_move_shows_tooltip_without_clicking(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    before, hovered, after = [
        tmp_path / name for name in ["before.png", "hovered.png", "after.png"]
    ]
    cli(headless_session.directory, "move", "100", "600")
    cli(headless_session.directory, "screenshot", "--delay", "0.5", str(before))
    cli(headless_session.directory, "move", "500", "200")
    cli(headless_session.directory, "screenshot", "--delay", "1", str(hovered))
    events = input_events(headless_session)
    assert any(
        event["event"] == "motion"
        and event["x"] == 500
        and event["y"] == 200
        and not event["pressed"]
        for event in events
    )
    assert any(
        event["event"] == "tooltip" and not event["keyboard"] for event in events
    )
    assert not any(event["event"] in {"press", "release"} for event in events)
    cli(headless_session.directory, "move", "100", "600")
    cli(headless_session.directory, "screenshot", "--delay", "0.2", str(after))
    with (
        Image.open(before) as original,
        Image.open(hovered) as tooltip,
        Image.open(after) as restored,
    ):
        # The drawing area excludes the entry's blinking text cursor.
        region = (0, 0, 1280, 400)
        assert (
            ImageChops.difference(
                original.crop(region).convert("RGB"),
                tooltip.crop(region).convert("RGB"),
            ).getbbox()
            is not None
        )
        assert (
            ImageChops.difference(
                original.crop(region).convert("RGB"),
                restored.crop(region).convert("RGB"),
            ).getbbox()
            is None
        )


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
@pytest.mark.parametrize("button", [None, "middle", "right"])
@pytest.mark.parametrize("count", [None, 2])
def test_click_delivers_button_and_recognized_count(
    headless_session: HeadlessSession, button: str | None, count: int | None
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    options = [] if button is None else ["--button", button]
    if count is not None:
        options.extend(["--count", str(count)])
    cli(headless_session.directory, "click", *options, "200", "150")
    expected_count = count or 1
    wait_until(
        lambda: sum(
            event["event"] == "release" for event in input_events(headless_session)
        )
        == expected_count
    )
    events = [
        event
        for event in input_events(headless_session)
        if event["event"] in {"press", "release"}
    ]
    assert [event["event"] for event in events] == ["press", "release"] * expected_count
    assert [event["count"] for event in events] == [
        n for n in range(1, expected_count + 1) for _ in range(2)
    ]
    expected_button = {"left": 1, "middle": 2, "right": 3}[button or "left"]
    for event in events:
        assert event["button"] == expected_button
        assert (event["x"], event["y"]) == (200, 150)


@pytest.mark.integration
@pytest.mark.parametrize(
    "headless_session,action,button,modifiers",
    [
        ("probe", "click", "left", ("shift",)),
        ("probe", "click", "right", ("ctrl", "shift")),
        ("probe", "click", "middle", ("shift",)),
        ("x11-probe", "click", "middle", ("shift",)),
        ("probe", "drag", "left", ("ctrl",)),
        ("probe", "drag", "right", ("alt",)),
        ("probe", "drag", "right", ("ctrl", "shift", "alt")),
        ("probe", "drag", "middle", ("ctrl", "alt")),
        ("x11-probe", "drag", "middle", ("ctrl", "alt")),
    ],
    indirect=["headless_session"],
)
def test_pointer_gesture_holds_and_releases_modifiers(
    headless_session: HeadlessSession,
    action: str,
    button: str,
    modifiers: tuple[str, ...],
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    options = ["--button", button]
    for modifier in modifiers:
        options.extend(["--modifier", modifier.upper()])
    coordinates = ["200", "150"] if action == "click" else ["100", "100", "500", "300"]
    cli(headless_session.directory, action, *options, *coordinates)
    wait_until(
        lambda: any(
            event["event"] == "release" for event in input_events(headless_session)
        )
    )
    events = input_events(headless_session)
    buttons = [event for event in events if event["event"] in {"press", "release"}]
    assert [event["event"] for event in buttons] == ["press", "release"]
    expected_button = {"left": 1, "middle": 2, "right": 3}[button]
    for event in buttons:
        assert event["button"] == expected_button
        for modifier in ("ctrl", "shift", "alt"):
            assert event[modifier] == (modifier in modifiers)
    names = {"ctrl": "Control_L", "shift": "Shift_L", "alt": "Alt_L"}
    assert [event["key"] for event in events if event["event"] == "key-press"] == [
        names[modifier] for modifier in modifiers
    ]
    assert [event["key"] for event in events if event["event"] == "key-release"] == [
        names[modifier] for modifier in reversed(modifiers)
    ]
    if action == "drag":
        assert (buttons[0]["x"], buttons[0]["y"]) == (100, 100)
        motion = [
            event for event in events if event["event"] == "motion" and event["pressed"]
        ]
        assert len(motion) > 2
        for event in motion:
            assert event["middle"] == (button == "middle")
            assert event["right"] == (button == "right")
            for modifier in ("ctrl", "shift", "alt"):
                assert event[modifier] == (modifier in modifiers)
        assert (buttons[-1]["x"], buttons[-1]["y"]) == (500, 300)
    else:
        for event in buttons:
            assert (event["x"], event["y"]) == (200, 150)
    cli(headless_session.directory, "click", "600", "100")
    wait_until(
        lambda: sum(
            event["event"] == "release" for event in input_events(headless_session)
        )
        == 2
    )
    plain = [
        event for event in input_events(headless_session) if event["event"] == "press"
    ][-1]
    assert plain["button"] == 1
    assert not any(plain[modifier] for modifier in ("ctrl", "shift", "alt"))


# R-INPUT-1
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_input_devices_remain_between_commands(
    headless_session: HeadlessSession,
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    ready = next(
        event for event in input_events(headless_session) if event["event"] == "ready"
    )
    assert ready["pointer"] and ready["keyboard"]
    cli(headless_session.directory, "click", "--button", "right", "200", "150")
    cli(headless_session.directory, "key", "a")
    wait_until(
        lambda: any(
            event["event"] == "key-release" for event in input_events(headless_session)
        )
    )
    cli(
        headless_session.directory,
        "screenshot",
        "--delay",
        "0.2",
        str(headless_session.directory / "after.png"),
    )
    assert not any(
        event["event"] == "device-removed" for event in input_events(headless_session)
    )


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
@pytest.mark.parametrize("duration", [None, 0, 0.6])
def test_drag_delivers_paced_motion_and_release(
    headless_session: HeadlessSession, duration: float | None
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    options = [] if duration is None else ["--duration", str(duration)]
    cli(headless_session.directory, "drag", *options, "100", "100", "500", "300")
    wait_until(
        lambda: any(
            event["event"] == "release" for event in input_events(headless_session)
        )
    )
    events = input_events(headless_session)
    press = next(event for event in events if event["event"] == "press")
    release = next(event for event in events if event["event"] == "release")
    assert (press["x"], press["y"]) == (100, 100)
    assert (release["x"], release["y"]) == (500, 300)
    expected_duration = 0.4 if duration is None else duration
    elapsed = float(release["time"]) - float(press["time"])
    assert expected_duration * 0.9 <= elapsed < expected_duration + 2
    motion = [
        event for event in events if event["event"] == "motion" and event["pressed"]
    ]
    if expected_duration:
        intermediate = [event for event in motion if 100 < float(event["x"]) < 500]
        assert len(intermediate) >= 3
        for event in intermediate:
            # The path is straight, within integer-coordinate rounding.
            assert abs(float(event["y"]) - (100 + (float(event["x"]) - 100) / 2)) <= 1


@pytest.mark.integration
@pytest.mark.parametrize(
    "headless_session",
    ["probe", "x11-probe", "record-probe", "x11-record-probe"],
    indirect=True,
)
@pytest.mark.parametrize("action", ["move", "click", "scroll", "drag"])
@pytest.mark.parametrize("duration", [None, 0, 0.6])
def test_pointer_approach_uses_tracked_position(
    headless_session: HeadlessSession, action: str, duration: float | None
) -> None:
    wait_for_input_probe_window(headless_session)
    cli(headless_session.directory, "move", "100", "100", "--move-duration", "0")
    wait_until(
        lambda: any(
            event["event"] == "motion" and event["x"] == 100
            for event in input_events(headless_session)
        )
    )
    # A batch drag's endpoint becomes the next standalone command's start.
    plan = headless_session.directory / "position.json"
    plan.write_text(
        json.dumps(
            {
                "steps": [
                    {
                        "action": "drag",
                        "x1": 100,
                        "y1": 100,
                        "x2": 200,
                        "y2": 150,
                        "duration": 0,
                        "move_duration": 0,
                    }
                ]
            }
        )
    )
    cli(headless_session.directory, "batch", "--file", str(plan))
    wait_until(
        lambda: any(
            event["event"] == "release" and event["x"] == 200
            for event in input_events(headless_session)
        )
    )
    before = len(input_events(headless_session))
    options = [] if duration is None else ["--move-duration", str(duration)]
    arguments = ["500", "300"]
    if action == "scroll":
        arguments += ["down"]
    elif action == "drag":
        arguments += ["550", "325", "--duration", "0"]
    started = time.monotonic()
    cli(headless_session.directory, action, *arguments, *options)
    elapsed = time.monotonic() - started
    wait_until(
        lambda: any(
            event["event"] == "motion" and event["x"] == 500
            for event in input_events(headless_session)[before:]
        )
    )
    if action in {"click", "drag"}:
        wait_until(
            lambda: any(
                event["event"] == "release"
                for event in input_events(headless_session)[before:]
            )
        )
    events = input_events(headless_session)[before:]
    approach_events = events
    if action in {"click", "drag"}:
        press_index = next(
            index for index, event in enumerate(events) if event["event"] == "press"
        )
        approach_events = events[:press_index]
    # Every approach point must lie between the previous endpoint and the target.
    for event in approach_events:
        if event["event"] == "motion":
            assert 200 <= float(event["x"]) <= 500
            assert 150 <= float(event["y"]) <= 300
    intermediate = [
        event
        for event in events
        if event["event"] == "motion" and 200 < float(event["x"]) < 500
    ]
    expected = 0.3 if duration is None else duration
    assert elapsed >= expected * 0.9
    if expected:
        assert len(intermediate) >= 3
        for event in intermediate:
            assert not event["pressed"]
            assert abs(float(event["y"]) - (150 + (float(event["x"]) - 200) / 2)) <= 1
    else:
        assert not intermediate
    if action in {"click", "drag"}:
        press = next(event for event in events if event["event"] == "press")
        assert (press["x"], press["y"]) == (500, 300)


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
@pytest.mark.parametrize("action", ["move", "click", "scroll", "drag"])
def test_first_pointer_action_has_no_animation_delay(
    headless_session: HeadlessSession, action: str
) -> None:
    wait_for_input_probe_window(headless_session)
    arguments = ["200", "150", "--move-duration", "30"]
    if action == "scroll":
        arguments += ["down"]
    elif action == "drag":
        arguments += ["500", "300", "--duration", "0"]
    started = time.monotonic()
    cli(headless_session.directory, action, *arguments)
    assert time.monotonic() - started < 2
    wait_until(
        lambda: any(
            event["event"] == "motion" and event["x"] == 200
            for event in input_events(headless_session)
        )
    )
    if action in {"click", "drag"}:
        wait_until(
            lambda: any(
                event["event"] == "press" for event in input_events(headless_session)
            )
        )
        press = next(
            event
            for event in input_events(headless_session)
            if event["event"] == "press"
        )
        assert (press["x"], press["y"]) == (200, 150)


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
@pytest.mark.parametrize("action", ["move", "drag"])
def test_outside_display_position_tracks_the_edge(
    headless_session: HeadlessSession, action: str
) -> None:
    wait_for_input_probe_window(headless_session)
    cli(headless_session.directory, "move", "500", "150", "--move-duration", "0")
    if action == "drag":
        cli(
            headless_session.directory,
            "drag",
            "500",
            "150",
            "65535",
            "150",
            "--move-duration",
            "0",
            "--duration",
            "0",
        )
    else:
        cli(headless_session.directory, "move", "65535", "150", "--move-duration", "0")
    width = json.loads((headless_session.directory / "session.json").read_text())[
        "width"
    ]
    wait_until(
        lambda: any(
            event["event"] == "motion" and event["x"] == width - 1
            for event in input_events(headless_session)
        )
    )
    if action == "drag":
        wait_until(
            lambda: any(
                event["event"] == "release" for event in input_events(headless_session)
            )
        )
    before = len(input_events(headless_session))
    cli(headless_session.directory, "move", "500", "150", "--move-duration", "1")
    wait_until(
        lambda: any(
            event["event"] == "motion" and event["x"] == 500
            for event in input_events(headless_session)[before:]
        )
    )
    motion = [
        event
        for event in input_events(headless_session)[before:]
        if event["event"] == "motion"
    ]
    intermediate = [event for event in motion if 500 < float(event["x"]) < width - 1]
    assert len(intermediate) >= 3
    # The cursor must move inward throughout the animation, not only at its end.
    assert float(motion[-1]["time"]) - float(intermediate[0]["time"]) >= 0.5
    for event in motion:
        assert 500 <= float(event["x"]) <= width - 1
        assert event["y"] == 150


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
def test_recording_keeps_pointer_route_continuous(
    headless_session: HeadlessSession,
) -> None:
    wait_for_input_probe_window(headless_session)
    cli(headless_session.directory, "move", "100", "100", "--move-duration", "0")
    wait_until(
        lambda: any(
            event["event"] == "motion" and event["x"] == 100
            for event in input_events(headless_session)
        )
    )
    clip = headless_session.directory.parent / "continuous.mp4"
    cli(headless_session.directory, "record-start", str(clip))
    start = (100, 100)
    for end in ((500, 300), (200, 250), (550, 100)):
        before = len(input_events(headless_session))
        cli(
            headless_session.directory, "move", *map(str, end), "--move-duration", "0.6"
        )
        wait_until(
            lambda: any(
                event["event"] == "motion" and (event["x"], event["y"]) == end
                for event in input_events(headless_session)[before:]
            )
        )
        motion = [
            event
            for event in input_events(headless_session)[before:]
            if event["event"] == "motion"
        ]
        assert len(motion) >= 3
        for event in motion:
            x, y = float(event["x"]), float(event["y"])
            assert min(start[0], end[0]) <= x <= max(start[0], end[0])
            assert min(start[1], end[1]) <= y <= max(start[1], end[1])
            expected_y = start[1] + (x - start[0]) * (end[1] - start[1]) / (
                end[0] - start[0]
            )
            assert abs(y - expected_y) <= 1
        start = end
    cli(headless_session.directory, "record-stop")
    assert clip.stat().st_size > 0


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
@pytest.mark.parametrize(
    ("text", "interval"),
    [("Ab c", None), ("Ab c", 0), ("é中🙂a", None), ("é中🙂a", 0), ("é中🙂a", 5.5)],
)
def test_typing_paces_received_characters(
    headless_session: HeadlessSession, interval: float | None, text: str
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "click", "100", "425")
    options = [] if interval is None else ["--interval", str(interval)]
    cli(headless_session.directory, "type", *options, text)
    finished = time.monotonic()
    wait_until(
        lambda: any(
            event.get("text") == text for event in input_events(headless_session)
        )
    )
    events = [
        event for event in input_events(headless_session) if event["event"] == "text"
    ]
    assert [event["text"] for event in events] == [
        text[:end] for end in range(1, len(text) + 1)
    ]
    expected_interval = 0.08 if interval is None else interval
    # Check key receipt separately from text updates. Both input tools send zero
    # protocol timestamps, so allow 30 ms of observed GTK callback jitter.
    keys = [
        event
        for event in input_events(headless_session)
        if event["event"] == "key-press"
    ]
    assert len(keys) == len(text)
    for previous, current in zip(keys, keys[1:]):
        elapsed = float(current["time"]) - float(previous["time"])
        assert max(0, expected_interval * 0.9 - 0.03) <= elapsed < expected_interval + 2
    # A 16.5-second action exceeds both original deadlines. It must also return
    # without sleeping for another 5.5 seconds after the final character.
    assert finished - float(events[-1]["time"]) < 3


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None, "x11"], indirect=True)
def test_shortcuts_select_and_edit_text(headless_session: HeadlessSession) -> None:
    screenshot_path = headless_session.directory / "ready.png"

    def entry_is_visible() -> bool:
        cli(headless_session.directory, "screenshot", str(screenshot_path))
        with Image.open(screenshot_path) as image:
            return len(image.crop((40, 210, 440, 240)).getcolors() or []) > 1

    wait_until(entry_is_visible)
    cli(headless_session.directory, "click", "120", "100")
    cli(headless_session.directory, "type", "abcd")
    for chord in ["Left", "Left", "Delete", "BackSpace", "Shift+Right"]:
        cli(headless_session.directory, "key", chord)
    cli(headless_session.directory, "type", "Z")
    cli(headless_session.directory, "key", "Return")
    wait_until(
        lambda: "Entered: aZ\n" in (headless_session.directory / "app.log").read_text()
    )
    cli(headless_session.directory, "key", "Ctrl+A")
    cli(headless_session.directory, "type", "replaced")
    cli(headless_session.directory, "key", "Return")
    wait_until(
        lambda: "Entered: replaced\n"
        in (headless_session.directory / "app.log").read_text()
    )


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
@pytest.mark.parametrize(
    "chord,key,modifiers",
    [
        ("Ctrl+Shift+z", "Z", ["Control_L", "Shift_L"]),
        ("Alt+x", "x", ["Alt_L"]),
        ("Shift+a", "A", ["Shift_L"]),
        ("Shift+1", "exclam", ["Shift_L"]),
        ("Shift+Tab", "ISO_Left_Tab", ["Shift_L"]),
        ("Escape", "Escape", []),
        ("Up", "Up", []),
        ("Down", "Down", []),
        ("Space", "space", []),
        ("7", "7", []),
    ],
)
def test_key_combination_events(
    headless_session: HeadlessSession, chord: str, key: str, modifiers: list[str]
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "click", "100", "425")
    cli(headless_session.directory, "key", chord)
    expected = [
        *(("key-press", modifier) for modifier in modifiers),
        ("key-press", key),
        ("key-release", key),
        *(("key-release", modifier) for modifier in reversed(modifiers)),
    ]

    def keyboard_events() -> list[dict[str, str | float | bool]]:
        return [
            event
            for event in input_events(headless_session)
            if str(event["event"]).startswith("key-")
        ]

    wait_until(lambda: len(keyboard_events()) >= len(expected))
    events = keyboard_events()
    assert [(event["event"], event["key"]) for event in events] == expected
    key_press = events[len(modifiers)]
    assert key_press["ctrl"] == ("Control_L" in modifiers)
    assert key_press["shift"] == ("Shift_L" in modifiers)
    assert key_press["alt"] == ("Alt_L" in modifiers)
    # A following unmodified key must arrive with no modifiers still held.
    cli(headless_session.directory, "key", "q")
    wait_until(lambda: len(keyboard_events()) >= len(expected) + 2)
    final_press = keyboard_events()[-2]
    assert final_press["key"] == "q"
    assert not any(final_press[name] for name in ["ctrl", "shift", "alt"])


# R-INPUT-7, R-INPUT-8
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["keys", "x11-keys"], indirect=True)
def test_key_hold(headless_session: HeadlessSession, tmp_path: Path) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "click", "100", "200")
    plan = tmp_path / "hold.json"
    plan.write_text(
        json.dumps({"steps": [{"action": "key", "chord": "z+Right", "hold": 0.3}]})
    )
    for arguments, keys, hold in [
        (("key", "x"), ["x"], 0.05),
        (("key", "--hold", "0.3", "z+Right"), ["z", "Right"], 0.3),
        (("batch", "--file", str(plan)), ["z", "Right"], 0.3),
    ]:
        start = len(input_events(headless_session))
        cli(headless_session.directory, *arguments)

        def keyboard_events() -> list[dict[str, str | float | bool]]:
            return [
                event
                for event in input_events(headless_session)[start:]
                if str(event["event"]).startswith("key-")
            ]

        wait_until(lambda: len(keyboard_events()) >= 2 * len(keys))
        events = keyboard_events()
        assert [(event["event"], event["key"]) for event in events] == [
            *(("key-press", key) for key in keys),
            *(("key-release", key) for key in reversed(keys)),
        ]
        # A slow app can delay its own timestamps, so time the hold in the runner.
        log = headless_session.directory / "inputs.jsonl"
        started, ended = (
            json.loads(line) for line in log.read_text().splitlines()[-2:]
        )
        assert started["parameters"]["hold"] == hold
        assert ended["time"] - started["time"] >= hold


# R-INPUT-9
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["keys", "x11-keys"], indirect=True)
def test_modifier_lead(headless_session: HeadlessSession, tmp_path: Path) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "click", "100", "200")
    plan = tmp_path / "lead.json"
    plan.write_text(
        json.dumps(
            {
                "steps": [
                    {
                        "action": "key",
                        "chord": "Shift+F8",
                        "hold": 0,
                        "modifier_lead": 0.3,
                    }
                ]
            }
        )
    )
    for arguments, lead in [
        (("key", "--hold", "0", "Shift+F8"), 0.05),
        (("key", "--hold", "0", "--modifier-lead", "0.3", "Shift+F8"), 0.3),
        (("batch", "--file", str(plan)), 0.3),
    ]:
        start = len(input_events(headless_session))
        cli(headless_session.directory, *arguments)

        def keyboard_events() -> list[dict[str, str | float | bool]]:
            return [
                event
                for event in input_events(headless_session)[start:]
                if str(event["event"]).startswith("key-")
            ]

        wait_until(lambda: len(keyboard_events()) >= 4)
        events = keyboard_events()
        assert [(event["event"], event["key"]) for event in events] == [
            ("key-press", "Shift_L"),
            ("key-press", "F8"),
            ("key-release", "F8"),
            ("key-release", "Shift_L"),
        ]
        assert events[1]["shift"] and events[2]["shift"]
        # A busy app or display server can shorten the gaps it observes, so
        # time the lead in the runner; unit tests time each gap.
        log = headless_session.directory / "inputs.jsonl"
        started, ended = (
            json.loads(line) for line in log.read_text().splitlines()[-2:]
        )
        assert ended["time"] - started["time"] >= 2 * lead


# R-INPUT-2
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["keys", "x11-keys"], indirect=True)
def test_punctuation_navigation_and_function_shortcuts(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "click", "100", "200")
    # Verify the reported Preferences shortcut through the single-command path.
    cli(headless_session.directory, "key", "Ctrl+comma")
    wait_until(
        lambda: any(
            event.get("key") == "comma" for event in input_events(headless_session)
        )
    )
    comma = next(
        event for event in input_events(headless_session) if event.get("key") == "comma"
    )
    assert comma["ctrl"] and not comma["shift"] and not comma["alt"]
    start = len(input_events(headless_session))
    cases: list[tuple[str, str, bool, bool]] = []
    for name, literal, shifted in [
        ("comma", ",", "less"),
        ("period", ".", "greater"),
        ("slash", "/", "question"),
        ("minus", "-", "underscore"),
        ("equal", "=", "plus"),
        ("semicolon", ";", "colon"),
        ("apostrophe", "'", "quotedbl"),
        ("bracketleft", "[", "braceleft"),
        ("bracketright", "]", "braceright"),
        ("backslash", "\\", "bar"),
        ("grave", "`", "asciitilde"),
    ]:
        cases.extend(
            [
                (f"Ctrl+{name}", name, True, False),
                (f"Ctrl+{literal}", name, True, False),
                (f"Ctrl+Shift+{name}", shifted, True, True),
                (f"Ctrl+{shifted}", shifted, True, True),
            ]
        )
    for name, literal in [
        ("exclam", "!"),
        ("quotedbl", '"'),
        ("numbersign", "#"),
        ("dollar", "$"),
        ("percent", "%"),
        ("ampersand", "&"),
        ("parenleft", "("),
        ("parenright", ")"),
        ("asterisk", "*"),
        ("at", "@"),
        ("asciicircum", "^"),
    ]:
        cases.extend(
            [
                (f"Ctrl+{name}", name, True, True),
                (f"Ctrl+{literal}", name, True, True),
            ]
        )
    cases.extend(
        [
            ("Ctrl++", "plus", True, True),
            ("Alt+Home", "Home", False, False),
            ("End", "End", False, False),
            ("Page_Up", "Page_Up", False, False),
            ("Shift+Page_Down", "Page_Down", False, True),
            *((f"F{number}", f"F{number}", False, False) for number in range(1, 13)),
        ]
    )
    actions: list[dict[str, str]] = []
    for chord, _, _, _ in cases:
        actions.extend(
            [
                {"action": "key", "chord": chord},
                {"action": "key", "chord": "q"},
            ]
        )
    plan = tmp_path / "shortcuts.json"
    plan.write_text(json.dumps({"steps": actions}))
    result = json.loads(
        cli(headless_session.directory, "batch", "--file", str(plan)).stdout
    )
    assert result["status"] == "completed"
    assert result["completed_steps"] == len(actions)

    def presses() -> list[dict[str, str | float | bool]]:
        return [
            event
            for event in input_events(headless_session)[start:]
            if event["event"] == "key-press"
            and event["key"] not in {"Control_L", "Shift_L", "Alt_L"}
        ]

    wait_until(lambda: len(presses()) >= len(actions))
    events = presses()
    assert len(events) == len(actions)
    for index, (chord, key, ctrl, shift) in enumerate(cases):
        event, following = events[index * 2 : index * 2 + 2]
        assert (event["key"], event["ctrl"], event["shift"], event["alt"]) == (
            key,
            ctrl,
            shift,
            chord.startswith("Alt+"),
        ), chord
        assert following["key"] == "q"
        assert not any(following[name] for name in ["ctrl", "shift", "alt"]), chord


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["scroll"], indirect=True)
@pytest.mark.parametrize(
    "direction,reverse,axis", [("down", "up", "y"), ("right", "left", "x")]
)
def test_scroll_targets_pane_and_returns_to_start(
    headless_session: HeadlessSession, direction: str, reverse: str, axis: str
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "scroll", "900", "300", direction, "--ticks", "3")

    def position(pane: str) -> float:
        events = [
            event
            for event in input_events(headless_session)
            if event["event"] == "position"
            and event["pane"] == pane
            and event["axis"] == axis
        ]
        return float(events[-1]["value"]) if events else 0.0

    wait_until(lambda: position("right") > 0)
    assert position("left") == 0
    events = [
        event for event in input_events(headless_session) if event["event"] == "scroll"
    ]
    assert all(event["pane"] == "right" for event in events)
    assert sum(float(event[f"d{axis}"]) for event in events) == 3
    cli(headless_session.directory, "scroll", "900", "300", reverse, "--ticks", "3")
    wait_until(lambda: position("right") == 0)
    # Move to the other pane and use the default one-tick count.
    cli(headless_session.directory, "scroll", "300", "300", direction)
    wait_until(lambda: position("left") > 0)
    events = [
        event
        for event in input_events(headless_session)
        if event["event"] == "scroll" and event["pane"] == "left"
    ]
    assert sum(float(event[f"d{axis}"]) for event in events) == 1
    assert position("right") == 0


# R-INPUT-6
@pytest.mark.integration
@pytest.mark.parametrize(
    "headless_session", ["clipboard", "x11-clipboard"], indirect=True
)
def test_clipboard_copy_paste_survives_input_connections(
    headless_session: HeadlessSession,
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "click", "100", "425")
    for text in ["one", "two", "three"]:
        cli(headless_session.directory, "key", "Ctrl+a")
        cli(headless_session.directory, "type", "--interval", "0", text)
        for chord in ["Ctrl+a", "Ctrl+c"]:
            cli(headless_session.directory, "key", chord)
        # Tear down clients while the app owns a clipboard selection. Each
        # client also tries to overwrite it through VNC clipboard forwarding.
        for _ in range(100):
            disconnect_vnc_with_clipboard(headless_session.runtime_dir)
        for chord in ["Right", "Ctrl+v"]:
            cli(headless_session.directory, "key", chord)
        wait_until(
            lambda: any(
                event.get("text") == text * 2
                for event in input_events(headless_session)
            )
        )
    protocol_log = (headless_session.directory / "wayvnc.log").read_text()
    assert "create_virtual_keyboard(" in protocol_log
    assert "get_data_device(" not in protocol_log
    assert headless_session.process.poll() is None


def disconnect_vnc_with_clipboard(runtime_dir: Path) -> None:
    """Complete an RFB 3.8 handshake, send clipboard text, and disconnect."""
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(5)
        connection.connect(str(runtime_dir / "vnc.sock"))

        def receive(count: int) -> bytes:
            data = b""
            while len(data) < count:
                chunk = connection.recv(count - len(data))
                assert chunk, "VNC server disconnected during handshake"
                data += chunk
            return data

        assert receive(12) == b"RFB 003.008\n"
        connection.sendall(b"RFB 003.008\n")
        assert 1 in receive(receive(1)[0])  # Security type None.
        connection.sendall(b"\x01")
        assert receive(4) == bytes(4)  # SecurityResult success.
        connection.sendall(b"\x01")  # ClientInit: share the display.
        server_init = receive(24)
        receive(struct.unpack("!I", server_init[20:24])[0])
        text = b"remote clipboard must not replace application text"
        connection.sendall(struct.pack("!B3xI", 6, len(text)) + text)


@pytest.mark.integration
@pytest.mark.parametrize(
    "headless_session,size",
    [("large", (1600, 900)), ("odd", (1601, 901))],
    indirect=["headless_session"],
)
def test_custom_display_size(
    headless_session: HeadlessSession, size: tuple[int, int], tmp_path: Path
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    screenshot_path = tmp_path / "custom-size.png"
    cli(headless_session.directory, "screenshot", str(screenshot_path))
    with Image.open(screenshot_path) as image:
        assert image.size == size
    # This point is outside the default display. Check coordinates received by GTK.
    cli(headless_session.directory, "click", "1500", "300")
    wait_until(
        lambda: any(
            event["event"] == "release" for event in input_events(headless_session)
        )
    )
    release = next(
        event for event in input_events(headless_session) if event["event"] == "release"
    )
    assert (release["x"], release["y"]) == (1500, 300)
    cli(headless_session.directory, "click", "100", "425")
    cli(headless_session.directory, "type", "larger display")
    wait_until(
        lambda: any(
            event.get("text") == "larger display"
            for event in input_events(headless_session)
        )
    )
    headless_session.process.terminate()
    assert headless_session.process.wait(timeout=20) == 0
    if headless_session.clip is not None:
        assert len(clip_frames(headless_session.clip, size=size)) > 1


# R-INPUT-10
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
def test_unicode_text_and_later_ascii_input(headless_session: HeadlessSession) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "click", "100", "425")
    # Mixed case and Shift punctuation beside non-ASCII keep their exact form.
    text = (
        "-Café ÉTÉ été Ελληνικά Русский 日本語 😀 e\u0301 Hello, World! "
        '~@#$%^&*()_+{}|:"<>?'
    )
    cli(headless_session.directory, "type", "--interval", "0", "--", text)
    wait_until(
        lambda: any(
            event.get("text") == text for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "type", " ASCII!")
    wait_until(
        lambda: any(
            event.get("text") == text + " ASCII!"
            for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "key", "Ctrl+a")
    # Repeated characters reuse their mappings.
    cli(headless_session.directory, "type", "--interval", "0", "Été Hello!")
    cli(headless_session.directory, "key", "Shift+h")
    cli(headless_session.directory, "key", "Shift+1")
    cli(headless_session.directory, "type", "replaced")
    wait_until(
        lambda: any(
            event.get("text") == "Été Hello!H!replaced"
            for event in input_events(headless_session)
        )
    )


# R-REC-1
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None, True, "x11-record"], indirect=True)
def test_record_multiple_clips_without_restarting_app(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    metadata_path = headless_session.directory / "session.json"
    app_pid = json.loads(metadata_path.read_text())["processes"]["app"]
    if headless_session.clip is not None:
        cli(headless_session.directory, "record-stop")
        clip_frames(headless_session.clip)

    def rejected(*arguments: str) -> str:
        result = subprocess.run(
            ["framewisp", str(headless_session.directory), *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert result.returncode == 1, result.stderr
        assert headless_session.process.poll() is None
        return result.stderr

    assert "No recording" in rejected("record-stop")
    assert "Cannot record to" in rejected(
        "record-start", str(tmp_path / "missing" / "bad.mp4")
    )
    assert "reserved" in rejected("record-start", str(metadata_path))
    assert "File name too long" in rejected(
        "record-start", str(tmp_path / f"{'x' * 300}.mp4")
    )
    existing = tmp_path / "existing.mp4"
    existing.write_bytes(b"keep")
    assert "already exists" in rejected("record-start", str(existing))
    assert existing.read_bytes() == b"keep"
    # Rendering has its own tests, and its time depends on machine load.
    unrendered = ("--no-click-pings",)
    for index in range(2):
        cli(headless_session.directory, "click", "120", "100")
        cli(headless_session.directory, "key", "Ctrl+a")
        cli(headless_session.directory, "type", f"Setup {index}")
        clip = tmp_path / f"clip {index}.mp4"
        cli(headless_session.directory, "record-start", *unrendered, str(clip))
        assert not clip.exists()
        assert private_clip(tmp_path).stat().st_size > 0
        assert "recorder" in json.loads(metadata_path.read_text())["processes"]
        refused = tmp_path / "refused.mp4"
        assert "already active" in rejected("record-start", str(refused))
        assert not refused.exists()
        cli(headless_session.directory, "type", " recording")
        cli(headless_session.directory, "key", "Return")
        cli(
            headless_session.directory,
            "screenshot",
            "--delay",
            "0.2",
            str(tmp_path / "during.png"),
        )
        summary = json.loads(cli(headless_session.directory, "record-stop").stdout)
        assert summary["path"] == str(clip)
        assert summary["width"] == 1280 and summary["height"] == 720
        assert summary["duration_seconds"] > 0
        assert summary["size_bytes"] == clip.stat().st_size
        assert len(clip_frames(clip)) > 1
        metadata = json.loads(metadata_path.read_text())
        assert metadata["processes"]["app"] == app_pid
        assert "recorder" not in metadata["processes"]
        assert headless_session.process.poll() is None
        cli(headless_session.directory, "screenshot", str(tmp_path / "between.png"))

    final_clip = tmp_path / "shutdown.mp4"
    cli(headless_session.directory, "record-start", *unrendered, str(final_clip))
    headless_session.process.terminate()
    assert headless_session.process.wait(timeout=20) == 0
    clip_frames(final_clip)


# R-REC-2
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["odd"], indirect=True)
def test_record_start_rejects_odd_display(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    destination = tmp_path / "odd.mp4"
    result = subprocess.run(
        [
            "framewisp",
            str(headless_session.directory),
            "record-start",
            str(destination),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 1
    assert "even" in result.stderr
    assert not destination.exists()
    assert headless_session.process.poll() is None


def clip_patch(path: Path, second: float, x: int = 0, y: int = 0) -> bytes:
    return subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            str(second),
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            f"crop=600:64:{x + 340}:{y + 644}",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=20,
    ).stdout


def caption_patches(path: Path) -> list[bytes]:
    """Return the caption area of the clip, sampled five times per second."""
    data = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-vf",
            "fps=5,crop=600:64:340:644",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=20,
    ).stdout
    size = 600 * 64 * 3
    return [data[offset : offset + size] for offset in range(0, len(data), size)]


OVERLAY_CROP = 100


def pointer_overlay_frames(
    path: Path, x: int, y: int, *, contrast: int = 40
) -> list[int]:
    """List 30 fps frames with a centred click ping or hold disc around a display position.

    Red pixels exceed green and blue by more than `contrast`.
    """
    crop = f"crop={OVERLAY_CROP}:{OVERLAY_CROP}:{x - OVERLAY_CROP // 2}:{y - OVERLAY_CROP // 2}"
    data = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-vf",
            f"fps=30,{crop}",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    size = OVERLAY_CROP * OVERLAY_CROP * 3
    shown: list[int] = []
    for index in range(len(data) // size):
        frame = data[index * size : (index + 1) * size]
        points = [
            (offset % OVERLAY_CROP, offset // OVERLAY_CROP)
            for offset in range(OVERLAY_CROP * OVERLAY_CROP)
            if frame[offset * 3] - frame[offset * 3 + 1] > contrast
            and frame[offset * 3] - frame[offset * 3 + 2] > contrast
        ]
        if len(points) < 20:
            continue
        xs, ys = [point[0] for point in points], [point[1] for point in points]
        if (
            abs((min(xs) + max(xs)) / 2 - OVERLAY_CROP / 2) <= 2
            and abs((min(ys) + max(ys)) / 2 - OVERLAY_CROP / 2) <= 2
        ):
            shown.append(index)
    return shown


def clip_origin(headless_session: HeadlessSession) -> float:
    """Read the recorder's first captured-frame time; this file can't import framewisp."""
    timestamp = re.search(
        r"\.ready\((\d+), (\d+), (\d+)\)",
        (headless_session.directory / "recorder.log").read_text(),
    )
    assert timestamp is not None
    high, low, nanos = map(int, timestamp.groups())
    return (high << 32) + low + nanos / 1e9


def logged_buttons(
    headless_session: HeadlessSession,
) -> list[tuple[str, float, int, int]]:
    events = [
        json.loads(line)
        for line in (headless_session.directory / "inputs.jsonl")
        .read_text()
        .splitlines()
    ]
    return [
        (event["action"], event["time"], event["x"], event["y"])
        for event in events
        if event["event"] in {"press", "release"}
    ]


def perform_gestures(headless_session: HeadlessSession) -> None:
    cli(headless_session.directory, "click", "200", "150")
    cli(headless_session.directory, "click", "--count", "2", "500", "150")
    cli(headless_session.directory, "click", "--button", "right", "800", "150")
    cli(
        headless_session.directory,
        "drag",
        "--button",
        "middle",
        "200",
        "450",
        "700",
        "450",
    )
    time.sleep(0.8)


GESTURE_BUTTONS = [
    ("click", 200, 150),
    ("click", 500, 150),
    ("click", 500, 150),
    ("click", 800, 150),
    ("drag", 200, 450),
    ("drag", 700, 450),
]


def assert_click_pings_mark_gestures(
    headless_session: HeadlessSession, clip: Path, *, timed: bool = True
) -> None:
    buttons = logged_buttons(headless_session)[-len(GESTURE_BUTTONS) :]
    assert [(action, x, y) for action, _, x, y in buttons] == GESTURE_BUTTONS
    origin = clip_origin(headless_session)
    *presses, release = buttons
    # The drag's hold disc stops at its release and fades there; the translucent
    # fill stays visible for fewer frames than a click ping.
    hold_discs = pointer_overlay_frames(clip, release[2], release[3])
    assert (
        len(hold_discs) >= 3
    ), f"no hold disc at drag release ({release[2]}, {release[3]})"
    if timed:
        assert abs(hold_discs[0] / 30 - (release[1] - origin)) <= 0.05
    for action, moment, x, y in presses:
        click_pings = pointer_overlay_frames(clip, x, y)
        assert len(click_pings) >= 8, f"no click ping for {action} at ({x}, {y})"
        if timed:
            # A drag's translucent hold disc leaves the crop over a few frames and
            # skews the click ping's bounds. Only its early stroke is this red.
            opaque = pointer_overlay_frames(clip, x, y, contrast=120)
            first = min(when for _, when, px, py in buttons if (px, py) == (x, y))
            assert abs(opaque[0] / 30 - (first - origin)) <= 0.05
            assert any(abs(frame / 30 - (moment - origin)) <= 0.05 for frame in opaque)


# R-REC-5, R-REC-6
@pytest.mark.integration
@pytest.mark.parametrize(
    "headless_session", ["record-probe", "x11-record-probe"], indirect=True
)
def test_startup_clip_click_pings_gestures(headless_session: HeadlessSession) -> None:
    assert headless_session.clip is not None
    wait_for_input_probe_window(headless_session)
    perform_gestures(headless_session)
    cli(headless_session.directory, "stop")
    assert_click_pings_mark_gestures(headless_session, headless_session.clip)


# R-REC-5, R-REC-6, R-REC-8, R-REC-9, R-REC-11, R-LOG-4
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
@pytest.mark.parametrize(
    "options",
    [
        [],
        ["--pointer-captions", "all"],
        ["--console"],
        ["--compact"],
        ["--console", "--compact"],
    ],
)
def test_mid_session_clip_click_pings_gestures(
    headless_session: HeadlessSession, tmp_path: Path, options: list[str]
) -> None:
    compact = "--compact" in options
    wait_for_input_probe_window(headless_session)
    clip = tmp_path / "clip.mp4"
    cli(headless_session.directory, "record-start", *options, str(clip))
    started = time.monotonic()
    # Compaction cuts the gap between the opening and the first gesture's padding.
    time.sleep(4 if compact else 1.5)
    perform_gestures(headless_session)
    time.sleep(1.5)
    elapsed = time.monotonic() - started
    summary = json.loads(cli(headless_session.directory, "record-stop").stdout)
    if compact:
        assert summary["duration_seconds"] < elapsed - 1
    assert_click_pings_mark_gestures(headless_session, clip, timed=not compact)
    if "--pointer-captions" in options:
        drag_start = next(
            event
            for event in clip_inputs(headless_session, 0)
            if event["event"] == "start" and event["action"] == "drag"
        )
        assert drag_start["parameters"]["button"] == "middle"
        origin = clip_origin(headless_session)
        assert caption_differs(
            clip_patch(clip, drag_start["time"] - origin + 0.6),
            clip_patch(clip, 0.2),
        )


# R-REC-7, R-LOG-3
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_click_pings_are_per_clip_and_absent_from_screenshots(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_for_input_probe_window(headless_session)
    plain = tmp_path / "plain.mp4"
    cli(headless_session.directory, "record-start", "--no-click-pings", str(plain))
    cli(headless_session.directory, "click", "300", "200")
    time.sleep(0.8)
    cli(headless_session.directory, "record-stop")
    assert pointer_overlay_frames(plain, 300, 200) == []

    pinged = tmp_path / "pinged.mp4"
    cli(headless_session.directory, "record-start", str(pinged))
    shot = tmp_path / "shot.png"
    plan = tmp_path / "click.json"
    plan.write_text(
        json.dumps(
            {
                "steps": [{"action": "click", "x": 300, "y": 200, "move_duration": 0}],
                "screenshot": {"path": str(shot), "delay": 0.05},
            }
        )
    )
    subprocess.run(
        ["framewisp", str(headless_session.directory), "batch", "--file", str(plan)],
        check=True,
        capture_output=True,
        timeout=20,
    )
    moment = logged_buttons(headless_session)[-1][1]
    time.sleep(0.8)
    cli(headless_session.directory, "record-stop")
    # The batch captures 0.05 seconds after its press, inside the click ping the clip shows.
    click_pings = pointer_overlay_frames(pinged, 300, 200)
    origin = clip_origin(headless_session)
    assert any(abs(frame / 30 - (moment - origin)) <= 0.05 for frame in click_pings)
    with Image.open(shot) as screenshot:
        patch = screenshot.convert("RGB").crop((250, 150, 350, 250)).tobytes()
    assert not any(
        patch[offset] - patch[offset + 1] > 40 for offset in range(0, len(patch), 3)
    )


def exercise_console_clip(headless_session: HeadlessSession, tmp_path: Path) -> None:
    """Click and press a non-printing key, leaving time for its caption to end."""
    time.sleep(0.4)
    presses = sum(event["event"] == "press" for event in input_events(headless_session))
    cli(headless_session.directory, "click", "300", "200")
    wait_until(
        lambda: sum(
            event["event"] == "press" for event in input_events(headless_session)
        )
        > presses
    )
    press = [
        event for event in input_events(headless_session) if event["event"] == "press"
    ][-1]
    assert (press["x"], press["y"]) == (300, 200)
    cli(headless_session.directory, "key", "F8")
    shot = tmp_path / "console-clip.png"
    cli(headless_session.directory, "screenshot", str(shot))
    with Image.open(shot) as image:
        assert image.size == (1280, 720)
    time.sleep(1.2)


def check_console_clip(
    headless_session: HeadlessSession,
    clip: Path,
    summary: dict[str, Any],
    placement: tuple[str, int, str],
) -> None:
    """Check that the extended clip shows its overlays at the offset GUI."""
    position, pixels, captions = placement
    gui_x = pixels if position == "left" else 0
    gui_y = pixels if position == "top" else 0
    assert (summary["width"], summary["height"]) == (
        (1280 + pixels, 720) if position in {"left", "right"} else (1280, 720 + pixels)
    )
    assert len(pointer_overlay_frames(clip, gui_x + 300, gui_y + 200)) >= 8
    origin = clip_origin(headless_session)
    pressed = next(
        event["time"] - origin
        for event in reversed(clip_inputs(headless_session, 0))
        if event["event"] == "start" and event["action"] == "key"
    )
    shown = clip_patch(clip, pressed + 0.4, gui_x, gui_y)
    ended = clip_patch(clip, pressed + 1.1, gui_x, gui_y)
    assert caption_differs(shown, ended) is (captions == "non-text")


# R-REC-12, R-REC-13, R-REC-14, R-REC-15
@pytest.mark.integration
@pytest.mark.parametrize(
    ("headless_session", "placement"),
    CONSOLE_STARTS.items(),
    indirect=["headless_session"],
)
def test_startup_console_panel_extends_the_clip_around_the_gui(
    headless_session: HeadlessSession, tmp_path: Path, placement: tuple[str, int, str]
) -> None:
    assert headless_session.clip is not None
    wait_for_input_probe_window(headless_session)
    exercise_console_clip(headless_session, tmp_path)
    summary = json.loads(cli(headless_session.directory, "record-stop").stdout)
    check_console_clip(headless_session, headless_session.clip, summary, placement)


# R-REC-12, R-REC-13, R-REC-14, R-REC-15
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_later_clips_pick_their_own_console_panel(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_for_input_probe_window(headless_session)
    for index, placement in enumerate(
        [
            ("left", 640, "non-text"),
            ("right", 400, "non-text"),
            ("top", 200, "non-text"),
            ("bottom", 118, "none"),
        ]
    ):
        clip = tmp_path / f"clip-{index}.mp4"
        cli(
            headless_session.directory,
            "record-start",
            *console_options(*placement),
            str(clip),
        )
        exercise_console_clip(headless_session, tmp_path)
        summary = json.loads(cli(headless_session.directory, "record-stop").stdout)
        check_console_clip(headless_session, clip, summary, placement)


# R-REC-16, R-REC-17
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_rejected_console_panel_leaves_the_app_running(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_for_input_probe_window(headless_session)
    rejected = tmp_path / "rejected.mp4"
    for size in ("16000", "9" * 4299 + "8"):
        result = subprocess.run(
            [
                "framewisp",
                str(headless_session.directory),
                "record-start",
                "--console",
                "--console-size",
                size,
                str(rejected),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert result.returncode != 0
        assert "16384" in result.stderr
        assert "--console-size" in result.stderr
        assert not rejected.exists()
    for value, message in (
        (True, "console_panel must be null or an object"),
        (
            {"position": "left"},
            "console_panel requires only position, size and cell_scale",
        ),
        (
            {"position": "up", "size": 640, "cell_scale": 1},
            "console_panel position must be one of",
        ),
        ({"position": "left", "size": 641, "cell_scale": 1}, "must be even"),
        ({"position": "left", "size": True, "cell_scale": 1}, "positive even"),
        ({"position": "left", "size": 2, "cell_scale": 1}, "at least 312"),
        (
            {"position": "left", "size": 338, "cell_scale": 1.1},
            "at --console-cell-scale 1.1",
        ),
        ({"position": "left", "size": 640, "cell_scale": 0}, "from 1 to 58"),
        (
            {"position": "left", "size": int("9" * 4300), "cell_scale": 1},
            "at most 16384",
        ),
    ):
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(str(headless_session.runtime_dir / "command.sock"))
            request = {
                "command": "record-start",
                "session_directory": str(headless_session.directory.resolve()),
                "clip_destination": str(rejected),
                "key_captions": "non-text",
                "console_panel": value,
            }
            connection.sendall((json.dumps(request) + "\n").encode())
            reply = json.loads(connection.makefile().readline())
        assert message in reply["error"]
        assert not rejected.exists()
    assert headless_session.process.poll() is None
    cli(headless_session.directory, "status")
    accepted = tmp_path / "accepted.mp4"
    cli(headless_session.directory, "record-start", "--console", str(accepted))
    time.sleep(0.5)
    summary = json.loads(cli(headless_session.directory, "record-stop").stdout)
    assert summary["width"] == 1920


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_runner_rejects_non_boolean_click_pings(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(str(headless_session.runtime_dir / "command.sock"))
        request = {
            "command": "record-start",
            "session_directory": str(headless_session.directory.resolve()),
            "clip_destination": str(tmp_path / "rejected.mp4"),
            "key_captions": "non-text",
            "click_pings": "no",
        }
        connection.sendall((json.dumps(request) + "\n").encode())
        with connection.makefile("r") as response:
            assert json.loads(response.readline())["error"] == (
                "click_pings must be true or false"
            )


def request_reply(headless_session: HeadlessSession, message: bytes) -> bytes:
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(str(headless_session.runtime_dir / "command.sock"))
        connection.sendall(message)
        connection.shutdown(socket.SHUT_WR)
        return connection.makefile("rb").readline()


def assert_session_running(headless_session: HeadlessSession) -> None:
    status = json.loads(cli(headless_session.directory, "status").stdout)
    assert status["status"] == "running" and status["app"]["running"]
    assert headless_session.process.poll() is None


# R-CONTROL-1, R-CONTROL-2
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_unusable_clip_destination_leaves_the_app_running(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_for_input_probe_window(headless_session)
    session_dir = str(headless_session.directory.resolve())
    for destination, message in (
        (f"{tmp_path}/nul\0.mp4", "clip_destination is not a usable path"),
        (f"{tmp_path}/\ud800.mp4", "clip_destination is not a usable path"),
        # The failing stage depends on the Python version.
        (f"{tmp_path}/{'a' * 300}.mp4", ""),
    ):
        request = {
            "command": "record-start",
            "session_directory": session_dir,
            "clip_destination": destination,
            "key_captions": "non-text",
        }
        line = request_reply(headless_session, (json.dumps(request) + "\n").encode())
        assert_session_running(headless_session)
        error = json.loads(line)["error"]
        assert error and message in error
    assert list(tmp_path.glob("*.mp4")) == []
    accepted = tmp_path / "accepted.mp4"
    cli(headless_session.directory, "record-start", str(accepted))
    time.sleep(0.5)
    cli(headless_session.directory, "record-stop")
    assert accepted.stat().st_size > 0


# R-CONTROL-2
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_non_utf8_clip_destination_records(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_for_input_probe_window(headless_session)
    clip = tmp_path / "\udc80.mp4"
    request = {
        "command": "record-start",
        "session_directory": str(headless_session.directory.resolve()),
        "clip_destination": str(clip),
        "key_captions": "non-text",
    }
    line = request_reply(headless_session, (json.dumps(request) + "\n").encode())
    assert_session_running(headless_session)
    assert json.loads(line)["error"] is None
    time.sleep(0.5)
    cli(headless_session.directory, "record-stop")
    assert_session_running(headless_session)
    assert clip.stat().st_size > 0


# R-CONTROL-1, R-CONTROL-2
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_trickling_client_cannot_hold_the_command_loop(
    headless_session: HeadlessSession,
) -> None:
    wait_for_input_probe_window(headless_session)
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(str(headless_session.runtime_dir / "command.sock"))
        started = time.monotonic()
        while not select.select([connection], [], [], 0.3)[0]:
            # Without a total deadline, this client is never answered.
            assert time.monotonic() - started < 10
            connection.sendall(b" ")
        assert "Timed out waiting" in json.loads(connection.recv(4096))["error"]
    assert_session_running(headless_session)
    assert (
        json.loads(cli(headless_session.directory, "stop").stdout)["status"]
        == "stopped"
    )
    assert headless_session.process.wait(timeout=10) == 0


# R-CONTROL-1, R-CONTROL-2
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_malformed_requests_get_an_error_reply(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_for_input_probe_window(headless_session)
    session_dir = str(headless_session.directory.resolve())

    def encoded(request: dict[str, object]) -> bytes:
        return (
            json.dumps({"session_directory": session_dir} | request) + "\n"
        ).encode()

    not_requests = [
        b"",
        b"\n",
        b"not json\n",
        b"\xff\xfe\n",
        b'{"command"',
        b"[" * 100000 + b"\n",
        b'{"command": ' + b"9" * 5000 + b"}\n",
        b"[]\n",
    ]
    other_session = [
        (
            json.dumps({"session_directory": "/nonexistent", "command": name}) + "\n"
        ).encode()
        for name in ("stop", "status", "record-stop")
    ]
    bad_commands: list[dict[str, object]] = [
        {},
        {"command": 1},
        {"command": "unknown"},
        {"command": "record-start"},
        {
            "command": "record-start",
            "clip_destination": "x.mp4",
            "key_captions": "non-text",
        },
        {
            "command": "record-start",
            "clip_destination": "/tmp/x.mp4",
            "key_captions": [],
        },
        {
            "command": "record-start",
            "clip_destination": "/tmp/x.mp4",
            "key_captions": "non-text",
            "compact": "yes",
        },
        {"command": "move"},
        {"command": "click"},
        {"command": "drag"},
        {"command": "scroll"},
        {"command": "type"},
        {"command": "key"},
        {"command": "batch"},
        {"command": "move", "parameters": {"x": [], "y": 0}},
        {"command": "click", "parameters": {"x": 0, "y": 0, "button": []}},
        {"command": "type", "parameters": {"text": "\0", "interval": 0}},
        {"command": "key", "parameters": {"chord": "\ud800"}},
        {"command": "batch", "parameters": {"steps": [{"action": []}]}},
        {
            "command": "batch",
            "parameters": {
                "steps": [{"action": "move", "x": 0, "y": 0}],
                "screenshot": {"path": "/tmp/\ud800.png"},
            },
        },
    ]
    for message in (
        *not_requests,
        *other_session,
        *(encoded(command) for command in bad_commands),
    ):
        line = request_reply(headless_session, message)
        assert_session_running(headless_session)
        response = json.loads(line)
        assert isinstance(response["error"], str) and response["error"]
        assert response["data"] is None


# R-REC-7
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["no-click-pings"], indirect=True)
def test_startup_recording_honours_no_click_pings(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    assert headless_session.clip is not None
    wait_for_demo_app_frame(headless_session, tmp_path / "before.png")
    cli(headless_session.directory, "click", "300", "200")
    time.sleep(0.8)
    assert logged_buttons(headless_session)
    cli(headless_session.directory, "stop")
    assert pointer_overlay_frames(headless_session.clip, 300, 200) == []


# R-REC-10
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
@pytest.mark.parametrize("failure", ["unwritable-log", "malformed-input-log"])
@pytest.mark.parametrize("command", ["record-stop", "stop"])
def test_failed_click_ping_render_leaves_click_pings_only_clip_playable(
    headless_session: HeadlessSession, tmp_path: Path, failure: str, command: str
) -> None:
    wait_for_demo_app_frame(headless_session, tmp_path / "before.png")
    clip = tmp_path / "click pings only.mp4"
    cli(headless_session.directory, "record-start", str(clip))
    cli(headless_session.directory, "click", "120", "100")
    time.sleep(0.3)
    if failure == "unwritable-log":
        (headless_session.directory / "finalization.log").mkdir()
    else:
        (headless_session.directory / "finalization.log").write_text(
            "previous clip ffmpeg output\n"
        )
        with (headless_session.directory / "inputs.jsonl").open("a") as log:
            log.write("not json\n")
    result = subprocess.run(
        ["framewisp", str(headless_session.directory), command],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 1
    assert "raw clip remains" in result.stderr
    assert str(clip) in " ".join(result.stderr.split())
    if failure == "unwritable-log":
        assert "finalization.log" in result.stderr
    else:
        assert "inputs.jsonl" in result.stderr
        assert "finalization.log" not in result.stderr
    assert headless_session.process.wait(timeout=5) == 1
    assert not private_directories(clip.parent)
    assert len(clip_frames(clip)) > 1
    assert pointer_overlay_frames(clip, 120, 100) == []


def console_panel(path: Path, second: float) -> bytes:
    return subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            str(second),
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            "crop=640:720:1280:0",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=20,
    ).stdout


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["console", "x11-console"], indirect=True)
def test_console_panel_startup_and_later_clips(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    screenshot = tmp_path / "gui.png"
    wait_for_demo_app_frame(headless_session, screenshot)
    assert headless_session.clip is not None
    summary = json.loads(cli(headless_session.directory, "record-stop").stdout)
    assert (summary["width"], summary["height"]) == (1920, 720)
    assert len(clip_frames(headless_session.clip, size=(1920, 720))) > 1
    assert (headless_session.directory / "console.jsonl").stat().st_size > 0
    for captions in [False, True]:
        clip = tmp_path / f"console-{captions}.mp4"
        cli(
            headless_session.directory,
            "record-start",
            "--console",
            *(["--key-captions", "non-text"] if captions else []),
            str(clip),
        )
        time.sleep(0.4)
        cli(headless_session.directory, "type", "console output")
        cli(headless_session.directory, "key", "Return")
        wait_until(
            lambda: "Entered: console output"
            in (headless_session.directory / "app.log").read_text()
        )
        time.sleep(0.5)
        summary = json.loads(cli(headless_session.directory, "record-stop").stdout)
        assert (summary["width"], summary["height"]) == (1920, 720)
        early = console_panel(clip, 0.1)
        late = console_panel(clip, summary["duration_seconds"] - 0.2)
        assert len(early) == len(late) == 640 * 720 * 3
        assert sum(abs(a - b) for a, b in zip(early, late, strict=True)) > 100000
        cli(headless_session.directory, "screenshot", str(screenshot))
        with Image.open(screenshot) as image:
            assert image.size == (1280, 720)
        cli(headless_session.directory, "key", "Ctrl+a")
        cli(headless_session.directory, "key", "BackSpace")
    plain = tmp_path / "plain.mp4"
    cli(headless_session.directory, "record-start", str(plain))
    time.sleep(0.2)
    summary = json.loads(cli(headless_session.directory, "record-stop").stdout)
    assert (summary["width"], summary["height"]) == (1280, 720)
    cli(
        headless_session.directory,
        "record-start",
        "--console",
        str(tmp_path / "shutdown.mp4"),
    )
    stopped = json.loads(cli(headless_session.directory, "stop").stdout)
    assert stopped["clip"]["width"] == 1920
    assert headless_session.process.wait(timeout=20) == 0


# R-LOG-1, R-LOG-2, R-LOG-9, R-REC-4
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None, "x11"], indirect=True)
def test_captioned_clips_and_opt_out(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_for_demo_app_frame(headless_session, tmp_path / "before.png")
    cli(headless_session.directory, "click", "120", "100")
    cli(headless_session.directory, "type", "Setup outside the clip")
    cli(headless_session.directory, "key", "Ctrl+a")
    cli(headless_session.directory, "screenshot", str(tmp_path / "before.png"))
    # This region is below the demo app's controls and remains unchanged by input.
    with Image.open(tmp_path / "before.png") as screenshot:
        patch = screenshot.convert("RGB").crop((340, 644, 940, 708)).tobytes()
    for index, (mode, private) in enumerate(
        [("all", False), ("all", True), (None, False)]
    ):
        clip = tmp_path / f"clip-{index}.mp4"
        cli(
            headless_session.directory,
            "record-start",
            str(clip),
            *(["--key-captions", mode] if mode is not None else []),
        )
        cli(
            headless_session.directory,
            "screenshot",
            "--delay",
            "0.2",
            str(tmp_path / "idle.png"),
        )
        if private:
            plan = tmp_path / "private-input.json"
            plan.write_text(
                json.dumps(
                    {
                        "steps": [
                            {
                                "action": "type",
                                "text": "café 日本語 😀",
                                "interval": 0.12,
                                "private": True,
                            }
                        ]
                    }
                )
            )
            cli(headless_session.directory, "batch", "--file", str(plan))
            cli(headless_session.directory, "key", "--private", "Return")
        else:
            cli(
                headless_session.directory,
                "type",
                "--interval",
                "0.12",
                "café 日本語 😀",
            )
            cli(headless_session.directory, "key", "Return")
        cli(
            headless_session.directory,
            "screenshot",
            "--delay",
            "1",
            str(tmp_path / "after.png"),
        )
        cli(headless_session.directory, "record-stop")
        assert headless_session.process.poll() is None
        events = [
            json.loads(line)
            for line in (headless_session.directory / "inputs.jsonl")
            .read_text()
            .splitlines()
        ]
        typed_events = [event for event in events if event["action"] == "type"]
        assert all("text" not in event["parameters"] for event in typed_events)
        if private:
            assert [event["parameters"] for event in events[-4:]] == [
                {"interval": 0.12, "private": True}
            ] * 2 + [{"private": True, "hold": 0.05, "modifier_lead": 0.05}] * 2
        assert all(event["parameters"]["interval"] >= 0 for event in typed_events)
        assert all(
            event["returncode"] == 0 for event in events if event["event"] == "end"
        )
        if mode is not None and not private:
            # Use the recorder's captured-frame timestamp, not the command's launch time.
            timestamp = re.search(
                r"\.ready\((\d+), (\d+), (\d+)\)",
                (headless_session.directory / "recorder.log").read_text(),
            )
            assert timestamp is not None
            high, low, nanos = map(int, timestamp.groups())
            origin = (high << 32) + low + nanos / 1e9
            typed = next(
                event
                for event in reversed(events)
                if event["event"] == "start" and event["action"] == "type"
            )
            second = typed["time"] - origin + 0.4
            assert (
                max(abs(a - b) for a, b in zip(clip_patch(clip, 0), patch, strict=True))
                <= 3
            )
            changed = clip_patch(clip, second)
            assert (
                sum(abs(a - b) > 20 for a, b in zip(changed, patch, strict=True)) > 1000
            )
        else:
            assert (
                max(
                    abs(a - b)
                    for a, b in zip(clip_patch(clip, 0.8), patch, strict=True)
                )
                <= 3
            )
        with Image.open(tmp_path / "after.png") as screenshot:
            assert (
                screenshot.convert("RGB").crop((340, 644, 940, 708)).tobytes() == patch
            )
        cli(headless_session.directory, "key", "Ctrl+a")
        cli(headless_session.directory, "type", "Between clips")
    assert (
        "Entered: café 日本語 😀"
        in (headless_session.directory / "app.log").read_text()
    )


def exercise_caption_clip(headless_session: HeadlessSession) -> None:
    time.sleep(0.4)
    cli(headless_session.directory, "move", "300", "300", "--move-duration", "0")
    time.sleep(1.2)
    cli(headless_session.directory, "click", "300", "300", "--modifier", "ctrl")
    time.sleep(1.2)
    cli(headless_session.directory, "key", "Return")
    time.sleep(1.2)


def clip_inputs(headless_session: HeadlessSession, before: int) -> list[dict[str, Any]]:
    lines = (headless_session.directory / "inputs.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines[before:]]


def caption_differs(patch: bytes, other: bytes) -> bool:
    # A short caption is thin white text, so it changes few bytes of the patch.
    return sum(abs(a - b) > 20 for a, b in zip(patch, other, strict=True)) > 200


def check_clip_captions(
    headless_session: HeadlessSession,
    clip: Path,
    before: int,
    *,
    pointer: str | None,
    keys: bool,
) -> list[tuple[object, ...]]:
    """Check each input's caption, and return the clip's log without timestamps."""
    events = clip_inputs(headless_session, before)
    if pointer is not None or keys:
        timestamp = re.search(
            r"\.ready\((\d+), (\d+), (\d+)\)",
            (headless_session.directory / "recorder.log").read_text(),
        )
        assert timestamp is not None
        high, low, nanos = map(int, timestamp.groups())
        origin = (high << 32) + low + nanos / 1e9
        moved, clicked, pressed = (
            next(
                event["time"] - origin
                for event in events
                if event["event"] == "start" and event["action"] == action
            )
            for action in ("move", "click", "key")
        )
        idle = clip_patch(clip, moved - 0.15)
        assert caption_differs(clip_patch(clip, moved + 0.4), idle) is (
            pointer == "all"
        )
        assert caption_differs(clip_patch(clip, clicked + 0.4), idle) is (
            pointer is not None
        )
        assert caption_differs(clip_patch(clip, pressed + 0.4), idle) is keys
    else:
        # The app paints once at startup,
        # so a caption would make the patch change again after it first settles.
        frames = caption_patches(clip)
        settled = next(
            index
            for index, patch in enumerate(frames)
            if not caption_differs(patch, frames[-1])
        )
        assert not any(caption_differs(patch, frames[-1]) for patch in frames[settled:])
    return [
        (
            event["event"],
            event["action"],
            event["parameters"],
            event["returncode"],
            event["error"],
        )
        for event in events
    ]


# R-LOG-4
@pytest.mark.integration
@pytest.mark.parametrize(
    "headless_session,pointer,keys",
    [
        (True, None, False),
        ("captions-keys", None, True),
        ("captions-pointer", "all", False),
        ("captions-modifiers", "modifiers", False),
        ("captions-all", "all", True),
    ],
    indirect=["headless_session"],
)
def test_startup_clip_captions_selected_inputs(
    headless_session: HeadlessSession, tmp_path: Path, pointer: str | None, keys: bool
) -> None:
    assert headless_session.clip is not None
    wait_for_demo_app_frame(headless_session, tmp_path / "before.png")
    exercise_caption_clip(headless_session)
    cli(headless_session.directory, "record-stop")
    check_clip_captions(
        headless_session, headless_session.clip, 0, pointer=pointer, keys=keys
    )


# R-LOG-4, R-LOG-5
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_later_clips_caption_selected_inputs_and_keep_the_input_log(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_for_demo_app_frame(headless_session, tmp_path / "before.png")
    logged: list[list[tuple[object, ...]]] = []
    cases: list[tuple[list[str], str | None, bool]] = [
        ([], None, False),
        (["--key-captions", "non-text"], None, True),
        (["--pointer-captions", "all"], "all", False),
        (
            ["--pointer-captions", "modifiers", "--key-captions", "non-text"],
            "modifiers",
            True,
        ),
    ]
    for index, (options, pointer, keys) in enumerate(cases):
        clip = tmp_path / f"clip-{index}.mp4"
        before = len(clip_inputs(headless_session, 0))
        cli(headless_session.directory, "record-start", *options, str(clip))
        exercise_caption_clip(headless_session)
        cli(headless_session.directory, "record-stop")
        logged.append(
            check_clip_captions(
                headless_session, clip, before, pointer=pointer, keys=keys
            )
        )
    assert len(logged[0]) == 7
    assert all(entries == logged[0] for entries in logged)

    # Compaction treats an input as activity whether or not its clip captions it.
    clip = tmp_path / "compact.mp4"
    cli(
        headless_session.directory,
        "record-start",
        "--console",
        "--compact",
        "--key-captions",
        "non-text",
        str(clip),
    )
    time.sleep(4)
    cli(headless_session.directory, "move", "320", "320", "--move-duration", "0.6")
    time.sleep(2)
    summary = json.loads(cli(headless_session.directory, "record-stop").stdout)
    assert 3.5 <= summary["duration_seconds"] < 6
    assert summary["width"] == 1920


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
@pytest.mark.parametrize(
    "field,choices",
    [
        ("key_captions", "all, non-text"),
        ("pointer_captions", "all, modifiers"),
    ],
)
def test_runner_rejects_invalid_caption_mode(
    headless_session: HeadlessSession, tmp_path: Path, field: str, choices: str
) -> None:
    destination = tmp_path / "clip.mp4"
    for value in (True, "mouse", ["all"]):
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(str(headless_session.runtime_dir / "command.sock"))
            request = {
                "command": "record-start",
                "session_directory": str(headless_session.directory),
                "clip_destination": str(destination),
                field: value,
            }
            connection.sendall((json.dumps(request) + "\n").encode())
            reply = json.loads(connection.makefile().readline())
        assert reply["error"] == f"{field} must be one of {choices}"
        assert not destination.exists()


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None, "x11"], indirect=True)
def test_demo_app_word_selection_and_text_menu(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    log = headless_session.directory / "app.log"
    wait_until(lambda: "Demo app ready" in log.read_text())
    cli(headless_session.directory, "click", "120", "100")
    cli(headless_session.directory, "type", "alpha beta")
    cli(headless_session.directory, "click", "80", "100", "--count", "2")
    cli(headless_session.directory, "type", "café")
    wait_until(lambda: "Text: café beta\n" in log.read_text())
    cli(headless_session.directory, "click", "80", "100", "--button", "right")
    cli(
        headless_session.directory,
        "screenshot",
        "--delay",
        "0.2",
        str(tmp_path / "menu.png"),
    )
    # GTK's entry menu opens at the pointer; Select All is below Delete.
    cli(headless_session.directory, "click", "120", "265")
    cli(headless_session.directory, "key", "BackSpace")
    cli(headless_session.directory, "key", "Return")
    wait_until(lambda: "Entered: \n" in log.read_text())


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None, "x11"], indirect=True)
def test_demo_app_slider_scroll_and_reset(headless_session: HeadlessSession) -> None:
    log = headless_session.directory / "app.log"
    wait_until(lambda: "Demo app ready" in log.read_text())
    cli(headless_session.directory, "click", "54", "266")
    wait_until(lambda: "Option: True" in log.read_text())
    cli(
        headless_session.directory,
        "drag",
        "147",
        "382",
        "350",
        "382",
        "--duration",
        "0.4",
    )

    def value() -> int:
        return int(re.findall(r"Value: (\d+)", log.read_text())[-1])

    wait_until(lambda: "Value:" in log.read_text() and value() > 70)
    before = value()
    cli(headless_session.directory, "key", "Right")
    wait_until(lambda: value() == before + 1)

    def position() -> tuple[int, int]:
        matches = re.findall(r"Scroll: x=(\d+) y=(\d+)", log.read_text())
        if not matches:
            return (0, 0)
        x, y = matches[-1]
        return int(x), int(y)

    for direction in ["down", "right"]:
        cli(
            headless_session.directory,
            "scroll",
            "700",
            "250",
            direction,
            "--ticks",
            "3",
        )
    wait_until(lambda: all(coordinate > 0 for coordinate in position()))
    for direction in ["up", "left"]:
        cli(
            headless_session.directory,
            "scroll",
            "700",
            "250",
            direction,
            "--ticks",
            "8",
        )
    wait_until(lambda: position() == (0, 0))
    # GTK can report zero during overshoot; move far enough back into the content.
    for direction in ["down", "right"]:
        cli(
            headless_session.directory,
            "scroll",
            "700",
            "250",
            direction,
            "--ticks",
            "3",
        )
    wait_until(lambda: all(coordinate > 0 for coordinate in position()))
    cli(headless_session.directory, "click", "120", "100")
    # Submitting a long result must not push the neighboring Reset offscreen.
    text = "W" * 150
    cli(headless_session.directory, "type", "--interval", "0", text)
    cli(headless_session.directory, "key", "Return")
    wait_until(lambda: f"Entered: {text}\n" in log.read_text())
    cli(headless_session.directory, "click", "700", "513")
    wait_until(lambda: "Reset\n" in log.read_text())
    assert value() == 25
    assert position() == (0, 0)
    assert "Option: False\n" in log.read_text()
    assert "Text: \n" in log.read_text()
    # Reset returns focus to the entry, so the next keyboard-only action works.
    cli(headless_session.directory, "type", "fresh")
    cli(headless_session.directory, "key", "Return")
    wait_until(lambda: "Entered: fresh\n" in log.read_text())


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None, "x11"], indirect=True)
def test_demo_app_hover_tip_and_space_toggle(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    log = headless_session.directory / "app.log"
    wait_until(lambda: "Demo app ready" in log.read_text())
    cli(headless_session.directory, "move", "1100", "600")
    cli(headless_session.directory, "screenshot", str(tmp_path / "before.png"))
    cli(headless_session.directory, "move", "150", "266")
    cli(
        headless_session.directory,
        "screenshot",
        "--delay",
        "1",
        str(tmp_path / "tip.png"),
    )
    with (
        Image.open(tmp_path / "before.png") as before,
        Image.open(tmp_path / "tip.png") as after,
    ):
        # The tooltip appears below the option, outside the checkbox's hover styling.
        region = (20, 290, 480, 335)
        assert ImageChops.difference(before.crop(region), after.crop(region)).getbbox()
    cli(headless_session.directory, "click", "54", "266")
    wait_until(lambda: "Option: True\n" in log.read_text())
    cli(headless_session.directory, "key", "Space")
    wait_until(lambda: "Option: False\n" in log.read_text())


def runtime_dir_processes(runtime_dir: Path) -> list[int]:
    """Find processes started with `runtime_dir` as their XDG_RUNTIME_DIR."""
    marker = b"XDG_RUNTIME_DIR=" + os.fsencode(runtime_dir)
    found: list[int] = []
    for path in Path("/proc").glob("[0-9]*/environ"):
        try:
            environment = path.read_bytes().split(b"\0")
        except OSError:
            continue  # Other system processes can exit during enumeration.
        if marker in environment:
            found.append(int(path.parent.name))
    return found


# R-LIFE-2
@pytest.mark.integration
@pytest.mark.parametrize("missing_executable", [False, True])
def test_x11_failed_app_startup_cleans_up(
    tmp_path: Path, missing_executable: bool
) -> None:
    directory = tmp_path / "failed-session"
    for _ in range(2):
        app = (
            ["/framewisp-no-such-executable"]
            if missing_executable
            else [
                sys.executable,
                "-c",
                "import json, os; "
                "s = os.stat(f\"/tmp/.X11-unix/X{os.environ['DISPLAY'][1:]}\"); "
                "print(json.dumps({'runtime_directory': os.environ['XDG_RUNTIME_DIR'], "
                "'display': os.environ['DISPLAY'], 'socket': [s.st_ino, s.st_ctime_ns]}), flush=True); "
                "raise SystemExit(7)",
            ]
        )
        result = subprocess.run(
            ["framewisp", str(directory), "run", "--x11", "--", *app],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert result.returncode == (1 if missing_executable else 7), result.stderr
        assert not (directory / "session.json").exists()
        # The runtime directory is named after the session directory's identity.
        # Every session process inherits it, so leftovers keep it in their environ.
        info = directory.stat()
        runtime_dir = Path(tempfile.gettempdir()) / (
            f"framewisp-{os.getuid()}-{info.st_dev:x}-{info.st_ino:x}"
        )
        assert not runtime_dir.exists()
        assert not runtime_dir_processes(runtime_dir)
        if not missing_executable:
            started = json.loads((directory / "app.log").read_text())
            # The app saw the same runtime directory, so the missing-executable case checks
            # the right path too.
            assert Path(started["runtime_directory"]) == runtime_dir
            # Sway takes the lowest free X display number, so a concurrent
            # session may already own a new socket at this path.
            socket_path = Path("/tmp/.X11-unix") / f"X{started['display'][1:]}"
            try:
                left = socket_path.stat()
            except FileNotFoundError:
                pass
            else:
                assert [left.st_ino, left.st_ctime_ns] != started["socket"], socket_path


# R-INPUT-10
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["x11"], indirect=True)
def test_x11_unicode_mapping_limit_and_reuse(headless_session: HeadlessSession) -> None:
    log = headless_session.directory / "app.log"
    cli(headless_session.directory, "click", "120", "100")
    too_many = cjk(129)
    full = too_many[:128]
    result = subprocess.run(
        [
            "framewisp",
            str(headless_session.directory),
            "type",
            "--interval",
            "0",
            too_many,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 1
    assert "128 distinct" in result.stderr
    assert "Text:" not in log.read_text()
    for text in [full, too_many[:3], too_many[3:6]]:
        cli(headless_session.directory, "key", "Ctrl+a")
        cli(headless_session.directory, "type", "--interval", "0", text)
        cli(headless_session.directory, "key", "Return")
        wait_until(lambda: f"Entered: {text}\n" in log.read_text())

    # Unshifted ASCII beside non-ASCII and pure ASCII text need no mapping.
    for text in ["ab, " + full[0], "Ab!"]:
        cli(headless_session.directory, "key", "Ctrl+a")
        cli(headless_session.directory, "type", "--interval", "0", text)
        cli(headless_session.directory, "key", "Return")
        wait_until(lambda: f"Entered: {text}\n" in log.read_text())

    # A Shift character beside non-ASCII text does.
    for text in ["é", "A" + full[0]]:
        before = log.read_text()
        rejected = subprocess.run(
            ["framewisp", str(headless_session.directory), "type", text],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert rejected.returncode == 1
        assert "per session" in rejected.stderr
        assert log.read_text() == before


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["x11"], indirect=True)
def test_x11_busy_app_keeps_queued_unicode(headless_session: HeadlessSession) -> None:
    metadata = json.loads((headless_session.directory / "session.json").read_text())
    app_pid = metadata["processes"]["app"]
    cli(headless_session.directory, "click", "120", "100")
    os.kill(app_pid, signal.SIGSTOP)
    try:
        cli(headless_session.directory, "type", "é", "--interval", "0")
        cli(headless_session.directory, "type", "中", "--interval", "0")
    finally:
        os.kill(app_pid, signal.SIGCONT)
    cli(headless_session.directory, "key", "Return")
    wait_until(
        lambda: "Entered: é中\n" in (headless_session.directory / "app.log").read_text()
    )


def cjk(count: int, start: int = 0x4E00) -> str:
    """Return count distinct CJK ideographs, each needing its own X11 mapping."""
    return "".join(chr(start + index) for index in range(count))


def input_request(
    headless_session: HeadlessSession, action: str, parameters: dict[str, object]
) -> socket.socket:
    connection = socket.socket(socket.AF_UNIX)
    connection.settimeout(5)
    connection.connect(str(headless_session.runtime_dir / "command.sock"))
    connection.sendall(
        (
            json.dumps(
                {
                    "session_directory": str(headless_session.directory),
                    "command": action,
                    "parameters": parameters,
                }
            )
            + "\n"
        ).encode()
    )
    return connection


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
def test_cancel_approach_never_clicks_and_keeps_worker_available(
    headless_session: HeadlessSession,
) -> None:
    wait_for_input_probe_window(headless_session)
    cli(headless_session.directory, "move", "100", "100", "--move-duration", "0")
    wait_until(
        lambda: any(
            event["event"] == "motion" and event["x"] == 100
            for event in input_events(headless_session)
        )
    )
    before = len(input_events(headless_session))
    with input_request(
        headless_session,
        "click",
        {
            "x": 500,
            "y": 300,
            "button": "left",
            "count": 1,
            "modifier": ["shift"],
            "move_duration": 3,
        },
    ):
        wait_until(
            lambda: any(
                event["event"] == "motion" and float(event["x"]) >= 200
                for event in input_events(headless_session)[before:]
            )
        )
        cli(headless_session.directory, "status")
    # Drain the cancelled action before choosing the last received position.
    cli(headless_session.directory, "key", "q")
    wait_until(
        lambda: any(
            event["event"] == "key-release" and event["key"] == "q"
            for event in input_events(headless_session)[before:]
        )
    )
    stopped = [
        event
        for event in input_events(headless_session)[before:]
        if event["event"] == "motion"
    ][-1]
    resumed = len(input_events(headless_session))
    cli(headless_session.directory, "move", "500", "300")
    wait_until(
        lambda: any(
            event["event"] == "motion" and event["x"] == 500 and not event["shift"]
            for event in input_events(headless_session)[resumed:]
        )
    )
    events = input_events(headless_session)[before:]
    assert not any(event["event"] == "press" for event in events)
    motions = [
        event
        for event in input_events(headless_session)[resumed:]
        if event["event"] == "motion"
    ]
    assert len(motions) >= 3
    for event in motions:
        assert float(stopped["x"]) <= float(event["x"]) <= 500
        assert float(stopped["y"]) <= float(event["y"]) <= 300
        assert not event["shift"]


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
@pytest.mark.parametrize("action", ["click", "drag"])
def test_unchanged_pointer_position_adds_no_animation_delay(
    headless_session: HeadlessSession, action: str
) -> None:
    wait_for_input_probe_window(headless_session)
    cli(headless_session.directory, "move", "500", "300", "--move-duration", "0")
    wait_until(
        lambda: any(
            event["event"] == "motion" and event["x"] == 500
            for event in input_events(headless_session)
        )
    )
    # Even after an external warp, an unchanged tracked target must be sent.
    response = sway_request(
        headless_session.runtime_dir, 0, b"seat seat0 cursor set 100 100"
    )
    assert response[0]["success"]
    wait_until(
        lambda: any(
            event["event"] == "motion" and event["x"] == 100
            for event in input_events(headless_session)
        )
    )
    arguments = ["500", "300", "--move-duration", "3"]
    if action == "drag":
        arguments += ["550", "325", "--duration", "0"]
    started = time.monotonic()
    cli(headless_session.directory, action, *arguments)
    assert time.monotonic() - started < 2
    wait_until(
        lambda: any(
            event["event"] == "press" for event in input_events(headless_session)
        )
    )
    press = next(
        event for event in input_events(headless_session) if event["event"] == "press"
    )
    assert (press["x"], press["y"]) == (500, 300)


# R-INPUT-5
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
def test_concurrent_gestures_and_disconnect_release_input(
    headless_session: HeadlessSession,
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(
        headless_session.directory,
        "screenshot",
        str(headless_session.directory / "ready.png"),
    )
    with input_request(
        headless_session,
        "drag",
        {
            "x1": 100,
            "y1": 100,
            "x2": 500,
            "y2": 300,
            "duration": 30,
            "button": "left",
            "modifier": ["ctrl", "shift"],
        },
    ) as drag:
        wait_until(
            lambda: any(
                event["event"] == "press" for event in input_events(headless_session)
            )
        )
        with input_request(
            headless_session,
            "click",
            {"x": 600, "y": 100, "button": "right", "count": 1, "modifier": []},
        ) as click:
            started = time.monotonic()
            assert (
                json.loads(cli(headless_session.directory, "status").stdout)["status"]
                == "running"
            )
            assert time.monotonic() - started < 2
            assert (
                len(
                    [
                        event
                        for event in input_events(headless_session)
                        if event["event"] == "press"
                    ]
                )
                == 1
            )
            drag.close()
            response = json.loads(click.recv(4096))
            assert response["error"] is None
        wait_until(
            lambda: len(
                [
                    event
                    for event in input_events(headless_session)
                    if event["event"] == "release"
                ]
            )
            == 2
        )
    buttons = [
        event
        for event in input_events(headless_session)
        if event["event"] in {"press", "release"}
    ]
    assert [event["event"] for event in buttons] == [
        "press",
        "release",
        "press",
        "release",
    ]
    assert buttons[0]["ctrl"] and buttons[0]["shift"]
    assert buttons[2]["button"] == 3
    assert not buttons[2]["ctrl"] and not buttons[2]["shift"]
    logged = [
        json.loads(line)
        for line in (headless_session.directory / "inputs.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [(event["action"], event["event"]) for event in logged] == [
        ("drag", "start"),
        ("drag", "press"),
        ("drag", "end"),
        ("click", "start"),
        ("click", "press"),
        ("click", "end"),
    ]
    assert "cancelled" in logged[2]["error"]
    assert logged[5]["returncode"] == 0


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
@pytest.mark.parametrize(
    "text",
    [
        "abcd",
        "é中🙂a",
        # Its 47 Shift characters and 81 non-ASCII fill X11's 128 mappings.
        "".join(chr(code) for code in range(32, 127)) + cjk(81),
    ],
)
def test_cancel_paced_typing_and_stop(
    headless_session: HeadlessSession, text: str
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "click", "100", "425")
    with subprocess.Popen(
        [
            "framewisp",
            str(headless_session.directory),
            "type",
            text,
            "--interval",
            "30",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as typing:
        wait_until(
            lambda: any(
                event.get("text") == text[0] for event in input_events(headless_session)
            )
        )
        started = time.monotonic()
        typing.terminate()
        typing.wait(timeout=2)
        cli(headless_session.directory, "key", "b")
        assert time.monotonic() - started < 2
    wait_until(
        lambda: any(
            event.get("text") == text[0] + "b"
            for event in input_events(headless_session)
        )
    )
    logged = [
        json.loads(line)
        for line in (headless_session.directory / "inputs.jsonl")
        .read_text()
        .splitlines()
    ]
    assert all("text" not in event["parameters"] for event in logged)
    assert all(
        "chord" not in event["parameters"]
        for event in logged
        if event["action"] == "key"
    )
    assert any("cancelled" in (event["error"] or "") for event in logged)
    with input_request(
        headless_session,
        "drag",
        {
            "x1": 100,
            "y1": 100,
            "x2": 500,
            "y2": 300,
            "duration": 30,
            "button": "left",
            "modifier": ["ctrl"],
        },
    ) as drag:
        wait_until(
            lambda: any(
                event["event"] == "press" and event["ctrl"]
                for event in input_events(headless_session)
            )
        )
        started = time.monotonic()
        cli(headless_session.directory, "stop")
        assert time.monotonic() - started < 3
        assert "cancelled" in json.loads(drag.recv(4096))["error"]
    assert headless_session.process.wait(timeout=2) == 0


# R-INPUT-3, R-INPUT-4
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_reject_invalid_input_without_poisoning_connection(
    headless_session: HeadlessSession,
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    invalid: list[tuple[str, dict[str, object]]] = [
        ("key", {"chord": "ctrl+unsupported"}),
        (
            "drag",
            {
                "x1": 1,
                "y1": 1,
                "x2": 100,
                "y2": 100,
                "duration": -1,
                "button": "left",
                "modifier": ["ctrl"],
            },
        ),
        ("click", {"x": 1, "y": 1, "count": 1, "button": [], "modifier": []}),
        ("type", {"text": "a\nb", "interval": 0}),
        ("type", {"text": "é", "interval": 1e308}),
        (
            "drag",
            {
                "x1": 1,
                "y1": 1,
                "x2": 100,
                "y2": 100,
                "duration": 1e308,
                "button": "left",
                "modifier": ["ctrl"],
            },
        ),
    ]
    for action, parameters in invalid:
        with input_request(headless_session, action, parameters) as connection:
            assert json.loads(connection.recv(4096))["error"] is not None
    cli(headless_session.directory, "key", "a")
    wait_until(
        lambda: any(event.get("key") == "a" for event in input_events(headless_session))
    )
    assert not any(
        event.get("key") == "Control_L" for event in input_events(headless_session)
    )


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_lost_vnc_connection_does_not_replay_input(
    headless_session: HeadlessSession,
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(
        headless_session.directory,
        "screenshot",
        str(headless_session.directory / "ready.png"),
    )
    with input_request(
        headless_session,
        "drag",
        {
            "x1": 100,
            "y1": 100,
            "x2": 500,
            "y2": 300,
            "duration": 30,
            "button": "left",
            "modifier": ["ctrl"],
        },
    ) as drag:
        wait_until(
            lambda: any(
                event["event"] == "press" for event in input_events(headless_session)
            )
        )
        with input_request(headless_session, "key", {"chord": "z"}) as queued:
            metadata = json.loads(
                (headless_session.directory / "session.json").read_text()
            )
            os.kill(metadata["processes"]["wayvnc"], signal.SIGTERM)
            headless_session.process.wait(timeout=5)
            assert json.loads(drag.recv(4096))["error"] is not None
            assert json.loads(queued.recv(4096))["error"] is not None
    assert not any(event.get("key") == "z" for event in input_events(headless_session))
    assert not (headless_session.directory / "session.json").exists()


# R-INPUT-1
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["qt", "x11-qt"], indirect=True)
def test_qt_menu_survives_between_commands(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    log = headless_session.directory / "app.log"
    wait_until(lambda: "Menu probe ready" in log.read_text())
    # The QML component can finish before the compositor maps its window.
    cli(
        headless_session.directory,
        "screenshot",
        "--delay",
        "0.3",
        str(tmp_path / "ready.png"),
    )
    cli(headless_session.directory, "click", "200", "150", "--button", "right")
    wait_until(lambda: "Menu opened" in log.read_text())
    cli(
        headless_session.directory,
        "screenshot",
        "--delay",
        "0.3",
        str(tmp_path / "menu.png"),
    )
    assert "Menu closed" not in log.read_text()
    cli(headless_session.directory, "key", "Down")
    cli(headless_session.directory, "key", "Return")
    wait_until(lambda: "Item chosen" in log.read_text())


def inspect(target: HeadlessSession | Path, *arguments: str) -> dict[str, Any]:
    directory = target.directory if isinstance(target, HeadlessSession) else target
    result = subprocess.run(
        ["framewisp", str(directory), "inspect", "--json", *arguments],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode in {0, 1}, result.stderr
    observation: dict[str, Any] = json.loads(result.stdout)
    assert result.returncode == (0 if observation["status"] == "ok" else 1)
    return observation


def wait_for_control(target: HeadlessSession | Path, name: str) -> None:
    # GTK and Qt can finish exporting the tree after the app logs that it is ready.
    # Until then, inspect correctly reports "unsupported".
    observation: dict[str, Any] = {}

    def exported() -> int:
        nonlocal observation
        # The control can sit deep or after many nodes; the walk stops at the match.
        # These are the maximums in framewisp/inspection_limits.py.
        observation = inspect(
            target,
            *("--name", name, "--limit", "1"),
            *("--max-depth", "64", "--max-nodes", "4096"),
        )
        return cast(int, observation["match_count"])

    wait_until(
        exported,
        lambda: f"the app to export a control named {name!r} to the accessibility "
        f"tree. Last observation: status={observation['status']!r}, "
        f"reasons={observation['reasons']!r}, errors={observation['errors']!r}",
    )


@pytest.fixture
def exported_tree(headless_session: HeadlessSession) -> None:
    """Wait until the demo app has exported its accessibility tree.

    Use this in every test that inspects the tree or runs checks.
    """
    assert (
        headless_session.control is not None
    ), "Name a control for this app in the headless_session fixture"
    wait_for_control(headless_session, headless_session.control)


# R-PORTAL-1
@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", [None, "x11"], indirect=True)
def test_demo_app_saves_and_opens_text(headless_session: HeadlessSession) -> None:
    directory = headless_session.directory

    def button(name: str) -> dict[str, int]:
        targets: list[dict[str, int]] = []

        def find() -> bool:
            nonlocal targets
            observation = inspect(
                headless_session,
                *("--role", "button", "--name", name),
                *("--max-depth", "64", "--max-nodes", "4096"),
            )
            targets = [
                match["display_bounds"]
                for match in observation["matches"]
                if match["name"] == name and match["display_bounds"]
            ]
            return bool(targets)

        wait_until(find, lambda: f"a button named {name!r} with display bounds")
        return targets[0]

    def click(name: str) -> None:
        bounds = button(name)
        cli(
            directory,
            "click",
            str(bounds["x"] + bounds["width"] // 2),
            str(bounds["y"] + bounds["height"] // 2),
        )

    def logged(line: str) -> bool:
        return line in (directory / "app.log").read_text().splitlines()

    path = headless_session.runtime_dir / "app" / "home" / "text.txt"
    cli(directory, "click", "240", "100")
    cli(directory, "type", "--interval", "0", "Kept in a file")
    wait_until(lambda: logged("Text: Kept in a file"))
    click("Save text")
    click("Save")
    wait_until(lambda: logged(f"Saved: {path}"))
    assert path.read_text() == "Kept in a file"
    path.write_text("Changed on disk")
    click("Open text")
    # Display bounds show that the dialog is mapped, so it has the keyboard focus.
    button("Cancel")
    cli(directory, "key", "ctrl+l")
    cli(directory, "type", path.name)
    click("Open")
    wait_until(lambda: logged(f"Opened: {path}"))
    assert logged("Text: Changed on disk")


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", [None, "x11"], indirect=True)
def test_inspect_reads_demo_app_without_screenshots(
    headless_session: HeadlessSession,
) -> None:
    wait_until(
        lambda: "Demo app ready" in (headless_session.directory / "app.log").read_text()
    )
    button = inspect(headless_session, "--role", "button", "--name", "Apply text")
    assert button["status"] == "ok", button
    assert button["match_count"] == 1
    nodes = button["matches"]
    assert isinstance(nodes, list)
    assert nodes[0]["name"] == "Apply text"
    assert nodes[0]["bounds"]["coordinate_space"] == "window"
    assert nodes[0]["bounds"]["width"] == 400
    cli(headless_session.directory, "click", "120", "100")
    cli(headless_session.directory, "type", "--interval", "0", "Inspected text")
    cli(headless_session.directory, "click", "120", "170")
    entry = inspect(headless_session, "--role", "text box", "--text", "Inspected text")
    assert entry["status"] == "ok", entry
    assert entry["match_count"] == 1
    label = inspect(
        headless_session, "--role", "label", "--text", "Applied: Inspected text"
    )
    assert label["status"] == "ok", label
    assert label["match_count"] == 1
    cli(headless_session.directory, "click", "54", "266")
    toggle = inspect(headless_session, "--role", "checkbox")
    toggles = toggle["matches"]
    assert isinstance(toggles, list)
    assert "checked" in toggles[0]["states"]
    slider = inspect(headless_session, "--role", "slider")
    sliders = slider["matches"]
    assert isinstance(sliders, list)
    assert sliders[0]["value"] == 25
    # A fresh request rereads the app; observation IDs are never reusable selectors.
    cli(headless_session.directory, "click", "700", "513")
    reset = inspect(headless_session, "--text", "Applied: Inspected text")
    assert reset["status"] == "ok", reset
    assert reset["match_count"] == 0
    assert reset["observation_id"] != label["observation_id"]


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
def test_inspect_bounds_and_duplicate_matches(
    headless_session: HeadlessSession,
) -> None:
    wait_until(
        lambda: "Demo app ready" in (headless_session.directory / "app.log").read_text()
    )
    # GTK exposes both the button and its child label with the same name.
    duplicates = inspect(headless_session, "--name", "Apply text")
    assert duplicates["status"] == "ok", duplicates
    assert duplicates["match_count"] == 2
    for args, reason in (
        (("--limit", "1"), "limit"),
        (("--max-depth", "1"), "max-depth"),
        (("--max-nodes", "2"), "max-nodes"),
    ):
        bounded = inspect(headless_session, *args)
        assert bounded["status"] == "partial", bounded
        assert reason in bounded["reasons"]
        assert any(
            f"--{reason}" in hint and "maximum" in hint for hint in bounded["hints"]
        )
    missing = inspect(headless_session, "--name", "No such widget")
    assert missing["status"] == "ok", missing
    assert missing["matches"] == []
    cli(headless_session.directory, "type", "--interval", "0", "z" * 1100)
    wait_until(
        lambda: "Text: " + "z" * 1100 + "\n"
        in (headless_session.directory / "app.log").read_text()
    )
    truncated = inspect(headless_session, "--role", "text box")
    assert truncated["status"] == "partial", truncated
    assert "text-limit" in truncated["reasons"]
    nodes: list[dict[str, Any]] = truncated["matches"]
    text = nodes[0]["text"]
    assert isinstance(text, str)
    assert len(text) == 1024
    assert len(json.dumps(truncated)) < 10000


# R-INSPECT-5, R-INSPECT-6
@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
def test_inspect_unresponsive_app_does_not_block_runner(
    headless_session: HeadlessSession,
) -> None:
    wait_until(
        lambda: "Demo app ready" in (headless_session.directory / "app.log").read_text()
    )
    assert inspect(headless_session, "--name", "Apply text")["status"] == "ok"
    metadata = json.loads((headless_session.directory / "session.json").read_text())
    pid = metadata["processes"]["app"]
    os.kill(pid, signal.SIGSTOP)
    try:
        started = time.monotonic()
        timed_out = inspect(headless_session, "--timeout", "0.2")
        assert timed_out["status"] == "timeout", timed_out
        assert "app-unresponsive" in timed_out["reasons"], timed_out
        assert timed_out["longest_call_ms"] >= 160
        assert timed_out["errors"]
        assert time.monotonic() - started < 2
        assert (
            json.loads(cli(headless_session.directory, "status").stdout)["status"]
            == "running"
        )
    finally:
        os.kill(pid, signal.SIGCONT)
    assert inspect(headless_session, "--name", "Apply text")["status"] == "ok"


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", ["qt", "x11-qt"], indirect=True)
def test_inspect_qt_controls_and_popup_gap(headless_session: HeadlessSession) -> None:
    wait_until(
        lambda: "Menu probe ready"
        in (headless_session.directory / "app.log").read_text()
    )
    cli(headless_session.directory, "click", "--button", "right", "500", "300")
    wait_until(
        lambda: "Menu opened" in (headless_session.directory / "app.log").read_text()
    )
    item = inspect(headless_session, "--name", "Inspection button")
    assert item["status"] == "ok", item
    assert item["match_count"] == 1
    # The tested Qt Quick Popup.Window is omitted from the accessible tree.
    popup = inspect(headless_session, "--name", "Choose this item")
    assert popup["status"] == "ok", popup
    assert popup["match_count"] == 0
    cli(headless_session.directory, "key", "Escape")
    cli(headless_session.directory, "click", "--button", "right", "500", "300")
    again = inspect(headless_session, "--name", "Inspection button")
    assert again["status"] == "ok", again
    assert again["observation_id"] != item["observation_id"]


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("app", ["framewisp-demo", "sleep"])
def test_inspection_private_buses_and_unsupported_apps(
    headless_session: HeadlessSession, tmp_path: Path, app: str
) -> None:
    first = json.loads((headless_session.directory / "session.json").read_text())
    second = tmp_path / "second"
    log = tmp_path / "second-runner.log"
    command = (
        [sys.executable, "-c", "import time; time.sleep(60)"]
        if app == "sleep"
        else [app]
    )
    with log.open("w") as output:
        runner = subprocess.Popen(
            [
                "framewisp",
                str(second),
                "run",
                "--",
                *command,
            ],
            env=os.environ
            | {
                "AT_SPI_BUS_ADDRESS": first["accessibility_bus"],
                "DBUS_SESSION_BUS_ADDRESS": first["accessibility_bus"],
            },
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:

        def ready() -> bool:
            assert runner.poll() is None, log.read_text()
            return "Session ready:" in log.read_text()

        wait_until(ready)
        metadata = json.loads((second / "session.json").read_text())
        assert metadata["accessibility_bus"] != first["accessibility_bus"]
        if app == "framewisp-demo":
            wait_until(lambda: "Demo app ready" in (second / "app.log").read_text())
            wait_for_control(second, "Apply text")
            cli(second, "type", "--interval", "0", "Second session only")
            result = json.loads(
                cli(second, "inspect", "--json", "--text", "Second session only").stdout
            )
            assert result["match_count"] == 1
            assert (
                inspect(headless_session, "--text", "Second session only")[
                    "match_count"
                ]
                == 0
            )
        else:
            result = subprocess.run(
                ["framewisp", str(second), "inspect", "--json"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            assert result.returncode == 1
            assert json.loads(result.stdout)["status"] == "unsupported"
        cli(second, "stop")
        assert runner.wait(timeout=10) == 0
        assert not Path(metadata["runtime_directory"]).exists()
        for pid in metadata["processes"].values():
            assert not Path(f"/proc/{pid}").exists()
        assert (
            inspect(headless_session, "--role", "button", "--name", "Apply text")[
                "status"
            ]
            == "ok"
        )
    finally:
        if runner.poll() is None:
            runner.terminate()
        runner.wait(timeout=20)


# R-CHECK-3, R-INPUT-10
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None, "x11"], indirect=True)
def test_batch_cli_unicode_screenshot_and_logs(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_until(
        lambda: "Demo app ready" in (headless_session.directory / "app.log").read_text()
    )
    cli(
        headless_session.directory,
        "screenshot",
        "--delay",
        "0.2",
        str(tmp_path / "ready.png"),
    )
    plan = tmp_path / "batch.json"
    screenshot_path = tmp_path / "result.png"
    actions = [
        {"action": "click", "x": 120, "y": 100},
        {"action": "type", "text": "HelloGUI é中", "interval": 0},
        {"action": "key", "chord": "Shift+a"},
        {"action": "key", "chord": "Return"},
    ]
    plan.write_text(
        json.dumps({"steps": actions, "screenshot": {"path": str(screenshot_path)}})
    )
    result = json.loads(
        cli(headless_session.directory, "batch", "--file", str(plan)).stdout
    )
    assert result["status"] == "completed"
    assert result["verified"] is None
    assert result["completed_steps"] == 4
    assert result["failed_index"] is None
    assert result["failed_phase"] is None
    assert result["artifacts"] == [str(screenshot_path)]
    assert result["duration_seconds"] >= sum(
        item["duration_seconds"] for item in result["results"]
    )
    assert result["screenshot_seconds"] > 0
    with Image.open(screenshot_path) as image:
        assert image.size == (1280, 720)
    wait_until(
        lambda: "Entered: HelloGUI é中A\n"
        in (headless_session.directory / "app.log").read_text()
    )
    logged = [
        json.loads(line)
        for line in (headless_session.directory / "inputs.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [(event["action"], event["event"]) for event in logged] == [
        ("click", "start"),
        ("click", "press"),
        ("click", "end"),
        *(
            (name, phase)
            for name in ("type", "key", "key")
            for phase in ("start", "end")
        ),
    ]
    assert all(event["returncode"] == 0 for event in logged if event["event"] == "end")
    assert all(a["time"] <= b["time"] for a, b in zip(logged, logged[1:]))
    assert "text" not in logged[3]["parameters"]
    assert "chord" not in logged[5]["parameters"]
    assert logged[7]["parameters"]["chord"] == "Return"


# R-BATCH-1
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_batch_validates_later_steps_and_screenshot_before_input(
    headless_session: HeadlessSession,
) -> None:
    before = (headless_session.directory / "inputs.jsonl").read_text()
    invalid: list[dict[str, object]] = [
        {
            "steps": [
                {"action": "key", "chord": "a"},
                {"action": "key", "chord": "bad"},
            ]
        },
        {
            "steps": [{"action": "key", "chord": "a"}],
            "screenshot": {"path": str(headless_session.directory / "session.json")},
        },
        {
            "steps": [{"action": "key", "chord": "a"}],
            "screenshot": {
                "path": str(headless_session.directory / "missing" / "image.png")
            },
        },
        {
            "steps": [
                {"action": "key", "chord": "a"},
                check_step("assert", "Done") | {"limits": {"max_nodes": True}},
            ]
        },
    ]
    for parameters in invalid:
        with input_request(headless_session, "batch", parameters) as connection:
            assert json.loads(connection.recv(4096))["error"] is not None
    assert (headless_session.directory / "inputs.jsonl").read_text() == before
    cli(headless_session.directory, "key", "a")


# R-BATCH-2
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_batch_no_interleaving_through_final_screenshot(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_until(
        lambda: "Demo app ready" in (headless_session.directory / "app.log").read_text()
    )
    cli(headless_session.directory, "click", "120", "100")
    with input_request(
        headless_session,
        "batch",
        {
            "steps": [
                {"action": "type", "text": "ab", "interval": 0.3},
                {"action": "key", "chord": "Return"},
            ],
            "screenshot": {"path": str(tmp_path / "batch.png"), "delay": 0.3},
        },
    ) as first:
        wait_until(
            lambda: '"action": "type"'
            in (headless_session.directory / "inputs.jsonl").read_text()
        )
        with input_request(
            headless_session,
            "batch",
            {"steps": [{"action": "type", "text": "c", "interval": 0}]},
        ) as second:
            assert (
                json.loads(cli(headless_session.directory, "status").stdout)["status"]
                == "running"
            )
            assert json.loads(first.recv(8192))["error"] is None
            assert json.loads(second.recv(8192))["error"] is None
    logged = [
        json.loads(line)
        for line in (headless_session.directory / "inputs.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [event["action"] for event in logged if event["event"] == "start"] == [
        "click",
        "type",
        "key",
        "type",
    ]
    assert logged[-2]["time"] - logged[-3]["time"] >= 0.3
    wait_until(
        lambda: "Entered: ab\n" in (headless_session.directory / "app.log").read_text()
    )


# R-INPUT-10
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["x11"], indirect=True)
@pytest.mark.parametrize(
    "existing,texts,failed",
    [
        (0, [cjk(129)], 1),
        (0, [cjk(64), cjk(65, 0x4F00)], 2),
        (1, [cjk(64), cjk(64, 0x4F00)], 2),
        # Shift characters count beside non-ASCII; unshifted ASCII and pure
        # ASCII text never take a mapping.
        (0, ["abc" + cjk(126) + "A", "XYZ", "BC" + cjk(1)], 3),
    ],
)
def test_batch_checks_x11_capacity_before_input(
    headless_session: HeadlessSession,
    tmp_path: Path,
    existing: int,
    texts: list[str],
    failed: int,
) -> None:
    if existing:
        cli(headless_session.directory, "type", "é", "--interval", "0")
    before = (headless_session.directory / "inputs.jsonl").read_text()
    plan = tmp_path / "batch.json"
    plan.write_text(
        json.dumps(
            {
                "steps": [
                    {"action": "key", "chord": "a"},
                    *(
                        {"action": "type", "text": text, "interval": 0}
                        for text in texts
                    ),
                    {"action": "key", "chord": "z"},
                ],
                "screenshot": {"path": str(tmp_path / "never.png")},
            }
        )
    )
    response = subprocess.run(
        ["framewisp", str(headless_session.directory), "batch", "--file", str(plan)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert response.returncode == 1
    result = json.loads(response.stdout)
    assert result["status"] == "failed"
    assert result["completed_steps"] == 0
    assert result["failed_index"] == failed
    assert result["failed_phase"] == "validation"
    assert result["results"] == []
    assert (headless_session.directory / "inputs.jsonl").read_text() == before
    assert "per session" in result["error"]
    assert result["artifacts"] == []
    assert not (tmp_path / "never.png").exists()
    cli(headless_session.directory, "key", "b")


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_batch_screenshot_failure_keeps_completed_results(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    parent = tmp_path / "removed"
    parent.mkdir()
    with input_request(
        headless_session,
        "batch",
        {
            "steps": [{"action": "key", "chord": "a"}],
            "screenshot": {"path": str(parent / "image.png"), "delay": 0.5},
        },
    ) as connection:
        wait_until(
            lambda: '"event": "end"'
            in (headless_session.directory / "inputs.jsonl").read_text()
        )
        parent.rmdir()
        response = json.loads(connection.recv(8192))
    result = response["data"]
    assert response["error"] is not None
    assert result["completed_steps"] == 1
    assert result["failed_index"] is None
    assert result["failed_phase"] == "screenshot"
    assert result["artifacts"] == []
    cli(headless_session.directory, "key", "b")


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe", "x11-probe"], indirect=True)
def test_batch_disconnect_releases_gesture_and_skips_tail(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "screenshot", str(tmp_path / "ready.png"))
    with input_request(
        headless_session,
        "batch",
        {
            "steps": [
                {
                    "action": "drag",
                    "x1": 100,
                    "y1": 100,
                    "x2": 500,
                    "y2": 300,
                    "duration": 30,
                    "modifier": ["ctrl", "shift"],
                },
                {"action": "key", "chord": "z"},
            ],
            "screenshot": {"path": str(tmp_path / "never.png")},
        },
    ) as batch:
        wait_until(
            lambda: any(
                event["event"] == "press" for event in input_events(headless_session)
            )
        )
        batch.close()
        cli(headless_session.directory, "click", "600", "100", "--button", "right")
    wait_until(
        lambda: len(
            [e for e in input_events(headless_session) if e["event"] == "release"]
        )
        == 2
    )
    presses = [e for e in input_events(headless_session) if e["event"] == "press"]
    assert not presses[1]["ctrl"] and not presses[1]["shift"]
    assert not any(e.get("key") == "z" for e in input_events(headless_session))
    assert not (tmp_path / "never.png").exists()
    logged = [
        json.loads(line)
        for line in (headless_session.directory / "inputs.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [e["action"] for e in logged if e["event"] == "start"] == ["drag", "click"]


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_stop_cancels_batch_screenshot_delay(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    with input_request(
        headless_session,
        "batch",
        {
            "steps": [{"action": "key", "chord": "a"}],
            "screenshot": {"path": str(tmp_path / "never.png"), "delay": 30},
        },
    ) as connection:
        wait_until(
            lambda: '"event": "end"'
            in (headless_session.directory / "inputs.jsonl").read_text()
        )
        start = time.monotonic()
        cli(headless_session.directory, "stop")
        assert time.monotonic() - start < 3
        result = json.loads(connection.recv(8192))["data"]
    assert result["completed_steps"] == 1
    assert result["failed_phase"] == "screenshot"
    assert "cancelled" in result["error"]
    assert not (tmp_path / "never.png").exists()


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_disconnect_queued_batch_sends_no_input(
    headless_session: HeadlessSession,
) -> None:
    with input_request(
        headless_session,
        "batch",
        {"steps": [{"action": "type", "text": "ab", "interval": 30}]},
    ) as first:
        wait_until(
            lambda: '"event": "start"'
            in (headless_session.directory / "inputs.jsonl").read_text()
        )
        with input_request(
            headless_session, "batch", {"steps": [{"action": "key", "chord": "z"}]}
        ) as queued:
            cli(headless_session.directory, "status")
            queued.close()
        first.close()
        cli(headless_session.directory, "key", "c")
    logged = [
        json.loads(line)
        for line in (headless_session.directory / "inputs.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [
        event["parameters"].get("chord")
        for event in logged
        if event["event"] == "start"
    ] == [None, None]


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_batch_disconnect_during_screenshot(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    cli(headless_session.directory, "screenshot", str(tmp_path / "ready.png"))
    metadata = json.loads((headless_session.directory / "session.json").read_text())
    sway_pid = metadata["processes"]["sway"]
    os.kill(sway_pid, signal.SIGSTOP)
    try:
        with input_request(
            headless_session,
            "batch",
            {
                "steps": [{"action": "type", "text": "", "interval": 0}],
                "screenshot": {"path": str(tmp_path / "cancelled.png")},
            },
        ) as connection:
            wait_until(lambda: bool(list(tmp_path.glob(".framewisp-screenshot-*"))))
            connection.close()
            started = time.monotonic()
            wait_until(lambda: not list(tmp_path.glob(".framewisp-screenshot-*")))
            assert time.monotonic() - started < 2
    finally:
        os.kill(sway_pid, signal.SIGCONT)
    assert not (tmp_path / "cancelled.png").exists()
    cli(headless_session.directory, "key", "a")


# R-REC-1
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_batch_screenshot_does_not_replace_new_file(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    screenshot_path = tmp_path / "result.png"
    with input_request(
        headless_session,
        "batch",
        {
            "steps": [{"action": "type", "text": "", "interval": 0}],
            "screenshot": {"path": str(screenshot_path), "delay": 0.5},
        },
    ) as connection:
        wait_until(
            lambda: '"event": "end"'
            in (headless_session.directory / "inputs.jsonl").read_text()
        )
        screenshot_path.write_bytes(b"another client's artifact")
        response = json.loads(connection.recv(8192))
    assert response["data"]["failed_phase"] == "screenshot"
    assert response["data"]["artifacts"] == []
    assert screenshot_path.read_bytes() == b"another client's artifact"
    assert not list(tmp_path.glob(".framewisp-screenshot-*"))


# R-REC-1, R-REC-21
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_batch_screenshot_rejects_active_clip_destination(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    clip = tmp_path / "clip.mp4"
    cli(headless_session.directory, "record-start", str(clip))
    with input_request(
        headless_session,
        "batch",
        {
            "steps": [{"action": "type", "text": "", "interval": 0}],
            "screenshot": {"path": str(clip)},
        },
    ) as connection:
        response = json.loads(connection.recv(8192))
    assert "active recording" in response["error"]
    cli(headless_session.directory, "record-stop")
    clip_frames(clip)


def rejected_screenshot(headless_session: HeadlessSession, path: Path) -> str:
    result = subprocess.run(
        ["framewisp", str(headless_session.directory), "screenshot", str(path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 1, result.stderr
    return result.stderr


# R-REC-21
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_batch_screenshot_yields_to_a_recording_started_during_the_batch(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    clip = tmp_path / "clip.mp4"
    with input_request(
        headless_session,
        "batch",
        {
            "steps": [{"action": "type", "text": "", "interval": 0}],
            # Longer than record-start's ten-second limit, so it finishes first.
            "screenshot": {"path": str(clip), "delay": 11},
        },
    ) as connection:
        connection.settimeout(20)
        cli(headless_session.directory, "record-start", str(clip))
        response = json.loads(connection.makefile().readline())
    assert response["data"]["failed_phase"] == "screenshot"
    assert "active recording" in response["error"]
    assert not clip.exists()
    cli(headless_session.directory, "record-stop")
    assert headless_session.process.poll() is None
    clip_frames(clip)


# R-REC-21
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None, True], indirect=True)
def test_screenshot_rejects_active_clip_destination(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    clip = headless_session.clip or tmp_path / "clip.mp4"
    if headless_session.clip is None:
        cli(headless_session.directory, "record-start", str(clip))
    alias = tmp_path / "alias.mp4"
    alias.symlink_to(clip)
    for path in (clip, alias):
        assert "active recording" in rejected_screenshot(headless_session, path)
        assert not clip.exists()
    cli(headless_session.directory, "record-stop")
    assert headless_session.process.poll() is None
    clip_frames(clip)


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [True], indirect=True)
def test_screenshot_during_a_recording_keeps_plain_outputs(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    existing = tmp_path / "existing.png"
    existing.write_bytes(b"replace me")
    cli(headless_session.directory, "screenshot", str(existing))
    assert existing.read_bytes().startswith(b"\x89PNG")
    piped = subprocess.run(
        ["framewisp", str(headless_session.directory), "screenshot", "-"],
        capture_output=True,
        check=True,
        timeout=20,
    )
    assert piped.stdout.startswith(b"\x89PNG")


# R-REC-1, R-REC-18
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_recording_keeps_file_created_before_recorder_opens(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    clip = tmp_path / "clip.mp4"
    with recorder_before_first_frame(headless_session, clip) as (start, _):
        clip.write_bytes(b"another client's file")
    assert start.wait(timeout=20) == 0
    cli(headless_session.directory, "type", "recorded")
    result = subprocess.run(
        ["framewisp", str(headless_session.directory), "record-stop"],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert clip.read_bytes() == b"another client's file"
    assert result.returncode == 1
    assert headless_session.process.wait(timeout=20) == 1
    kept = private_clip(tmp_path)
    assert str(kept) in " ".join(result.stderr.split())
    assert len(clip_frames(kept)) > 1


# R-REC-1, R-REC-18
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_finalizing_keeps_a_file_moved_onto_the_destination(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    first = tmp_path / "first.mp4"
    cli(headless_session.directory, "record-start", str(first))
    cli(headless_session.directory, "click", "120", "100")
    cli(headless_session.directory, "record-stop")
    other = first.read_bytes()
    clip = tmp_path / "clip.mp4"
    cli(headless_session.directory, "record-start", str(clip))
    cli(headless_session.directory, "click", "120", "100")
    first.replace(clip)
    result = subprocess.run(
        ["framewisp", str(headless_session.directory), "stop"],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert clip.read_bytes() == other
    assert result.returncode == 1
    kept = private_clip(tmp_path)
    assert str(kept) in " ".join(result.stderr.split())
    assert kept.read_bytes() != other
    assert len(clip_frames(kept)) > 1


# R-REC-1, R-REC-10, R-REC-18
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_collision_reports_render_failure_with_kept_clip(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    clip = tmp_path / "clip.mp4"
    cli(headless_session.directory, "record-start", str(clip))
    cli(headless_session.directory, "click", "120", "100")
    clip.write_bytes(b"another client's file")
    (headless_session.directory / "finalization.log").mkdir()
    result = subprocess.run(
        ["framewisp", str(headless_session.directory), "stop"],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert clip.read_bytes() == b"another client's file"
    assert result.returncode == 1
    error = " ".join(result.stderr.split())
    assert f"The clip remains at {private_clip(tmp_path)}" in error
    assert "raw clip remains" in error
    assert "finalization.log" in error
    assert (headless_session.directory / ".private-clip").readlink() == private_clip(
        tmp_path
    )
    assert len(clip_frames(private_clip(tmp_path))) > 1


@pytest.fixture
def output_directory(tmp_path: Path) -> Generator[Path, None, None]:
    """Yield a directory a test may make read-only, restored for pytest's cleanup."""
    directory = tmp_path / "output"
    directory.mkdir()
    yield directory
    directory.chmod(0o755)


# R-REC-10, R-REC-18
@pytest.mark.integration
@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("headless_session", [None], indirect=True)
@pytest.mark.parametrize("command", ["record-stop", "stop"])
def test_unpublishable_clip_reports_render_failure_with_kept_clip(
    headless_session: HeadlessSession, output_directory: Path, command: str
) -> None:
    clip = output_directory / "clip.mp4"
    cli(headless_session.directory, "record-start", str(clip))
    cli(headless_session.directory, "click", "120", "100")
    (headless_session.directory / "finalization.log").mkdir()
    output_directory.chmod(0o555)
    result = subprocess.run(
        ["framewisp", str(headless_session.directory), command],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 1
    assert not clip.exists()
    kept = private_clip(output_directory)
    error = " ".join(result.stderr.split())
    assert f"The clip remains at {kept}" in error
    assert f"raw clip remains at {kept}" in error
    assert "finalization.log" in error
    assert (headless_session.directory / ".private-clip").readlink() == kept
    assert len(clip_frames(kept)) > 1
    assert pointer_overlay_frames(kept, 120, 100) == []


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_stop_during_recording_start_removes_private_directory(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    clip = tmp_path / "clip.mp4"
    with recorder_before_first_frame(headless_session, clip):
        headless_session.process.terminate()
    assert headless_session.process.wait(timeout=20) == 0
    assert not private_directories(tmp_path)
    assert not clip.exists()


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_failed_recording_start_removes_private_directory(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    clip = tmp_path / "clip.mp4"
    with recorder_before_first_frame(headless_session, clip) as (start, recorder):
        os.kill(recorder, signal.SIGKILL)
        _, error = start.communicate(timeout=20)
    assert start.returncode == 1
    assert "recorder.log" in error
    assert headless_session.process.poll() is None
    assert not private_directories(tmp_path)
    assert not clip.exists()
    assert not (headless_session.directory / ".private-clip").is_symlink()
    cli(headless_session.directory, "record-start", str(clip))
    cli(headless_session.directory, "record-stop")
    clip_frames(clip)


# R-REC-20
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [True], indirect=True)
def test_recover_reports_interrupted_clip(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    assert headless_session.clip is not None
    interrupted = private_clip(tmp_path)
    headless_session.process.kill()
    headless_session.process.wait(timeout=5)

    attempts: list[subprocess.CompletedProcess[str]] = []

    def recovered() -> bool:
        attempts.append(
            subprocess.run(
                ["framewisp", str(headless_session.directory), "recover"],
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
        )
        return attempts[-1].returncode == 0

    wait_until(recovered)
    report = json.loads(attempts[-1].stdout)
    assert report["status"] == "recovered"
    assert report["interrupted_clip"] == str(interrupted)
    assert interrupted.stat().st_size > 0
    assert not headless_session.clip.exists()
    assert not (headless_session.directory / ".private-clip").is_symlink()

    rerun = subprocess.run(
        [
            "framewisp",
            str(headless_session.directory),
            "run",
            "--record",
            str(headless_session.clip),
            "--",
            sys.executable,
            "-c",
            "pass",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert rerun.returncode == 0, rerun.stderr
    clip_frames(headless_session.clip)
    assert private_clip(tmp_path) == interrupted


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", ["probe"], indirect=True)
def test_lost_vnc_during_batch_reports_partial_result(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    cli(headless_session.directory, "screenshot", str(tmp_path / "ready.png"))
    with input_request(
        headless_session,
        "batch",
        {
            "steps": [
                {"action": "key", "chord": "a"},
                {
                    "action": "drag",
                    "x1": 100,
                    "y1": 100,
                    "x2": 500,
                    "y2": 300,
                    "duration": 30,
                    "modifier": ["ctrl"],
                },
                {"action": "key", "chord": "z"},
            ],
            "screenshot": {"path": str(tmp_path / "never.png")},
        },
    ) as connection:
        wait_until(
            lambda: any(
                event["event"] == "press" for event in input_events(headless_session)
            )
        )
        metadata = json.loads((headless_session.directory / "session.json").read_text())
        os.kill(metadata["processes"]["wayvnc"], signal.SIGTERM)
        headless_session.process.wait(timeout=5)
        result = json.loads(connection.recv(8192))["data"]
    assert result["completed_steps"] == 1
    assert result["failed_index"] == 1
    assert result["status"] == "failed"
    assert not any(event.get("key") == "z" for event in input_events(headless_session))
    assert not (tmp_path / "never.png").exists()


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", [None, "x11"], indirect=True)
def test_inspection_reads_state_after_batch(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_until(
        lambda: "Demo app ready" in (headless_session.directory / "app.log").read_text()
    )
    plan = tmp_path / "inspect-batch.json"
    plan.write_text(
        json.dumps(
            {
                "steps": [
                    {"action": "click", "x": 120, "y": 100},
                    {"action": "type", "text": "HelloBatch", "interval": 0},
                    {"action": "click", "x": 120, "y": 170},
                    {
                        "check": "wait",
                        "timeout": 5,
                        "condition": {
                            "role": "label",
                            "name": "Applied:",
                            "field": "text",
                            "equals": "Applied: HelloBatch",
                        },
                    },
                    {
                        "check": "assert",
                        "timeout": 5,
                        "condition": {
                            "role": "button",
                            "name": "Apply text",
                            "field": "enabled",
                            "equals": True,
                        },
                    },
                    {
                        "check": "assert",
                        "timeout": 5,
                        "condition": {"role": "slider", "field": "value", "equals": 25},
                    },
                    {
                        "check": "baseline",
                        "timeout": 5,
                        "condition": {
                            "role": "checkbox",
                            "field": "checked",
                            "equals": True,
                        },
                    },
                    {"action": "click", "x": 54, "y": 266},
                    {
                        "check": "wait",
                        "timeout": 5,
                        "after": 6,
                        "condition": {
                            "role": "checkbox",
                            "field": "checked",
                            "equals": True,
                        },
                    },
                ]
            }
        )
    )
    batch = json.loads(
        cli(headless_session.directory, "batch", "--file", str(plan)).stdout
    )
    assert batch["status"] == "completed"
    assert batch["verified"] is True
    result = inspect(
        headless_session, "--role", "label", "--text", "Applied: HelloBatch"
    )
    assert result["status"] == "ok", result
    assert result["match_count"] == 1


def wait_condition(text: str) -> dict[str, object]:
    return {"role": "label", "name": "Result", "field": "text", "equals": text}


def check_step(kind: str, text: str, timeout: float = 5) -> dict[str, object]:
    return {"check": kind, "condition": wait_condition(text), "timeout": timeout}


def checked_batch(
    headless_session: HeadlessSession,
    tmp_path: Path,
    steps: list[dict[str, object]],
    **options: object,
) -> dict[str, Any]:
    path = tmp_path / "checks.json"
    path.write_text(json.dumps({"steps": steps, **options}))
    response = subprocess.run(
        ["framewisp", str(headless_session.directory), "batch", "--file", str(path)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert response.returncode in (0, 1), response.stderr
    data: dict[str, Any] = json.loads(response.stdout)
    assert (response.returncode == 0) == (data["status"] == "completed"), data
    return data


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", ["waits", "x11-waits"], indirect=True)
@pytest.mark.parametrize("text", ["Done", "replace"])
def test_checks_submit_delayed_and_replaced_widgets(
    headless_session: HeadlessSession, tmp_path: Path, text: str
) -> None:
    wait_until(
        lambda: "Wait probe ready"
        in (headless_session.directory / "app.log").read_text()
    )
    data = checked_batch(
        headless_session,
        tmp_path,
        [
            check_step("wait", "Waiting"),
            check_step("baseline", text),
            {"action": "type", "text": text, "interval": 0},
            {"action": "key", "chord": "Return"},
            check_step("wait", text) | {"after": 1},
            check_step("assert", text),
        ],
    )
    assert data["verified"] is True, data
    assert data["completed_steps"] == 6
    steps = [
        ("check", "wait"),
        ("check", "baseline"),
        ("action", "type"),
        ("action", "key"),
        ("check", "wait"),
        ("check", "assert"),
    ]
    for result, (key, name) in zip(data["results"], steps, strict=True):
        other = "action" if key == "check" else "check"
        assert result[key] == name and other not in result, result
    assert data["results"][0]["observations"] == 1
    assert data["results"][4]["observations"] > 1
    baseline = data["results"][1]["observation"]["observation_id"]
    assert data["results"][4]["baseline_observation_id"] == baseline
    assert data["results"][4]["observation"]["observation_id"] != baseline
    assert data["results"][5]["observation"]["matches"][0]["text"] == text


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize(
    "headless_session", ["large-waits", "x11-large-waits"], indirect=True
)
def test_large_tree_checks(headless_session: HeadlessSession, tmp_path: Path) -> None:
    wait_until(
        lambda: "Wait probe ready"
        in (headless_session.directory / "app.log").read_text()
    )
    default = inspect(headless_session, "--role", "label", "--name", "Result")
    assert default["status"] == "partial", default
    assert "max-depth" in default["reasons"], default
    for kind in ("baseline", "wait", "assert"):
        failed = checked_batch(
            headless_session, tmp_path, [check_step(kind, "Done", 0.5)]
        )
        assert failed["verified"] is False, failed
        assert "limits.max_depth" in failed["error"], failed
        assert "longer check timeout alone" in failed["error"], failed

    depth_only = checked_batch(
        headless_session,
        tmp_path,
        [check_step("assert", "Waiting") | {"limits": {"max_depth": 16}}],
    )
    assert depth_only["verified"] is False, depth_only
    assert "limits.max_nodes" in depth_only["error"], depth_only
    assert depth_only["results"][0]["observation"]["matches"][0]["text"] == "Waiting"

    limits = {"max_nodes": 1024, "max_depth": 16, "timeout": 5}
    steps: list[dict[str, object]] = [
        check_step("baseline", "Done") | {"limits": limits},
        {"action": "type", "text": "Done", "interval": 0},
        {"action": "key", "chord": "Return"},
        check_step("wait", "Done") | {"after": 0, "limits": limits},
        check_step("assert", "Done") | {"limits": limits},
    ]
    passed = checked_batch(headless_session, tmp_path, steps)
    assert passed["verified"] is True, passed
    for index in (0, 3, 4):
        result = passed["results"][index]
        assert result["observation"]["status"] == "ok"
        assert result["observation"]["visited"] > 256
        assert result["limits"] == limits
    assert (
        passed["results"][3]["baseline_observation_id"]
        == passed["results"][0]["baseline_observation_id"]
    )

    cli(headless_session.directory, "key", "Ctrl+a")
    cli(headless_session.directory, "type", "--interval", "0", "duplicate")
    cli(headless_session.directory, "key", "Return")
    wait_until(
        lambda: "Finished: duplicate"
        in (headless_session.directory / "app.log").read_text()
    )
    duplicate = checked_batch(
        headless_session,
        tmp_path,
        [check_step("wait", "duplicate") | {"limits": limits}],
    )
    assert duplicate["verified"] is False, duplicate
    assert "ambiguous" in duplicate["error"]


# R-CHECK-4
@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", ["deep", "x11-deep"], indirect=True)
def test_checks_in_tree_deeper_than_32_levels(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_until(
        lambda: "Deep probe ready"
        in (headless_session.directory / "app.log").read_text()
    )
    shallow = inspect(
        headless_session, "--role", "button", "--name", "Shallow", "--max-depth", "32"
    )
    assert shallow["status"] == "partial", shallow
    assert shallow["reasons"] == ["max-depth"], shallow
    assert shallow["match_count"] == 1, shallow
    assert any("maximum 64" in hint for hint in shallow["hints"]), shallow

    deep = inspect(
        headless_session, "--role", "button", "--name", "Deep", "--max-depth", "64"
    )
    assert deep["status"] == "ok", deep
    assert deep["match_count"] == 1, deep
    assert deep["matches"][0]["depth"] > 40, deep

    def step(kind: str, name: str, depth: int) -> dict[str, object]:
        return {
            "check": kind,
            "timeout": 5,
            "condition": {
                "role": "button",
                "name": name,
                "field": "name",
                "equals": name,
            },
            "limits": {"max_depth": depth},
        }

    failed = checked_batch(headless_session, tmp_path, [step("assert", "Shallow", 32)])
    assert failed["verified"] is False, failed
    assert "maximum 64" in failed["error"], failed

    passed = checked_batch(
        headless_session,
        tmp_path,
        [
            step(kind, name, 64)
            for kind in ("wait", "assert")
            for name in ("Shallow", "Deep")
        ],
    )
    assert passed["verified"] is True, passed
    assert passed["completed_steps"] == 4, passed
    for result in passed["results"]:
        assert result["observation"]["status"] == "ok", result
        assert result["limits"]["max_depth"] == 64, result


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", ["qt-tree", "x11-qt-tree"], indirect=True)
def test_large_qt_check_limits_timeout(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_until(
        lambda: "Inspection probe ready"
        in (headless_session.directory / "app.log").read_text()
    )
    condition = {
        "name": "Control 0",
        "field": "enabled",
        "equals": True,
    }
    step: dict[str, object] = {
        "check": "assert",
        "timeout": 5,
        "condition": condition,
        "limits": {"max_nodes": 1024, "timeout": 5},
    }
    exhausted = checked_batch(
        headless_session,
        tmp_path,
        [step | {"limits": {"max_nodes": 1024, "timeout": 0.1}}],
    )
    assert exhausted["verified"] is False, exhausted
    assert exhausted["results"][0]["observation"]["status"] == "timeout"
    assert "limits.timeout" in exhausted["error"]
    complete = checked_batch(headless_session, tmp_path, [step])
    assert complete["verified"] is True, complete
    assert complete["results"][0]["observation"]["visited"] >= 800


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", ["waits"], indirect=True)
@pytest.mark.parametrize(
    "kind,text,timeout",
    [("wait", "Never", 0.3), ("assert", "Never", 2), ("baseline", "Waiting", 2)],
)
def test_failed_checks_stop_and_take_failure_screenshot(
    headless_session: HeadlessSession,
    tmp_path: Path,
    kind: str,
    text: str,
    timeout: float,
) -> None:
    wait_until(
        lambda: "Wait probe ready"
        in (headless_session.directory / "app.log").read_text()
    )
    screenshot_path = tmp_path / "failed.png"
    data = checked_batch(
        headless_session,
        tmp_path,
        [
            check_step("wait", "Waiting"),
            check_step(kind, text, timeout),
            {"action": "type", "text": "should-not-run"},
        ],
        failure_screenshot={"path": str(screenshot_path)},
    )
    assert data["verified"] is False
    assert data["completed_steps"] == 1
    assert data["failed_index"] == 1
    assert data["failed_phase"] == "check"
    assert data["results"][1]["condition"] == wait_condition(text)
    observation = data["results"][1]["observation"]
    if observation["status"] == "ok":
        assert observation["matches"][0]["text"] == "Waiting"
    else:
        assert observation["status"] == "timeout"
    assert data["results"][1]["duration_seconds"] < 3
    assert data["artifacts"] == [str(screenshot_path)]
    with Image.open(screenshot_path) as image:
        assert image.size == (1280, 720)
    assert (headless_session.directory / "inputs.jsonl").read_text() == ""
    cli(headless_session.directory, "key", "a")


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", ["waits"], indirect=True)
def test_wait_duplicate_matches_fail(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    wait_until(
        lambda: "Wait probe ready"
        in (headless_session.directory / "app.log").read_text()
    )
    cli(headless_session.directory, "type", "--interval", "0", "duplicate")
    cli(headless_session.directory, "key", "Return")
    wait_until(
        lambda: inspect(headless_session, "--role", "label", "--name", "Result")[
            "match_count"
        ]
        == 2
    )
    data = checked_batch(headless_session, tmp_path, [check_step("wait", "duplicate")])
    assert data["verified"] is False
    assert "ambiguous" in data["error"]
    assert data["results"][-1]["observation"]["match_count"] == 2


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", ["waits"], indirect=True)
@pytest.mark.parametrize("ending", ["disconnect", "stop", "exit"])
def test_wait_cancellation_and_app_exit(
    headless_session: HeadlessSession, tmp_path: Path, ending: str
) -> None:
    wait_until(
        lambda: "Wait probe ready"
        in (headless_session.directory / "app.log").read_text()
    )
    metadata = json.loads((headless_session.directory / "session.json").read_text())
    app = metadata["processes"]["app"]
    os.kill(app, signal.SIGSTOP)
    try:
        with input_request(
            headless_session,
            "batch",
            {
                "steps": [
                    check_step("wait", "Never", 10)
                    | {
                        "limits": {
                            "max_nodes": 1024,
                            "max_depth": 16,
                            "timeout": 10,
                        }
                    },
                    {"action": "key", "chord": "z"},
                ],
                "failure_screenshot": {"path": str(tmp_path / "never.png")},
            },
        ) as connection:
            time.sleep(0.15)
            assert (
                json.loads(cli(headless_session.directory, "status").stdout)["status"]
                == "running"
            )
            started = time.monotonic()
            if ending == "disconnect":
                connection.close()
                # The following input must leave the queue even while AT-SPI is blocked.
                cli(headless_session.directory, "key", "a")
            elif ending == "stop":
                os.kill(app, signal.SIGCONT)
                cli(headless_session.directory, "stop")
            else:
                os.kill(app, signal.SIGKILL)
                headless_session.process.wait(timeout=3)
            assert time.monotonic() - started < 3
            if ending != "disconnect":
                with connection.makefile("r") as response:
                    data = json.loads(response.readline())["data"]
                assert data["verified"] is False
                assert data["failed_index"] == 0
                assert "cancelled" in data["error"]
    finally:
        if Path(f"/proc/{app}").exists():
            os.kill(app, signal.SIGCONT)
    assert not (tmp_path / "never.png").exists()
    assert (
        '"chord": "z"' not in (headless_session.directory / "inputs.jsonl").read_text()
    )


@pytest.fixture
def frozen_headless_session(
    headless_session: HeadlessSession,
) -> Iterator[HeadlessSession]:
    cli(
        headless_session.directory,
        "screenshot",
        "--delay",
        "0.5",
        str(headless_session.directory / "ready.png"),
    )
    metadata = json.loads((headless_session.directory / "session.json").read_text())
    app_pid = metadata["processes"]["app"]
    os.kill(app_pid, signal.SIGSTOP)
    try:
        yield headless_session
    finally:
        os.kill(app_pid, signal.SIGCONT)


# R-INPUT-3
@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None, "x11", "odd"], indirect=True)
def test_screenshot_regions(
    frozen_headless_session: HeadlessSession, tmp_path: Path
) -> None:
    headless_session = frozen_headless_session
    status = json.loads(cli(headless_session.directory, "status").stdout)
    width, height = status["width"], status["height"]
    full_path = tmp_path / "full.png"
    full = json.loads(
        cli(
            headless_session.directory,
            "screenshot",
            "--delay",
            "0.5",
            "--json",
            str(full_path),
        ).stdout
    )
    assert (full["x"], full["y"], full["width"], full["height"]) == (
        0,
        0,
        width,
        height,
    )
    for x, y, w, h in [
        (0, 0, 1, 1),
        (width - 1, height - 1, 1, 1),
        (0, 0, width, height),
        (40, 80, 400, 160),
    ]:
        crop_path = tmp_path / "crop.png"
        metadata = json.loads(
            cli(
                headless_session.directory,
                "screenshot",
                str(crop_path),
                "--region",
                *map(str, (x, y, w, h)),
                "--json",
            ).stdout
        )
        assert metadata == {
            "path": str(crop_path),
            "x": x,
            "y": y,
            "width": w,
            "height": h,
            "display_width": width,
            "display_height": height,
            "screenshot_seconds": metadata["screenshot_seconds"],
        }
        assert metadata["screenshot_seconds"] > 0
        with Image.open(full_path) as full_image, Image.open(crop_path) as crop:
            assert crop.size == (w, h)
            assert (
                crop.convert("RGB").tobytes()
                == full_image.crop((x, y, x + w, y + h)).convert("RGB").tobytes()
            )
    for region in [
        (-1, 0, 1, 1),
        (0, -1, 1, 1),
        (0, 0, 0, 1),
        (0, 0, 1, -1),
        (width, 0, 1, 1),
        (0, height, 1, 1),
        (1, 0, width, height),
        (0, 1, width, height),
    ]:
        rejected = tmp_path / "invalid.png"
        result = subprocess.run(
            [
                "framewisp",
                str(headless_session.directory),
                "screenshot",
                str(rejected),
                "--region",
                *map(str, region),
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 1
        assert "--region" in result.stderr
        assert "Traceback" not in result.stderr
        assert not result.stdout and not rejected.exists()
    if width == 1280:
        session_metadata = json.loads(
            (headless_session.directory / "session.json").read_text()
        )
        os.kill(session_metadata["processes"]["app"], signal.SIGCONT)
        # The crop-local entry target (80, 20) maps back to display (120, 100).
        cli(
            headless_session.directory,
            "click",
            str(metadata["x"] + 80),
            str(metadata["y"] + 20),
        )
        cli(headless_session.directory, "type", "crop mapping")
        wait_until(
            lambda: "Text: crop mapping"
            in (headless_session.directory / "app.log").read_text()
        )


# R-LIFE-3
@pytest.mark.integration
@pytest.mark.parametrize(
    "script,exit_code,reason,returncode",
    [
        (
            "import os, resource, signal; "
            "resource.setrlimit(resource.RLIMIT_CORE, (0, 0)); "
            "os.kill(os.getpid(), signal.SIGSEGV)",
            139,
            "SIGSEGV (exit 139)",
            -signal.SIGSEGV,
        ),
        ("raise SystemExit(23)", 23, "exit 23", 23),
        ("pass", 0, "exit 0", 0),
    ],
)
def test_app_exit_is_reported_after_cleanup(
    tmp_path: Path, script: str, exit_code: int, reason: str, returncode: int
) -> None:
    session_dir = tmp_path / "session with spaces"
    started = time.time()
    result = subprocess.run(
        ["framewisp", str(session_dir), "run", "--", sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == exit_code, result.stderr
    expected = f"App exited: {reason}; see {session_dir / 'app.log'}"
    assert expected in result.stderr
    assert not (session_dir / "session.json").exists()
    record = json.loads((session_dir / "app-exit.json").read_text())
    assert record["returncode"] == returncode
    assert started <= record["time"] <= time.time()
    for arguments in [("status",), ("stop",), ("key", "Return"), ("inspect", "--json")]:
        later = subprocess.run(
            ["framewisp", str(session_dir), *arguments],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert later.returncode == 1
        assert expected in later.stderr
        assert "attach" not in later.stderr
        assert "Traceback" not in later.stderr


@pytest.mark.integration
@pytest.mark.parametrize("headless_session", [None], indirect=True)
def test_normal_stop_clears_previous_app_exit(
    headless_session: HeadlessSession,
) -> None:
    cli(headless_session.directory, "stop")
    headless_session.process.wait(timeout=10)
    (headless_session.directory / "app-exit.json").write_text(
        json.dumps({"returncode": -signal.SIGSEGV, "time": time.time()})
    )
    with subprocess.Popen(
        ["framewisp", str(headless_session.directory), "run", "--", "framewisp-demo"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as runner:
        try:
            wait_until(lambda: (headless_session.directory / "session.json").exists())
            assert not (headless_session.directory / "app-exit.json").exists()
            cli(headless_session.directory, "status")
            cli(headless_session.directory, "stop")
            assert runner.wait(timeout=10) == 0
        finally:
            if runner.poll() is None:
                runner.terminate()
            runner.wait(timeout=10)
    assert not (headless_session.directory / "app-exit.json").exists()
    result = subprocess.run(
        ["framewisp", str(headless_session.directory), "status"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 1
    assert f"Session {headless_session.directory} is disconnected" in result.stderr
    assert "attach" in result.stderr


@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize("headless_session", ["x11-qt-tree"], indirect=True)
def test_inspect_large_qt_tree_and_blocked_main_loop(
    headless_session: HeadlessSession,
) -> None:
    log = headless_session.directory / "app.log"
    wait_until(lambda: "Inspection probe ready" in log.read_text())
    complete = inspect(
        headless_session, "--name", "Absent control", "--max-nodes", "1024"
    )
    assert complete["status"] == "ok", complete
    assert complete["visited"] >= 800, complete
    print(
        f"Qt tree: visited={complete['visited']} elapsed_ms={complete['elapsed_ms']} longest_call_ms={complete['longest_call_ms']}"
    )
    exhausted = inspect(
        headless_session,
        "--name",
        "Absent control",
        "--max-nodes",
        "1024",
        "--timeout",
        "0.2",
    )
    assert exhausted["status"] == "timeout", exhausted
    assert "app-unresponsive" not in exhausted["reasons"], exhausted
    assert any("--timeout" in hint and "10" in hint for hint in exhausted["hints"])
    cli(headless_session.directory, "click", "40", "40")
    wait_until(lambda: "Main loop blocked" in log.read_text())
    blocked = inspect(headless_session, "--timeout", "0.5")
    assert blocked["status"] == "timeout", blocked
    assert "app-unresponsive" in blocked["reasons"], blocked
    assert not any("Raise --timeout" in hint for hint in blocked["hints"])
    wait_until(lambda: "Main loop resumed" in log.read_text())
    assert (
        inspect(headless_session, "--name", "Absent control", "--max-nodes", "1024")[
            "status"
        ]
        == "ok"
    )


def wait_for_input_probe_window(headless_session: HeadlessSession) -> None:
    wait_until(
        lambda: any(
            event["event"] == "ready" for event in input_events(headless_session)
        )
    )
    # GTK's map signal can precede Sway mapping the Xwayland window.
    tree: dict[str, Any] = {}
    windows: list[str | None] = []

    def mapped() -> bool:
        nonlocal tree
        tree = sway_request(headless_session.runtime_dir, 4)
        windows.clear()
        nodes = [tree]
        while nodes:
            node = nodes.pop()
            if "pid" in node:
                windows.append(node.get("name"))
            nodes.extend(node.get("nodes", []))
            nodes.extend(node.get("floating_nodes", []))
        return "Input probe" in windows

    started = time.monotonic()
    try:
        wait_until(mapped)
    except AssertionError:
        tree_path = headless_session.directory / "sway-tree.json"
        tree_path.write_text(json.dumps(tree, indent=2))
        raise AssertionError(
            f"Sway showed no window titled 'Input probe' within "
            f"{time.monotonic() - started:.1f} s, although the app reported GTK "
            f"mapping it ('ready' in app.log). Sway windows: {windows or 'none'}. "
            f"Full tree: {tree_path}\napp.log:\n"
            + (headless_session.directory / "app.log").read_text()
        ) from None


def sway_request(runtime_dir: Path, kind: int, payload: bytes = b"") -> Any:
    # Direct IPC also works in the standalone package test's minimal PATH.
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(5)
        connection.connect(str(next(runtime_dir.glob("sway-ipc.*.sock"))))
        connection.sendall(b"i3-ipc" + struct.pack("=II", len(payload), kind) + payload)

        def receive(length: int) -> bytes:
            data = bytearray()
            while len(data) < length:
                chunk = connection.recv(length - len(data))
                assert chunk, "Sway closed the command connection"
                data.extend(chunk)
            return bytes(data)

        header = receive(14)
        length, reply_kind = struct.unpack("=II", header[6:])
        assert header[:6] == b"i3-ipc" and reply_kind == kind
        assert length <= 1024 * 1024
        return json.loads(receive(length))


# R-INSPECT-2
@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize(
    "headless_session",
    [None, "x11", "qt-coordinates", "x11-qt-coordinates"],
    indirect=True,
)
def test_inspect_display_bounds_activate_offset_controls(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    log = headless_session.directory / "app.log"
    qt = "Coordinates probe ready"
    wait_until(lambda: "Demo app ready" in log.read_text() or qt in log.read_text())
    is_qt = qt in log.read_text()
    title = "Coordinates dialog" if is_qt else "Framewisp demo app"
    name = "Activate dialog" if is_qt else "Apply text"
    metadata = json.loads((headless_session.directory / "session.json").read_text())

    # Move away from the origin and request compositor borders. Native Wayland
    # clients can negotiate their own decorations. Xwayland uses server title bars.

    def positioned() -> bool:
        command = (
            f'[title="^{title}$"] floating enable, border normal, '
            + ("resize set 480 240, " if is_qt else "resize set 960 640, ")
            + "move position 200 50"
        ).encode()
        return all(
            item["success"]
            for item in sway_request(headless_session.runtime_dir, 0, command)
        )

    wait_until(positioned)
    observation: dict[str, Any] = {}

    def mapped() -> bool:
        nonlocal observation
        if is_qt:
            pending = [sway_request(headless_session.runtime_dir, 4)]
            windows: list[dict[str, Any]] = []
            while pending:
                window = pending.pop()
                if (
                    window.get("name") == title
                    and window.get("pid") == metadata["processes"]["app"]
                ):
                    windows.append(window)
                pending.extend(window.get("nodes", []))
                pending.extend(window.get("floating_nodes", []))
            # A command reply precedes the client's resize acknowledgement.
            # Wait for the requested size and server title bar to be committed.
            if len(windows) != 1:
                return False
            window = windows[0]
            titlebar = window["deco_rect"]["height"]
            outer = window["rect"].copy()
            # A floating_con reports its title bar separately from rect.
            if window["type"] == "floating_con":
                outer["y"] -= titlebar
                outer["height"] += titlebar
            if (
                outer != {"x": 200, "y": 50, "width": 480, "height": 240}
                or titlebar <= 0
            ):
                # A late tiled configure can overwrite the floating resize.
                # Reapply the geometry until the client commits the requested size.
                positioned()
                return False
        observation = inspect(
            headless_session,
            "--role",
            "push button" if is_qt else "button",
            "--name",
            name,
        )
        return (
            observation["match_count"] == 1
            and observation["matches"][0]["display_bounds"] is not None
        )

    try:
        wait_until(mapped)
    finally:
        (tmp_path / "positioned-tree.json").write_text(
            json.dumps(sway_request(headless_session.runtime_dir, 4), indent=2)
        )
        print(f"Positioned control: {observation}")
        cli(headless_session.directory, "screenshot", str(tmp_path / "positioned.png"))
    assert observation["status"] == "ok", observation
    node = observation["matches"][0]
    bounds = node["display_bounds"]
    assert node["display_bounds_reason"] is None
    assert bounds["coordinate_space"] == "display"
    assert bounds["x"] > node["bounds"]["x"] + 100
    assert bounds["y"] >= node["bounds"]["y"] + 50
    if metadata["x11_display"] is not None:
        assert bounds["y"] > node["bounds"]["y"] + 50
    cli(
        headless_session.directory,
        "click",
        str(bounds["x"] + bounds["width"] // 2),
        str(bounds["y"] + bounds["height"] // 2),
    )
    wait_until(
        lambda: ("Dialog activated" if is_qt else "Applied: ") in log.read_text()
    )


# R-INSPECT-2
@pytest.mark.integration
@pytest.mark.usefixtures("exported_tree")
@pytest.mark.parametrize(
    "headless_session", ["dialog", "dialog-untitled"], indirect=True
)
def test_inspect_embedded_dialog_bounds(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    log = headless_session.directory / "app.log"
    wait_until(lambda: "Dialog probe ready" in log.read_text())

    def control(role: str, name: str) -> dict[str, Any]:
        observation = inspect(
            headless_session,
            "--role",
            role,
            "--name",
            name,
            "--max-depth",
            "32",
            "--max-nodes",
            "4096",
        )
        assert observation["status"] == "ok", observation
        assert observation["match_count"] == 1, observation
        return cast(dict[str, Any], observation["matches"][0])

    for position in ["tiled", "floating"]:
        if position == "floating":
            metadata = json.loads(
                (headless_session.directory / "session.json").read_text()
            )
            command = (
                f'[pid={metadata["processes"]["app"]}] floating enable, '
                "resize set 900 600, move position 180 60"
            ).encode()
            assert all(
                item["success"]
                for item in sway_request(headless_session.runtime_dir, 0, command)
            )
            wait_until(lambda: control("window", "")["bounds"]["width"] == 900)

        cli(
            headless_session.directory,
            "screenshot",
            str(tmp_path / f"dialog-{position}.png"),
        )
        # The parent and dialog both map to the same compositor client.
        for role in ["window", "dialog"]:
            node = control(role, "")
            assert node["display_bounds_reason"] is None, node
            assert node["display_bounds"] is not None, node
        assert control("button", "Shallow")["display_bounds"] is not None
        button = control("button", "Activate General")
        bounds = button["display_bounds"]
        assert button["display_bounds_reason"] is None, button
        assert bounds is not None, button
        if position == "floating":
            assert bounds["x"] > button["bounds"]["x"]
            assert bounds["y"] > button["bounds"]["y"]
        previous = log.read_text().count("Activated General")
        cli(
            headless_session.directory,
            "click",
            str(bounds["x"] + bounds["width"] // 2),
            str(bounds["y"] + bounds["height"] // 2),
        )
        wait_until(lambda: log.read_text().count("Activated General") > previous)
        tab = control("tab", "Projects")
        assert tab["bounds"] is not None, tab
        assert tab["display_bounds"] is None, tab
        assert tab["display_bounds_reason"] == "bounds-outside-parent", tab


# R-LIFE-1
@pytest.mark.integration
@pytest.mark.parametrize("ending", ["stop", "exit", "SIGINT", "SIGTERM"])
def test_session_ends_detached_descendants(
    headless_session: HeadlessSession, tmp_path: Path, ending: str
) -> None:
    # The headless_session fixture is an independent session which must survive this stop.
    directory = tmp_path / "descendants-session"
    tree = tmp_path / "descendants-tree"
    log = tmp_path / "descendants-runner.log"
    with log.open("w") as output:
        runner = subprocess.Popen(
            [
                "framewisp",
                str(directory),
                "run",
                "--",
                sys.executable,
                str(Path(__file__).with_name("descendants_probe.py")),
                str(tree),
            ],
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:

        def ready() -> bool:
            assert runner.poll() is None, log.read_text()
            return "Session ready:" in log.read_text() and all(
                (tree / name).exists() for name in ("app", "helper", "detached")
            )

        wait_until(ready)
        metadata = json.loads((directory / "session.json").read_text())
        pids = [
            int((tree / name).read_text()) for name in ("app", "helper", "detached")
        ]
        assert metadata["processes"]["app"] == pids[0]
        started = time.monotonic()
        if ending == "stop":
            cli(directory, "stop")
        elif ending == "exit":
            (tree / "exit").touch()
        else:
            runner.send_signal(getattr(signal, ending))
        assert runner.wait(timeout=15) == (
            23 if ending == "exit" else 0
        ), log.read_text()
        assert time.monotonic() - started < 15
        assert all(not Path(f"/proc/{pid}").exists() for pid in pids)
        assert all(
            not Path(f"/proc/{pid}").exists() for pid in metadata["processes"].values()
        )
        assert not Path(metadata["runtime_directory"]).exists()
        assert not (directory / "session.json").exists()
        assert headless_session.process.poll() is None
        cli(headless_session.directory, "status")
    finally:
        if runner.poll() is None:
            runner.terminate()
        runner.wait(timeout=20)


# R-LIFE-5
@pytest.mark.integration
def test_replaced_lock_refused_and_live_session_still_stops(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    lock_path = headless_session.directory / ".session.lock"
    lock_path.rename(tmp_path / "original.lock")
    os.close(os.open(lock_path, os.O_CREAT | os.O_WRONLY, 0o600))
    refused = subprocess.run(
        ["framewisp", str(headless_session.directory), "recover"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert refused.returncode == 1, refused
    assert "was replaced" in refused.stderr
    assert headless_session.runtime_dir.is_dir()

    def process_checks() -> list[subprocess.CompletedProcess[str]]:
        return [
            subprocess.run(
                line.strip(), shell=True, capture_output=True, text=True, timeout=20
            )
            for line in refused.stderr.splitlines()
            if line.strip().removeprefix("LC_ALL=C ").startswith("grep ")
        ]

    # Output decides the check. grep exits 2 for unreadable /proc entries, but a
    # shell status of 126 or above means it never ran, which must not look clean.
    checks = process_checks()
    assert len(checks) == 2
    assert all(check.returncode < 126 and check.stdout for check in checks), checks
    assert (
        json.loads(cli(headless_session.directory, "status").stdout)["status"]
        == "running"
    )
    cli(headless_session.directory, "stop")
    assert headless_session.process.wait(timeout=20) == 0
    assert not headless_session.runtime_dir.exists()
    assert all(not Path(f"/proc/{pid}").exists() for pid in headless_session.child_pids)
    checks = process_checks()
    assert all(check.returncode < 126 and not check.stdout for check in checks), checks
    cli(headless_session.directory, "run", "--", sys.executable, "-c", "pass")


# R-LIFE-8
@pytest.mark.integration
@pytest.mark.parametrize("kind", ["attached", "teaching"])
def test_run_replaces_leftover_desktop_session_metadata(
    tmp_path: Path, kind: str
) -> None:
    metadata_path = tmp_path / "session.json"
    metadata_path.write_text(json.dumps({"kind": kind}))
    cli(tmp_path, "run", "--", sys.executable, "-c", "pass")
    assert not metadata_path.exists()


# R-LIFE-4
@pytest.mark.integration
def test_recover_killed_runner_and_reuse_directory(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    # Keep a second process alive to catch unsafe signalling from stale JSON.
    with subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"]
    ) as unrelated:
        try:
            for command in (["recover"], ["run", "--", sys.executable, "-c", "pass"]):
                before = (headless_session.directory / "inputs.jsonl").read_bytes()
                rejected = subprocess.run(
                    ["framewisp", str(headless_session.directory), *command],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                assert rejected.returncode != 0
                assert "is in use by a live session" in rejected.stderr
                assert (
                    headless_session.directory / "inputs.jsonl"
                ).read_bytes() == before
            headless_session.process.kill()
            headless_session.process.wait(timeout=5)
            metadata_path = headless_session.directory / "session.json"
            metadata_path.write_text(
                json.dumps(
                    {
                        "runtime_directory": str(tmp_path),
                        "processes": {"app": unrelated.pid},
                    }
                )
            )
            (tmp_path / "unrelated-file").write_text("preserve")
            deadline = time.monotonic() + 15
            while True:
                result = subprocess.run(
                    ["framewisp", str(headless_session.directory), "recover"],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                if result.returncode == 0:
                    break
                assert "is in use by a live session" in result.stderr, result.stderr
                assert time.monotonic() < deadline
                time.sleep(0.05)
            assert json.loads(result.stdout)["status"] == "recovered"
            assert not headless_session.runtime_dir.exists()
            assert not metadata_path.exists()
            assert all(
                not Path(f"/proc/{pid}").exists() for pid in headless_session.child_pids
            )
            assert (headless_session.directory / "app.log").exists()
            assert unrelated.poll() is None
            assert (tmp_path / "unrelated-file").read_text() == "preserve"
            with (tmp_path / "restart.log").open("w") as output:
                with subprocess.Popen(
                    [
                        "framewisp",
                        str(headless_session.directory),
                        "run",
                        "--",
                        sys.executable,
                        "-c",
                        "import time; time.sleep(60)",
                    ],
                    stdout=output,
                    stderr=subprocess.STDOUT,
                ) as restarted:
                    try:
                        wait_until(lambda: metadata_path.exists())
                        cli(headless_session.directory, "stop")
                        assert restarted.wait(timeout=20) == 0
                    finally:
                        if restarted.poll() is None:
                            restarted.terminate()
                            restarted.wait(timeout=20)
        finally:
            unrelated.terminate()
            unrelated.wait(timeout=5)


@pytest.mark.integration
@pytest.mark.parametrize("project_name", [b"project", b"project-\xff"])
def test_named_session_launch_commands_and_cleanup(
    tmp_path: Path, project_name: bytes
) -> None:
    project = tmp_path / os.fsdecode(project_name)
    nested = project / "nested"
    nested.mkdir(parents=True)
    subprocess.run(["git", "init", str(project)], check=True, capture_output=True)
    runner_log = tmp_path / "named-runner.log"
    with runner_log.open("w") as output:
        process = subprocess.Popen(
            ["framewisp", "browser", "run", "--", "framewisp-demo"],
            cwd=nested,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:

        def ready() -> bool:
            assert process.poll() is None, runner_log.read_text(
                errors="surrogateescape"
            )
            return "Session ready: " in runner_log.read_text(errors="surrogateescape")

        wait_until(ready)
        session_dir = Path(
            next(
                line.removeprefix("Session ready: ")
                for line in runner_log.read_text(errors="surrogateescape").splitlines()
                if line.startswith("Session ready: ")
            )
        )
        assert session_dir == project.resolve() / ".framewisp" / "browser"
        metadata = json.loads((session_dir / "session.json").read_text())
        runtime_dir = Path(metadata["runtime_directory"])

        def named(*arguments: str) -> subprocess.CompletedProcess[str]:
            result = subprocess.run(
                ["framewisp", "browser", *arguments],
                cwd=project,
                capture_output=True,
                text=True,
                timeout=20,
            )
            assert result.returncode == 0, result.stderr
            return result

        named("status")
        named("move", "120", "100")
        screenshot_path = tmp_path / "named.png"
        named("screenshot", str(screenshot_path))
        with Image.open(screenshot_path) as image:
            assert image.size == (1280, 720)
        duplicate = subprocess.run(
            ["framewisp", "browser", "run", "--", "framewisp-demo"],
            cwd=project,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert duplicate.returncode == 1
        assert process.poll() is None
        assert "is in use by a live session" in duplicate.stderr
        named("stop")
        assert process.wait(timeout=20) == 0
        assert not (session_dir / "session.json").exists()
        assert not runtime_dir.exists()
        for pid in metadata["processes"].values():
            assert not Path(f"/proc/{pid}").exists()
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=20)


@pytest.mark.integration
def test_killed_runner_session_commands_suggest_recover(
    headless_session: HeadlessSession, tmp_path: Path
) -> None:
    session_dir = headless_session.directory
    recover = shlex.join(["framewisp", str(session_dir), "recover"])
    headless_session.process.kill()
    headless_session.process.wait(timeout=5)

    # Supervisors hold the session lock until managed processes exit.
    deadline = time.monotonic() + 15
    while True:
        status = subprocess.run(
            ["framewisp", str(session_dir), "status"],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert status.returncode == 1
        if "runner has stopped" in status.stderr:
            break
        assert time.monotonic() < deadline, status.stderr
        time.sleep(0.05)

    assert f"`{recover}`" in status.stderr
    assert "sandbox" not in status.stderr

    for arguments in (
        ("stop",),
        ("screenshot", str(tmp_path / "shot.png")),
        ("inspect", "--json"),
    ):
        result = subprocess.run(
            ["framewisp", str(session_dir), *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert result.returncode == 1
        assert "runner has stopped" in result.stderr
        assert f"`{recover}`" in result.stderr
        assert "sandbox" not in result.stderr
        if arguments[0] == "inspect":
            observation = json.loads(result.stdout)
            assert observation["status"] == "unavailable"
            assert any(f"`{recover}`" in hint for hint in observation["hints"])
        else:
            assert result.stdout == ""

    recovered = cli(session_dir, "recover")
    assert json.loads(recovered.stdout)["status"] == "recovered"
