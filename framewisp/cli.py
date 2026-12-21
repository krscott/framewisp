import argparse
import json
import math
import os
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import cast

from framewisp import inspection_limits as limits
from framewisp.batch import Batch
from framewisp.client import read_session, send_input
from framewisp.compact import PADDING_AFTER, PADDING_BEFORE
from framewisp.connection import (
    MAX_REQUEST_BYTES,
    TEACHING_COMMANDS,
    DesktopSessionMetadata,
    SessionMetadata,
    desktop_command,
    request_desktop,
    session_command,
    teaching_refusal,
)
from framewisp.desktop import stop_sharing
from framewisp.errors import SessionError
from framewisp.finalization import KEY_CAPTIONS, POINTER_CAPTIONS, CaptionOptions
from framewisp.headless import run_session
from framewisp.keys import (
    CLICK_BUTTONS,
    DEFAULT_KEY_HOLD,
    DEFAULT_MODIFIER_LEAD,
    MODIFIERS,
    SCROLL_BUTTONS,
    parse_chord,
)
from framewisp.layout import (
    CONSOLE_POSITIONS,
    DEFAULT_CELL_SCALE,
    DEFAULT_CONSOLE_POSITION,
    DEFAULT_CONSOLE_SIZE,
    ConsolePanel,
    clip_layout,
)
from framewisp.pointer import DEFAULT_MOVE_DURATION
from framewisp.recovery import (
    headless_runner_stopped,
    recover_session,
    stopped_runner_message,
)
from framewisp.screenshots import screenshot
from framewisp.sessions import resolve_session_dir


def seconds(value: str) -> float:
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise argparse.ArgumentTypeError(
            "must be a finite, nonnegative number of seconds"
        )
    return result


