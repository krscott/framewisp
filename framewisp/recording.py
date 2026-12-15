"""Recording a headless session's display into a clip."""

import json
import os
import re
import select
import shutil
import subprocess
import tempfile
import time
from collections.abc import Generator, Iterable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any, BinaryIO, cast

from framewisp.compact import ffprobe
from framewisp.console import ConsoleCapture
from framewisp.errors import SessionError, log_failure
from framewisp.finalization import (
    CaptionOptions,
    capture_origin,
    raw_clip_failure,
    render_clip,
)
from framewisp.input_log import CaptionCapture
from framewisp.layout import ClipLayout, ConsolePanel, clip_layout
from framewisp.processes import ManagedProcess, managed_process, run_managed
from framewisp.recovery import PRIVATE_CLIP, kept_clip
from framewisp.sessions import new_file_error


def filter_recorder_output(source: Iterable[bytes], destination: BinaryIO) -> None:
    """Keep diagnostics and the first frame's clock, discarding protocol chatter."""
    kept_origin = False
    protocol = re.compile(
        rb"^\[[\d:. ]+\]\s+(?:\{[^}]*\}\s+)?(?:(?:->|discarded)\s+)?"
        rb"\w+[#@]\d+\.\w+\(.*\)\s*$"
    )
    for line in source:
        origin = re.search(rb"zwlr_screencopy_frame_v1[#@]\d+\.ready\(", line)
        if origin and not kept_origin:
            kept_origin = True
        elif protocol.match(line):
            continue
        destination.write(line)
        destination.flush()


def recorder_lines(reader: int, stopped: Event) -> Generator[bytes]:
    """Read complete lines without blocking shutdown on an inherited pipe writer."""
    pending: bytes = b""
    while not stopped.is_set():
        if not select.select([reader], [], [], 0.1)[0]:
            continue
        chunk = os.read(reader, 65536)
        if not chunk:
            break
        pending = b"".join((pending, chunk))
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            yield line + b"\n"
    if pending:
        yield pending


