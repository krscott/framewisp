import json
import os
from pathlib import Path

import pytest

from framewisp.x11 import needs_mapping, over_capacity, type_text


@pytest.mark.integration
@pytest.mark.parametrize("mapped", [False, True])
def test_unicode_connection_failure_has_context(tmp_path: Path, mapped: bool) -> None:
    """Exercise X11 helper diagnostics without a live runner."""
    session_dir = tmp_path / "disconnected-x11"
    session_dir.mkdir()
    display = ":framewisp-missing"
    if mapped:
        (tmp_path / "x11-keymap.json").write_text(json.dumps({"é": 120}))
    with pytest.raises(RuntimeError) as error:
        type_text(
            session_dir,
            "é",
            interval=0,
            env=os.environ
            | {
                "XDG_RUNTIME_DIR": str(tmp_path),
                "DISPLAY": display,
                "XAUTHORITY": "/dev/null",
            },
        )
    message = str(error.value)
    assert ("xdotool" if mapped else "xmodmap") in message
    assert display in message
    assert str(session_dir) in message and str(tmp_path) in message
    assert "sandbox" in message


@pytest.mark.parametrize(
    "text,mapped",
    [
        ("Hello, World!", []),
        ("Hello é", ["H", "é"]),
        ("ÉtÉ été", ["É", "é"]),
        ('A!a1 ~@#$%^&*()_+{}|:"<>?中', ["A", "!", *'~@#$%^&*()_+{}|:"<>?', "中"]),
        ("e\u0301 ab-c", ["\u0301"]),
    ],
)
def test_mixed_x11_text_maps_non_ascii_and_shifted_ascii(
    text: str, mapped: list[str]
) -> None:
    # Unshifted ASCII keeps its US key; shifted ASCII needs a keycode only
    # beside non-ASCII, because pure ASCII text uses VNC.
    assert needs_mapping(text) == mapped


def cjk(count: int) -> str:
    return "".join(chr(0x4E00 + index) for index in range(count))


@pytest.mark.parametrize(
    "mapped,texts,failed",
    [
        ([], [cjk(128)], None),
        ([], [cjk(129)], 0),
        ([], ["", cjk(127) + "a", "Ab中", "BBB"], None),
        ([], [cjk(127), "Ab中", "Bé"], 2),
        (["中"], [cjk(127) + "中中"], None),
        (list(cjk(128)), ["ABC", cjk(128)], None),
        (list(cjk(128)), ["Aé"], 0),
    ],
)
def test_mapping_capacity_counts_each_mapped_character_once(
    mapped: list[str], texts: list[str], failed: int | None
) -> None:
    assert over_capacity(mapped, texts) == failed