def positive_integer(value: str) -> int:
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run a headless Wayland or X11 app, or attach to your desktop."
    )
    parser.add_argument(
        "--agent-skill",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print the bundled agent skill Markdown and exit (use alone)",
    )
    parser.add_argument(
        "--stop-sharing",
        action="store_true",
        help="emergency stop for whichever session is sharing the desktop",
    )
    parser.add_argument(
        "session",
        nargs="?",
        metavar="SESSION",
        help="project-scoped session name (e.g. browser), or the path of a session directory (e.g. ./browser or /tmp/browser)",
    )
    commands = parser.add_subparsers(dest="command")

    commands.add_parser(
        "status", help="report live headless app and recording state as JSON"
    )
    commands.add_parser(
        "recover",
        help="recover a session directory after its session's runner died, preserving logs",
    )
    commands.add_parser("stop", help="stop a headless session and wait for cleanup")

    inspect = commands.add_parser(
        "inspect", help="query accessible UI objects in a headless session"
    )
    inspect.add_argument(
        "--json",
        action="store_true",
        required=True,
        help="print a structured observation",
    )
    inspect.add_argument("--role", help="case-insensitive exact AT-SPI role")
    inspect.add_argument("--name", help="case-insensitive accessible name substring")
    inspect.add_argument("--text", help="case-insensitive accessible text substring")
    inspect.add_argument(
        "--max-depth",
        type=int,
        default=limits.DEFAULT_MAX_DEPTH,
        help=f"tree depth, 1-{limits.MAX_DEPTH} (default: {limits.DEFAULT_MAX_DEPTH})",
    )
    inspect.add_argument(
        "--limit",
        type=int,
        default=limits.DEFAULT_MATCH_LIMIT,
        help=f"result count, 1-{limits.MAX_MATCH_LIMIT} (default: {limits.DEFAULT_MATCH_LIMIT})",
    )
    inspect.add_argument(
        "--max-nodes",
        type=int,
        default=limits.DEFAULT_MAX_NODES,
        help=f"visited nodes, 1-{limits.MAX_NODES} (default: {limits.DEFAULT_MAX_NODES})",
    )
    inspect.add_argument(
        "--timeout",
        type=seconds,
        default=limits.DEFAULT_INSPECT_TIMEOUT,
        help=f"query budget, >0 to {limits.MAX_TIMEOUT} seconds (default: {limits.DEFAULT_INSPECT_TIMEOUT:g})",
    )

    batch = commands.add_parser(
        "batch",
        help="run ordered headless steps and an optional screenshot from JSON",
        description="Validate all steps, execute without interleaving, and print JSON results. "
        "Stop at the first failure; completed steps cannot be rolled back. "
        f"The checks baseline/wait/assert accept limits: {{max_nodes: 1..{limits.MAX_NODES} (default {limits.DEFAULT_MAX_NODES}), "
        f"max_depth: 1..{limits.MAX_DEPTH} (default {limits.DEFAULT_MAX_DEPTH}), timeout: >0..{limits.MAX_TIMEOUT} seconds (default {limits.DEFAULT_CHECK_TIMEOUT})}}. "
        f"The required check timeout (>0..{limits.MAX_TIMEOUT} seconds) caps all queries. "
        "Use interval 0 for unpaced typing. A screenshot is not an app acknowledgement.",
    )
    batch.add_argument(
        "--file",
        type=Path,
        required=True,
        help="JSON file with steps and an optional screenshot",
    )

    attach = commands.add_parser(
        "attach",
        help="share an existing desktop through its permission dialog",
        description="Share an existing desktop through its permission dialog. Your own "
        "input pauses agent actions on GNOME on Xorg, and on COSMIC on Wayland if the "
        "activity service is installed.",
    )
    attach.add_argument(
        "--low-latency",
        action="store_true",
        help="wait 5 ms after moving before a click and request faster PipeWire "
        "capture while streaming (may increase CPU use)",
    )
    teach = commands.add_parser(
        "teach",
        help="capture a lesson from your desktop without keyboard or pointer access",
    )
    teach.add_argument("directory", type=Path, help="new directory for the lesson")
    teach.add_argument("--goal", required=True, help="what the agent should learn")
    note = commands.add_parser(
        "teach-note", help="add an explanation to an active teaching session"
    )
    note.add_argument("text", help="intent, variable inputs, or an expected result")

    run = commands.add_parser(
        "run", help="run an app until it exits or you interrupt it"
    )
    run.add_argument(
        "--x11", action="store_true", help="run the app on a private Xwayland display"
    )
    run.add_argument(
        "--real-env",
        action="store_true",
        help="give the app the environment framewisp was started with, including "
        "its home, XDG and temp directories, fonts, theme, graphics drivers, locale, "
        "time zone and desktop identity, instead of a sanitized one; output can then differ "
        "between hosts",
    )
    run.add_argument(
        "--record",
        type=Path,
        metavar="FILE",
        help="record a clip to FILE, starting before the app launches; record-stop "
        "or the end of the session finishes it",
    )
    run.add_argument(
        "--width",
        type=positive_integer,
        default=1280,
        help="display width in pixels (default: 1280)",
    )
    run.add_argument(
        "--height",
        type=positive_integer,
        default=720,
        help="display height in pixels (default: 720)",
    )
    run.add_argument(
        "app_command",
        metavar="APP",
        nargs=argparse.REMAINDER,
        help="-- APP [ARGS...]: the app executable and its arguments",
    )

    record_start = commands.add_parser("record-start", help="start recording a clip")
    record_start.add_argument("path", type=Path, metavar="FILE")
    for recording_parser in (run, record_start):
        recording_parser.add_argument(
            "--compact",
            action="store_true",
            help=f"trim gaps between inputs, keeping {PADDING_BEFORE:g} s before and {PADDING_AFTER:g} s after, preserving batch waits and screenshot delays",
        )
        recording_parser.add_argument(
            "--console",
            action="store_true",
            help="add a console panel of timestamped app stdout/stderr to the clip",
        )
        recording_parser.add_argument(
            "--console-position",
            choices=CONSOLE_POSITIONS,
            help=f"clip edge for the console panel (default: {DEFAULT_CONSOLE_POSITION}; requires --console)",
        )
        recording_parser.add_argument(
            "--console-size",
            type=positive_integer,
            metavar="PIXELS",
            help=f"even console panel width for left or right, height for top or bottom; the other dimension follows the GUI (default: {DEFAULT_CONSOLE_SIZE}; requires --console)",
        )
        recording_parser.add_argument(
            "--console-cell-scale",
            type=float,
            metavar="FACTOR",
            help="assume each console text cell is FACTOR times the console font's cell, so fewer rows and columns fit; raise it, e.g. to 1.1, for scripts such as Thai or Devanagari that draw larger (default: 1; requires --console)",
        )
        recording_parser.add_argument(
            "--pointer-captions",
            choices=POINTER_CAPTIONS,
            help="caption all pointer actions or only modified clicks and drags",
        )
        recording_parser.add_argument(
            "--key-captions",
            choices=KEY_CAPTIONS,
            help="caption all keyboard input (including typed text) or only shortcuts and named non-printing keys",
        )
        recording_parser.add_argument(
            "--no-click-pings",
            action="store_true",
            help="record without the click ping at each press and the hold disc that follows drags",
        )
    commands.add_parser(
        "record-stop", help="finalize the active clip and keep the app running"
    )

    screenshot_parser = commands.add_parser(
        "screenshot", help="save the current display as a PNG"
    )
    screenshot_parser.add_argument("path", type=Path)
    screenshot_parser.add_argument(
        "--region",
        type=int,
        nargs=4,
        metavar=("X", "Y", "WIDTH", "HEIGHT"),
        help="capture a known region in display pixels (headless only); omit for full context",
    )
    screenshot_parser.add_argument(
        "--json",
        action="store_true",
        help="print screenshot metadata, including the geometry generation for attached sessions",
    )
    screenshot_parser.add_argument(
        "--delay",
        type=seconds,
        default=0.0,
        metavar="SECONDS",
        help="wait this many seconds before capturing (default: 0)",
    )

    move = commands.add_parser("move", help="move the pointer without pressing buttons")
    move.add_argument("x", type=int)
    move.add_argument("y", type=int)

    click = commands.add_parser(
        "click", help="send one or two clicks at display coordinates"
    )
    click.add_argument("x", type=int)
    click.add_argument("y", type=int)
    click.add_argument(
        "--button",
        choices=CLICK_BUTTONS,
        default="left",
        help="mouse button (default: left)",
    )
    click.add_argument(
        "--count",
        type=int,
        choices=[1, 2],
        default=1,
        help="click count, with 0.1 seconds between clicks (default: 1)",
    )

    scroll = commands.add_parser(
        "scroll", help="send wheel ticks at display coordinates"
    )
    scroll.add_argument("x", type=int)
    scroll.add_argument("y", type=int)
    scroll.add_argument("direction", choices=SCROLL_BUTTONS)
    scroll.add_argument(
        "--ticks", type=int, default=1, help="positive wheel tick count (default: 1)"
    )

    drag = commands.add_parser("drag", help="drag with a mouse button")
    drag.add_argument(
        "--button",
        choices=CLICK_BUTTONS,
        default="left",
        help="mouse button (default: left)",
    )
    drag.add_argument("x1", type=int)
    drag.add_argument("y1", type=int)
    drag.add_argument("x2", type=int)
    drag.add_argument("y2", type=int)
    drag.add_argument(
        "--duration",
        type=seconds,
        default=0.4,
        metavar="SECONDS",
        help="time spent dragging (default: 0.4; 0 moves immediately)",
    )

    for pointer in (move, click, scroll, drag):
        pointer.add_argument(
            "--geometry-generation",
            type=int,
            default=argparse.SUPPRESS,
            help="require the mapping from an attached screenshot --json",
        )
        pointer.add_argument(
            "--move-duration",
            type=seconds,
            default=None,
            metavar="SECONDS",
            help="time moving to the target or drag start (headless only; default: 0.3; 0 moves immediately; maximum: 300)",
        )

    for gesture in (click, drag):
        gesture.add_argument(
            "--modifier",
            action="append",
            choices=sorted(MODIFIERS),
            type=str.lower,
            default=[],
            help="hold a modifier for the gesture; repeat for combinations",
        )

    typing = commands.add_parser("type", help="type printable Unicode text")
    typing.add_argument("text")
    typing.add_argument(
        "--interval",
        type=seconds,
        default=0.08,
        metavar="SECONDS",
        help="time between characters (default: 0.08; 0 types immediately)",
    )

    key = commands.add_parser(
        "key",
        help="press, hold, and release one or more keys",
        description="Send one or more keys held together, after optional Ctrl, Shift, and Alt modifiers, each at most once. "
        "Names are case-insensitive; letter case does not imply Shift. "
        "Keys: a-z, 0-9, Space, Return, Tab, BackSpace, Escape, Delete, Left, Right, Up, Down, "
        "Home, End, Page_Up, Page_Down, F1-F12, and ASCII punctuation names or literals "
        "(comma, period, slash, minus, equal, semicolon, apostrophe, bracketleft, "
        "bracketright, backslash, grave, exclam, quotedbl, numbersign, dollar, percent, "
        "ampersand, parenleft, parenright, asterisk, plus, colon, less, greater, question, "
        "at, asciicircum, underscore, braceleft, bar, braceright, asciitilde). "
        "Use plus or a doubled '+' separator, for example Ctrl+plus or Ctrl++.",
    )
    key.add_argument(
        "chord",
        metavar="CHORD",
        help="for example: Return, Ctrl+a, Ctrl+comma, Ctrl+Shift+z, z+Right",
    )
    key.add_argument(
        "--hold",
        type=seconds,
        default=DEFAULT_KEY_HOLD,
        metavar="SECONDS",
        help=f"time to hold the keys down (default: {DEFAULT_KEY_HOLD}; 0 releases immediately; maximum: 300)",
    )
    for modified in (click, drag, key):
        modified.add_argument(
            "--modifier-lead",
            type=seconds,
            default=DEFAULT_MODIFIER_LEAD,
            metavar="SECONDS",
            help=f"time modifiers are held before the rest of the input goes down and after it comes up (default: {DEFAULT_MODIFIER_LEAD}; 0 sends them together; maximum: 300)",
        )
    for keyboard_parser in (typing, key):
        keyboard_parser.add_argument(
            "--private",
            action="store_true",
            default=argparse.SUPPRESS,
            help="omit this input's caption and log value",
        )

    # Paths need not be valid text, and printing one must not end a session.
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="surrogateescape")
    args = parser.parse_args()
    if getattr(args, "agent_skill", False):
        parser.error("--agent-skill must be used alone")
    if args.stop_sharing:
        if args.session is not None or args.command is not None:
            parser.error("--stop-sharing takes no session or command")
        raise SystemExit(stop_sharing())
    if args.session is None or args.command is None:
        parser.error(
            "SESSION and COMMAND are required (or use --stop-sharing or --agent-skill)"
        )
    try:
        session_dir = resolve_session_dir(args.session)
    except (ValueError, OSError, subprocess.TimeoutExpired) as error:
        parser.error(f"Cannot resolve the session directory: {error}")
    if args.command == "inspect":
        from framewisp.inspection import Query

        try:
            args.query = Query(
                role=args.role,
                name=args.name,
                text=args.text,
                max_depth=args.max_depth,
                limit=args.limit,
                max_nodes=args.max_nodes,
                timeout=args.timeout,
            )
        except ValueError as error:
            parser.error(str(error))
    if args.command == "batch":
        try:
            with args.file.open("rb") as source:
                content = source.read(MAX_REQUEST_BYTES + 1)
            if len(content) > MAX_REQUEST_BYTES:
                raise ValueError("Batch file exceeds the 1 MiB limit.")
            args.batch = Batch.parse(json.loads(content), directory=Path.cwd())
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as error:
            parser.error(f"Invalid batch: {error}")
    if args.command in {"click", "drag"} and len(set(args.modifier)) != len(
        args.modifier
    ):
        parser.error("each --modifier may only be specified once")
    if args.command == "scroll" and args.ticks < 1:
        parser.error("--ticks must be a positive integer")
    if (
        args.command in {"move", "click", "scroll", "drag"}
        and args.move_duration is not None
        and args.move_duration > 300
    ):
        parser.error("--move-duration must not exceed 300 seconds")
    if args.command == "type" and any(not char.isprintable() for char in args.text):
        parser.error(
            "type supports printable characters only; use key for Return or Tab"
        )
    if args.command in {"click", "drag", "key"} and args.modifier_lead > 300:
        parser.error("--modifier-lead must not exceed 300 seconds")
    if args.command == "key" and args.hold > 300:
        parser.error("--hold must not exceed 300 seconds")
    if args.command == "key" and parse_chord(args.chord) is None:
        parser.error(
            "unsupported key combination; use key --help for supported keys and modifiers"
        )
    if args.command in {"run", "record-start"}:
        args.captions = CaptionOptions(
            pointer=args.pointer_captions, key=args.key_captions
        )
        if args.command == "run" and args.captions.enabled and args.record is None:
            parser.error(
                "--pointer-captions and --key-captions require --record; "
                "use record-start for later clips"
            )
        placed = (
            args.console_position is not None
            or args.console_size is not None
            or args.console_cell_scale is not None
        )
        if placed and not args.console:
            parser.error(
                "--console-position, --console-size and --console-cell-scale "
                "require --console"
            )
        args.console_panel = None
        if args.console:
            try:
                args.console_panel = ConsolePanel(
                    args.console_position or DEFAULT_CONSOLE_POSITION,
                    args.console_size or DEFAULT_CONSOLE_SIZE,
                    (
                        DEFAULT_CELL_SCALE
                        if args.console_cell_scale is None
                        else args.console_cell_scale
                    ),
                )
            except ValueError as error:
                parser.error(str(error))
        if args.command == "run" and args.no_click_pings and args.record is None:
            parser.error(
                "--no-click-pings requires --record; use record-start --no-click-pings for later clips"
            )
    if args.command == "run":
        if args.compact and args.record is None:
            parser.error(
                "--compact requires --record; use record-start --compact for later clips"
            )
        if args.console and args.record is None:
            parser.error(
                "--console requires --record; use record-start --console for later clips"
            )
        if not args.app_command or args.app_command == ["--"]:
            parser.error("run requires an app command after --")
        if args.record is not None and (args.width % 2 or args.height % 2):
            parser.error("--record requires even --width and --height")
        layout = clip_layout((args.width, args.height), args.console_panel)
        if isinstance(layout, str):
            parser.error(layout)
    if args.command == "teach":
        if not args.goal.strip():
            parser.error("--goal must not be blank")
        args.directory = args.directory.absolute()
        if args.directory.exists() or args.directory.is_symlink():
            parser.error(
                "Teaching requires a new lesson directory; choose a different path."
            )
        parent = args.directory.parent
        if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
            parser.error(
                f"The lesson's parent must be an existing writable directory: {parent}"
            )
    if args.command in {"run", "attach", "teach", "recover"}:
        try:
            result = dispatch_lifecycle(session_dir, args)
        except (SessionError, OSError, subprocess.TimeoutExpired) as error:
            parser.exit(1, f"Session {session_dir}: {error}\n")
        raise SystemExit(result)
    if args.command == "screenshot" and args.delay:
        # Wait first, so that the single read below sees the session the screenshot shows.
        time.sleep(args.delay)
    try:
        session = read_session(session_dir)
    except SessionError as error:
        parser.exit(1, f"{error}\n")
    if (
        isinstance(session, DesktopSessionMetadata)
        and session.kind == "teaching"
        and args.command not in TEACHING_COMMANDS
    ):
        parser.exit(1, f"Session {session_dir}: {teaching_refusal(args.command)}\n")
    try:
        result = dispatch_session_command(session, args)
    except (SessionError, OSError, subprocess.TimeoutExpired) as error:
        if (
            isinstance(error, SessionError)
            and error.unreachable
            and headless_runner_stopped(session_dir)
        ):
            parser.exit(
                1, f"Session {session_dir}: {stopped_runner_message(session_dir)}\n"
            )
        parser.exit(1, f"Session {session_dir}: {error}\n")
    raise SystemExit(result)