@contextmanager
def recorder_output(log: Path) -> Generator[BinaryIO, None, None]:
    """Drain recorder output continuously so protocol tracing cannot fill the log."""
    reader, writer = os.pipe()
    stopped = Event()
    with (
        os.fdopen(reader, "rb") as source,
        os.fdopen(writer, "wb") as sink,
        log.open("wb") as destination,
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        task = worker.submit(
            filter_recorder_output,
            recorder_lines(source.fileno(), stopped),
            destination,
        )
        failed = False
        try:
            yield sink
        except BaseException:
            failed = True
            raise
        finally:
            sink.close()
            try:
                task.result(timeout=1)
            except FutureTimeout:
                stopped.set()
                task.result()
                if not failed:
                    raise RuntimeError(
                        f"Recorder output did not close within 1s; an inherited log pipe "
                        f"is still open. Inspect recorder descendants; log: {log}"
                    ) from None


@contextmanager
def start_recording(
    destination: Path,
    *,
    log: Path,
    env: dict[str, str],
    stop: Event,
    captions: CaptionOptions,
    caption_capture: CaptionCapture,
    click_pings: bool,
    console: ConsoleCapture,
    compact: bool = False,
    layout: ClipLayout,
) -> Generator[ManagedProcess | None, None, None]:
    """Wait for the MP4 header before yielding; finalize while Sway is still alive.

    Everything up to publishing works on a private clip, so nothing but
    `publish_clip` can touch the destination.
    """
    clip = private_clip(destination)
    link = log.parent / PRIVATE_CLIP
    command = [
        "wf-recorder",
        "-o",
        "HEADLESS-1",
        "-D",
        "-r",
        "30",
        "-c",
        "libx264",
        "-x",
        "yuv420p",
        # The recorder tags its H.264 as full-range, but its default conversion
        # is limited-range, so white would decode as 235 instead of 255 (R-REC-4).
        "-F",
        "scale=out_range=full",
        "-m",
        "mp4",
        "-f",
        str(clip),
    ]
    timed = (
        captions.enabled or click_pings or layout.console_panel is not None or compact
    )
    capture_literals = captions.key == "all"
    # The recorder's protocol trace carries its first frame's timestamp, which is
    # the clip's time origin.
    recorder_env = env | {"WAYLAND_DEBUG": "client"} if timed else env
    capturing = False
    try:
        link.unlink(missing_ok=True)
        link.symlink_to(clip)
        with (
            caption_capture.clip(enabled=capture_literals) as literal_captions,
            recorder_output(log) as output,
            managed_process(
                command, log=log, env=recorder_env, output=output
            ) as process,
        ):
            deadline = time.monotonic() + 10
            origin = 0.0
            while not stop.is_set():
                if process.poll() is not None:
                    raise log_failure("Recorder exited during startup", log)
                # wf-recorder opens and writes the MP4 header after receiving a frame.
                if clip.exists() and clip.stat().st_size > 0:
                    if not timed:
                        break
                    try:
                        origin = capture_origin(log)
                        break
                    except RuntimeError:
                        # The output reader may still be flushing the first frame event.
                        pass
                if time.monotonic() >= deadline:
                    raise log_failure("Waiting for recording to start timed out", log)
                stop.wait(0.05)
            else:
                yield None
                return
            capturing = True
            try:
                yield process
            finally:
                stopped = (
                    caption_capture.stop() if capture_literals else time.monotonic()
                )
        if process.returncode != 0:
            raise log_failure(f"Recorder failed to finalize {destination}", log)
        # Refuse to publish a truncated or otherwise unreadable MP4 (R-REC-26).
        try:
            probe = probe_clip(clip, env=env)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            raise SessionError(
                f"Could not verify recorded clip; not saved to {destination}. "
                f"Cause: {error}"
            ) from None
        failure: Exception | None = None
        try:
            restored = restore_hidden_frames(clip, probe, log=log, env=env)
        except Exception as error:
            restored = False
            failure = raw_clip_failure(clip, error, extras=timed)
        # A clip with no duration has nothing to render on (R-REC-22).
        if restored and timed:
            input_log = log.parent / "inputs.jsonl"
            finalization_log = log.parent / "finalization.log"
            try:
                render_clip(
                    clip,
                    input_log=input_log,
                    origin=origin,
                    stopped=stopped,
                    log=finalization_log,
                    captions=captions,
                    literal_captions=literal_captions,
                    click_pings=click_pings,
                    console=console,
                    compact=compact,
                    layout=layout,
                    env=env,
                )
            except Exception as error:
                failure = raw_clip_failure(clip, error, extras=True)
        publish_clip(clip, destination, failure)
    finally:
        if not capturing:
            shutil.rmtree(clip.parent, ignore_errors=True)
        # A clip that remains stays linked, in case a later error hides its path.
        if not clip.exists():
            link.unlink(missing_ok=True)


def private_clip(destination: Path) -> Path:
    """Return an unused clip path that can later be linked to `destination`."""
    try:
        directory = Path(
            tempfile.mkdtemp(prefix=".framewisp-clip-", dir=destination.parent)
        )
    except OSError as error:
        raise RuntimeError(f"Cannot record to {destination}: {error}") from None
    try:
        probe_destination(directory, destination)
    except RuntimeError:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return directory / "clip.mp4"


def probe_destination(directory: Path, destination: Path) -> None:
    """Fail now on anything that would otherwise stop publishing the finished clip."""
    names = directory / "names"
    probe = names / destination.name
    link = directory / "link"
    try:
        names.mkdir()
        probe.touch()
        try:
            link.hardlink_to(probe)
        except OSError as error:
            raise RuntimeError(
                f"Cannot record to {destination}: its filesystem must support hard "
                f"links, so a clip can never replace an existing file ({error}). "
                "Choose a path on another filesystem."
            ) from None
        link.unlink()
        shutil.rmtree(names)
    except OSError as error:
        raise RuntimeError(f"Cannot record to {destination}: {error}") from None


def publish_clip(clip: Path, destination: Path, failure: Exception | None) -> None:
    """Link a clip into place, which fails rather than replaces a file.

    Report `failure` too, naming wherever the clip ended up.
    """
    try:
        destination.hardlink_to(clip)
    except OSError as error:
        cause = f" {failure}" if failure is not None else ""
        raise RuntimeError(
            f"Cannot save clip to {destination}: {error}.{cause}"
        ) from None
    shutil.rmtree(clip.parent, ignore_errors=True)
    if failure is not None:
        raise RuntimeError(str(failure).replace(str(clip), str(destination)))


@dataclass(frozen=True)
class ClipProbe:
    """What ffprobe measured. A clip can have no stream or container duration."""

    duration: float | None
    width: int | None
    height: int | None


def probe_clip(path: Path, *, env: dict[str, str]) -> ClipProbe:
    output = ffprobe(
        path,
        "-select_streams",
        "v:0",
        "-show_entries",
        "format=duration:stream=width,height",
        "-of",
        "json",
        env=env,
    )
    data = cast(dict[str, Any], json.loads(output))
    duration = data["format"].get("duration")
    streams = cast(list[dict[str, Any]], data["streams"])
    stream = streams[0] if streams else {}
    return ClipProbe(
        duration=float(duration) if duration is not None else None,
        width=stream.get("width"),
        height=stream.get("height"),
    )


def restore_hidden_frames(
    clip: Path, probe: ClipProbe, *, log: Path, env: dict[str, str]
) -> bool:
    """Remux a clip whose edit list hides its frames (R-REC-3).

    Return whether the clip has a duration. A failed remux is logged because the
    clip stays usable as evidence, and its summary reports the null (R-REC-22).
    """
    if probe.duration is not None:
        return True
    if probe.width is None:
        return False
    remuxed = clip.with_name("remuxed.mp4")
    remux_log = clip.with_name("remux.log")
    try:
        result = run_managed(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-ignore_editlist",
                "1",
                "-i",
                str(clip),
                "-c",
                "copy",
                str(remuxed),
            ],
            log=remux_log,
            env=env,
            timeout=10,
        )
        problem = remux_log.read_text(errors="replace").strip() if result else None
    except (subprocess.TimeoutExpired, OSError) as error:
        problem = str(error)
    with suppress(OSError):
        remux_log.unlink(missing_ok=True)
    if problem is not None:
        remuxed.unlink(missing_ok=True)
        try:
            with log.open("a", errors="backslashreplace") as output:
                output.write(f"Could not restore frames in {clip}: {problem}\n")
        except OSError:
            pass  # The disk that failed the remux can also refuse this note.
        return False
    try:
        has_duration = probe_clip(remuxed, env=env).duration is not None
    except Exception:
        with suppress(OSError):
            remuxed.unlink(missing_ok=True)
        raise
    remuxed.replace(clip)
    return has_duration


