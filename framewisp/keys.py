"""Supported input names and chord translation."""

from itertools import takewhile
from string import ascii_lowercase, digits

PUNCTUATION = {
    "comma": ",",
    "period": ".",
    "slash": "/",
    "minus": "-",
    "equal": "=",
    "semicolon": ";",
    "apostrophe": "'",
    "bracketleft": "[",
    "bracketright": "]",
    "backslash": "\\",
    "grave": "`",
    "exclam": "!",
    "quotedbl": '"',
    "numbersign": "#",
    "dollar": "$",
    "percent": "%",
    "ampersand": "&",
    "parenleft": "(",
    "parenright": ")",
    "asterisk": "*",
    "plus": "+",
    "colon": ":",
    "less": "<",
    "greater": ">",
    "question": "?",
    "at": "@",
    "asciicircum": "^",
    "underscore": "_",
    "braceleft": "{",
    "bar": "|",
    "braceright": "}",
    "asciitilde": "~",
}
# Symbols on the same US-layout physical key with Shift held.
SHIFTED_KEYS = dict(zip("1234567890-=[]\\;'`,./", '!@#$%^&*()_+{}|:"~<>?'))
UNSHIFTED_KEYS = {shifted: base for base, shifted in SHIFTED_KEYS.items()}

KEYS = (
    {
        "return": "enter",
        "tab": "tab",
        "backspace": "bsp",
        "escape": "esc",
        "delete": "delete",
        "left": "left",
        "right": "right",
        "up": "up",
        "down": "down",
        "space": "space",
        "home": "home",
        "end": "end",
        "page_up": "pgup",
        "page_down": "pgdn",
    }
    | {character: character for character in ascii_lowercase + digits}
    | {f"f{number}": f"f{number}" for number in range(1, 13)}
    | PUNCTUATION
    | {character: character for character in PUNCTUATION.values()}
)
MODIFIERS = {"ctrl", "shift", "alt"}
# Apps that poll the keyboard once per frame miss a shorter tap. This covers a
# frame at 30 fps and stays well below the key repeat delay.
DEFAULT_KEY_HOLD = 0.05
# Apps that poll once per frame must see modifiers held before the keys or
# button they modify, or they read both as new in one frame. Dolphin then fires
# the plain-key hotkey too. This covers a frame at 30 fps.
DEFAULT_MODIFIER_LEAD = 0.05
CLICK_BUTTONS = {"left": 1, "middle": 2, "right": 3}
SCROLL_BUTTONS = {"up": 4, "down": 5, "left": 6, "right": 7}


def parse_chord(chord: str) -> tuple[list[str], list[str]] | None:
    """Validate a chord and return its modifiers and normalized VNC symbols."""
    # A literal plus is either the whole chord or follows a '+' separator.
    if chord == "+" or chord.endswith("++"):
        chord = chord[:-1] + "plus"
    names = chord.lower().split("+")
    modifiers = list(takewhile(MODIFIERS.__contains__, names))
    keys = names[len(modifiers) :]
    if not keys or any(key not in KEYS for key in keys):
        return None
    symbols = [KEYS[key] for key in keys]
    # One physical key cannot be held twice, so 1+exclam is as invalid as a+a.
    physical = [UNSHIFTED_KEYS.get(symbol, symbol) for symbol in symbols]
    for held in (modifiers, physical):
        if len(set(held)) != len(held):
            return None
    return modifiers, symbols


def physical_keys(chord: str) -> tuple[list[str], list[str]] | None:
    """Return a chord's modifiers and keys on a US layout, each in press order."""
    parsed = parse_chord(chord)
    if parsed is None:
        return None
    modifiers, symbols = parsed
    # Shifted punctuation names and literals imply Shift.
    if "shift" not in modifiers and any(symbol in UNSHIFTED_KEYS for symbol in symbols):
        modifiers = [*modifiers, "shift"]
    return modifiers, [UNSHIFTED_KEYS.get(symbol, symbol) for symbol in symbols]


def vnc_keys(chord: str) -> tuple[list[str], list[str]] | None:
    """Return a chord's modifiers and VNC key symbols, each in press order."""
    physical = physical_keys(chord)
    if physical is None or "shift" not in physical[0]:
        return physical
    modifiers, keys = physical
    # wayvnc adjusts modifiers to match the supplied keysym. Send the shifted
    # symbol too, or it clears Shift (and other held modifiers) for this key.
    # vncdotool has no ISO_Left_Tab name. It sends a single character's ordinal
    # as the RFB keysym, so encode that keysym directly.
    shifted = (
        SHIFTED_KEYS
        | {letter: letter.upper() for letter in ascii_lowercase}
        | {"tab": chr(0xFE20)}
    )
    return modifiers, [shifted.get(key, key) for key in keys]