def dispatch_lifecycle(session_dir: Path, args: argparse.Namespace) -> int:
    if args.command in {"attach", "teach"}:
        # Desktop portal imports are only needed by the runner of an attached or teaching session.
        from framewisp.attach import attach_session

        if args.command == "teach":
            from framewisp.teaching import Teaching

            return attach_session(
                session_dir, teaching=Teaching(args.directory, args.goal)
            )
        return attach_session(session_dir, low_latency=args.low_latency)
    if args.command == "recover":
        return recover_session(session_dir)
    app_command: list[str] = args.app_command
    if app_command[:1] == ["--"]:
        app_command = app_command[1:]
    return run_session(
        session_dir,
        app_command,
        clip_destination=args.record,
        captions=args.captions,
        click_pings=not args.no_click_pings,
        console_panel=args.console_panel,
        compact=args.compact,
        size=(args.width, args.height),
        x11=args.x11,
        real_env=args.real_env,
    )


def dispatch_session_command(session: SessionMetadata, args: argparse.Namespace) -> int:
    if args.command == "inspect":
        if isinstance(session, DesktopSessionMetadata):
            raise SessionError(
                "inspect supports headless sessions only; use screenshot in attached and teaching sessions"
            )
        from framewisp.inspection import inspect_session

        observation = inspect_session(session, args.query)
        if observation["status"] != "ok" and headless_runner_stopped(
            session.session_directory
        ):
            message = stopped_runner_message(session.session_directory)
            cast(list[str], observation["hints"]).append(message)
            print(f"Session {session.session_directory}: {message}", file=sys.stderr)
        print(json.dumps(observation, ensure_ascii=False, allow_nan=False))
        return 0 if observation["status"] == "ok" else 1
    if args.command == "batch":
        if isinstance(session, DesktopSessionMetadata):
            raise SessionError("batch supports headless sessions only.")
        batch: Batch = args.batch
        return session_command(session, "batch", parameters=batch.parameters())
    if args.command == "teach-note":
        if (
            not isinstance(session, DesktopSessionMetadata)
            or session.kind != "teaching"
        ):
            raise SessionError("teach-note requires a teaching session.")
        return request_desktop(session, "teach-note", {"text": args.text})
    if args.command in {"record-start", "record-stop", "status", "stop"}:
        if isinstance(session, DesktopSessionMetadata):
            if args.command in {"status", "stop"}:
                raise SessionError(
                    "status and stop manage headless sessions. The user ends this session with Ctrl+C "
                    "in its terminal."
                )
            return request_desktop(session, args.command, {})
        return session_command(
            session,
            args.command,
            args.path if args.command == "record-start" else None,
            captions=getattr(args, "captions", CaptionOptions()),
            click_pings=not getattr(args, "no_click_pings", False),
            console_panel=getattr(args, "console_panel", None),
            compact=getattr(args, "compact", False),
        )
    if args.command == "screenshot":
        if isinstance(session, DesktopSessionMetadata):
            if args.region is not None:
                raise SessionError(
                    "screenshot --region supports headless sessions only."
                )
            if args.json and session.kind == "teaching":
                raise SessionError(
                    "screenshot --json does not support teaching sessions."
                )
            path = str(args.path.resolve())
            data = desktop_command(session, "screenshot", {"path": path})
            if args.json:
                assert data is not None
                print(json.dumps({"path": path, **asdict(data)}))
            return 0
        return screenshot(
            session,
            args.path,
            region=tuple(args.region) if args.region is not None else None,
            metadata=args.json,
        )
    if args.command in {"move", "click", "scroll", "drag"}:
        if isinstance(session, DesktopSessionMetadata):
            if args.move_duration is not None:
                raise SessionError(
                    "--move-duration is supported only for headless sessions."
                )
        elif args.move_duration is None:
            args.move_duration = DEFAULT_MOVE_DURATION
    parameters = {
        key: value
        for key, value in vars(args).items()
        if key not in {"session", "command", "stop_sharing"}
    }
    return send_input(session, args.command, parameters)
