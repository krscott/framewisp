"""X11 text input in the private Xwayland server."""

import json
import subprocess
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from string import ascii_uppercase

from framewisp.errors import SessionError, display_command
from framewisp.keys import UNSHIFTED_KEYS

MAX_MAPPED_CHARACTERS = 128
CAPACITY_ERROR = (
    f"X11 typing supports at most {MAX_MAPPED_CHARACTERS} distinct mapped "
    "characters per session: "
    "non-ASCII characters, plus uppercase letters and Shift punctuation in text "
    "that also contains non-ASCII. Start a new session to use a different "
    "character set."
)
# Xwayland can ignore XTest Shift, so xdotool cannot type these on their US keys.
SHIFTED_ASCII = frozenset(ascii_uppercase).union(UNSHIFTED_KEYS)


def keymap_path(runtime_dir: Path) -> Path:
    return runtime_dir / "x11-keymap.json"


def mapped_characters(runtime_dir: Path) -> dict[str, int]:
    """Return the session's persistent character keycodes."""
    path = keymap_path(runtime_dir)
    return json.loads(path.read_text()) if path.exists() else {}


def needs_mapping(text: str) -> list[str]:
    """Return the distinct characters of an X11 text command that need a keycode."""
    # Pure ASCII text uses VNC and the US keymap, which sends Shift itself.
    if text.isascii():
        return []
    return [
        char
        for char in dict.fromkeys(text)
        if not char.isascii() or char in SHIFTED_ASCII
    ]


def over_capacity(mapped: Iterable[str], texts: Sequence[str]) -> int | None:
    """Return the index of the first text that would exceed the mapping limit."""
    characters = set(mapped)
    for index, text in enumerate(texts):
        characters.update(needs_mapping(text))
        if len(characters) > MAX_MAPPED_CHARACTERS:
            return index
    return None


def type_text(
    session_dir: Path,
    text: str,
    *,
    interval: float,
    env: dict[str, str],
    cancelled: Callable[[], bool] | None = None,
) -> int:
    # Apps resolve queued keycodes later. Never reuse a code for a
    # different character, even across completed commands while an app is busy.
    runtime_dir = Path(env["XDG_RUNTIME_DIR"])
    codes = mapped_characters(runtime_dir)
    if over_capacity(codes, [text]) is not None:
        raise SessionError(CAPACITY_ERROR, input_message=CAPACITY_ERROR)
    characters = [char for char in needs_mapping(text) if char not in codes]
    # Upper US keycodes, excluding the modifier aliases. Numeric xdotool codes
    # avoid its temporary Unicode remappings, which lose queued characters.
    available = [
        code for code in range(120, 256) if code not in {133, 134, 203, 204, 205, 206}
    ]
    added = dict(zip(characters, available[len(codes) :]))
    if added:
        # Both levels hold the character, so held or ignored Shift never changes
        # its case. One keysym alone would make X derive a lowercase level.
        mapping = "".join(
            f"keycode {code} = U{ord(char):04X} U{ord(char):04X}\n"
            for char, code in added.items()
        )
        display_command(
            session_dir,
            ["xmodmap", "-"],
            runtime_dir=runtime_dir,
            display=env["DISPLAY"],
            input_text=mapping,
            env=env,
            timeout=10,
            cancelled=cancelled,
            input_content=True,
        )
        codes.update(added)
        keymap_path(runtime_dir).write_text(json.dumps(codes))
    # The first XTest event initializes Xwayland's virtual keyboard. Release an
    # already-up modifier, then allow focus to settle before typing real keys.
    arguments = ["xdotool", "keyup", "Shift_L", "sleep", "0.1"]
    # Mapped characters use their keycodes; the rest are unshifted US keysyms.
    keys = [
        str(codes[char]) if char in codes else f"0x{ord(char):02x}" for char in text
    ]
    for index, key in enumerate(keys):
        if index and interval:
            arguments.extend(["sleep", str(interval)])
        arguments.extend(["key", "--delay", "0", key])
    try:
        return display_command(
            session_dir,
            arguments,
            runtime_dir=runtime_dir,
            display=env["DISPLAY"],
            env=env,
            timeout=15 + max(0, len(text) - 1) * interval,
            cancelled=cancelled,
            input_content=True,
        )
    except BaseException as error:
        # XTest keys outlive xdotool if it is interrupted between press/release.
        try:
            subprocess.run(
                [
                    "xdotool",
                    "keyup",
                    "--delay",
                    "0",
                    *dict.fromkeys(keys),
                ],
                env=env,
                check=True,
                timeout=1,
                capture_output=True,
            )
        except (OSError, subprocess.SubprocessError) as cleanup_error:
            # Keep the original display diagnostics, but make failed release
            # fatal to the worker so subsequent input cannot inherit held keys.
            raise RuntimeError(
                f"{error}\nCould not release X11 keys: {cleanup_error}"
            ) from cleanup_error
        raise
