import pytest

from framewisp.actions import InputAction
from framewisp.keys import UNSHIFTED_KEYS, physical_keys, vnc_keys


def test_shortcut_separates_modifiers() -> None:
    assert physical_keys("CTRL+Shift+Z") == (["ctrl", "shift"], ["z"])
    assert vnc_keys("CTRL+Shift+Z") == ["Z"]


# R-INPUT-2
@pytest.mark.parametrize(
    "name,literal,shifted",
    [
        ("comma", ",", "<"),
        ("period", ".", ">"),
        ("slash", "/", "?"),
        ("minus", "-", "_"),
        ("equal", "=", "+"),
        ("semicolon", ";", ":"),
        ("apostrophe", "'", '"'),
        ("bracketleft", "[", "{"),
        ("bracketright", "]", "}"),
        ("backslash", "\\", "|"),
        ("grave", "`", "~"),
    ],
)
def test_punctuation_aliases_and_shift(name: str, literal: str, shifted: str) -> None:
    assert vnc_keys(f"CTRL+{name.upper()}") == vnc_keys(f"Ctrl+{literal}") == [literal]
    assert vnc_keys(f"Ctrl+Shift+{name}") == [shifted]
    assert InputAction.parse("key", {"chord": f"Ctrl+{name}"}).action == "key"


# R-INPUT-2
@pytest.mark.parametrize(
    "name,literal",
    [
        ("exclam", "!"),
        ("quotedbl", '"'),
        ("numbersign", "#"),
        ("dollar", "$"),
        ("percent", "%"),
        ("ampersand", "&"),
        ("parenleft", "("),
        ("parenright", ")"),
        ("asterisk", "*"),
        ("plus", "+"),
        ("colon", ":"),
        ("less", "<"),
        ("greater", ">"),
        ("question", "?"),
        ("at", "@"),
        ("asciicircum", "^"),
        ("underscore", "_"),
        ("braceleft", "{"),
        ("bar", "|"),
        ("braceright", "}"),
        ("asciitilde", "~"),
    ],
)
def test_shifted_punctuation_aliases(name: str, literal: str) -> None:
    assert vnc_keys(name) == vnc_keys(literal) == [literal]
    assert physical_keys(name) == physical_keys(literal)
    assert physical_keys(f"Ctrl+{name}") == (
        ["ctrl", "shift"],
        [UNSHIFTED_KEYS[literal]],
    )


@pytest.mark.parametrize(
    "name,symbol",
    [("Home", "home"), ("End", "end"), ("Page_Up", "pgup"), ("Page_Down", "pgdn")]
    + [(f"F{number}", f"f{number}") for number in range(1, 13)],
)
def test_navigation_and_function_keys(name: str, symbol: str) -> None:
    assert vnc_keys(f"Shift+{name}") == [symbol]


NONE: list[str] = []


# R-INPUT-7
@pytest.mark.parametrize(
    "chord,vnc,physical",
    [
        ("z+Right", ["z", "right"], (NONE, ["z", "right"])),
        ("Right+Z", ["right", "z"], (NONE, ["right", "z"])),
        ("a++", ["A", "+"], (["shift"], ["a", "="])),
        ("Ctrl+a+b", ["a", "b"], (["ctrl"], ["a", "b"])),
        ("Shift+a+1+Up", ["A", "!", "up"], (["shift"], ["a", "1", "up"])),
        ("a+exclam", ["A", "!"], (["shift"], ["a", "1"])),
    ],
)
def test_chord_holds_several_keys(
    chord: str,
    vnc: list[str],
    physical: tuple[list[str], list[str]],
) -> None:
    assert vnc_keys(chord) == vnc
    assert physical_keys(chord) == physical


@pytest.mark.parametrize(
    "chord",
    [
        "a+a",
        "1+exclam",
        "a+Ctrl",
        "a+Ctrl+b",
        "a+unknown",
        "",
        "Ctrl+",
        "Ctrl+++",
        "++",
        "Ctrl++a",
        "Ctrl+Ctrl+comma",
        "Meta+comma",
        "Ctrl+unknown",
        "F0",
        "F13",
        "Ctrl+é",
        "Ctrl+ comma",
    ],
)
def test_invalid_chords_are_rejected_before_input(chord: str) -> None:
    assert vnc_keys(chord) is None
    with pytest.raises(ValueError, match="Unsupported key combination"):
        InputAction.parse("key", {"chord": chord})