def clip_summary(destination: Path, *, env: dict[str, str]) -> dict[str, object]:
    probe = probe_clip(destination, env=env)
    return {
        "path": str(destination),
        "duration_seconds": probe.duration,
        "width": probe.width,
        "height": probe.height,
        "size_bytes": destination.stat().st_size,
    }


@dataclass
class Recording:
    session_dir: Path
    env: dict[str, str]
    stop_requested: Event
    size: tuple[int, int]
    console_capture: ConsoleCapture
    caption_capture: CaptionCapture = field(default_factory=CaptionCapture)
    process: ManagedProcess | None = None
    resources: ExitStack = field(default_factory=ExitStack)
    clip_destination: Path | None = None
    last_summary: dict[str, object] | None = None

    # The compositor may leave cursor pixels even in frames presented
    # after the recorder exits. There is no event that guarantees removal.
    cursor_may_be_embedded: bool = False

    def start(
        self,
        destination: Path,
        *,
        captions: CaptionOptions = CaptionOptions(),
        click_pings: bool = True,
        console_panel: ConsolePanel | None = None,
        compact: bool = False,
    ) -> str | None:
        if self.process is not None:
            return "A recording is already active. Use record-stop first."
        if any(dimension % 2 for dimension in self.size):
            return "Recording requires even display width and height."
        layout = clip_layout(self.size, console_panel)
        if isinstance(layout, str):
            return layout
        try:
            error = new_file_error(self.session_dir, destination, "clip destination")
            if error is not None:
                return error
            self.cursor_may_be_embedded = True
            self.process = self.resources.enter_context(
                start_recording(
                    destination,
                    log=self.session_dir / "recorder.log",
                    env=self.env,
                    stop=self.stop_requested,
                    captions=captions,
                    caption_capture=self.caption_capture,
                    click_pings=click_pings,
                    console=self.console_capture,
                    compact=compact,
                    layout=layout,
                )
            )
        except (RuntimeError, OSError) as error:
            return str(error)
        if self.process is None:
            self.resources.close()
            return "Session stopped while starting recording."
        self.clip_destination = destination
        return None

    def finish(self) -> str | None:
        if self.process is None:
            return "No recording is active."
        self.close()
        return None

    def close(self) -> None:
        try:
            self.resources.close()
            if self.clip_destination is not None:
                self.last_summary = clip_summary(self.clip_destination, env=self.env)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            raise SessionError(self.with_kept_clip(str(error))) from None
        finally:
            self.process = None
            self.clip_destination = None

    def with_kept_clip(self, error: str) -> str:
        clip = kept_clip(self.session_dir)
        return f"{error}\nThe clip remains at {clip}." if clip is not None else error
