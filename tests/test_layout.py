import json
import os
import subprocess
from pathlib import Path

import pytest
from PIL import Image, ImageChops

from framewisp.console import ConsoleCapture, console_frames
from framewisp.finalization import CaptionOptions, render_clip
from framewisp.layout import (
    CONSOLE_POSITIONS,
    MAX_CLIP_DIMENSION,
    MAX_FRAME_CELLS,
    ClipLayout,
    ConsolePanel,
    ConsolePosition,
    Rect,
    clip_layout,
    min_console_panel_height,
    min_console_panel_width,
    plain_layout,
    text_columns,
    text_rows,
)
from framewisp.recording import clip_summary

GUI_SIZE = (640, 480)
GUI_COLOUR = 0x2060A0
CONSOLE_PANEL_COLOUR = (0x16, 0x1B, 0x22)
# H.264 moves flat colours and sharp edges by less than this after a second encode.
TOLERANCE = 28


def console_panel_layout(
    display: tuple[int, int], position: ConsolePosition, pixels: int
) -> ClipLayout:
    layout = clip_layout(display, ConsolePanel(position, pixels))
    assert isinstance(layout, ClipLayout)
    return layout


def source_video(path: Path, size: tuple[int, int]) -> None:
    """Write a still GUI with a distinct marker in each corner."""
    width, height = size
    boxes = [
        (0, 0, "red"),
        (width - 40, 0, "lime"),
        (0, height - 40, "yellow"),
        (width - 40, height - 40, "magenta"),
    ]
    markers = ",".join(
        f"drawbox=x={x}:y={y}:w=40:h=40:color={colour}:t=fill" for x, y, colour in boxes
    )
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x{GUI_COLOUR:06x}:s={width}x{height}:r=30:d=2,{markers}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "1",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )


def frame(clip: Path, size: tuple[int, int], second: float = 0.5) -> Image.Image:
    data = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            str(second),
            "-i",
            str(clip),
            "-frames:v",
            "1",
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
    return Image.frombytes("RGB", size, data)


def crop(image: Image.Image, area: Rect) -> Image.Image:
    return image.crop((area.x, area.y, area.right, area.bottom))


def difference(first: Image.Image, second: Image.Image) -> int:
    assert first.size == second.size
    return max(ImageChops.difference(first, second).tobytes())


def ink_box(
    image: Image.Image, background: Image.Image
) -> tuple[int, int, int, int] | None:
    """Bound the pixels that clearly differ from a same-sized background."""
    mask = ImageChops.difference(image, background).convert("L")
    return ImageChops.subtract(mask, Image.new("L", mask.size, TOLERANCE)).getbbox()


def caption_events() -> str:
    return "".join(
        json.dumps(
            {
                "id": "typed",
                "event": event,
                "time": 10 + stamp,
                "action": "type",
                "parameters": {"interval": 0},
                "returncode": 0,
                "error": None,
            }
        )
        + "\n"
        for event, stamp in (("start", 0.2), ("end", 1.5))
    )


def render(
    tmp_path: Path,
    name: str,
    layout: ClipLayout,
    *,
    display: tuple[int, int] = GUI_SIZE,
    captions: CaptionOptions = CaptionOptions(),
    caption: str = "",
) -> Image.Image:
    """Render a two-second still clip and return a frame from while a caption shows."""
    clip = tmp_path / f"{name}.mp4"
    source_video(clip, display)
    inputs = tmp_path / f"{name}.jsonl"
    inputs.write_text(caption_events() if caption else "")
    console = tmp_path / "console.jsonl"
    if not console.exists():
        console.write_text("")
    render_clip(
        clip,
        input_log=inputs,
        origin=10,
        stopped=12,
        log=tmp_path / "finalization.log",
        captions=captions,
        literal_captions={"typed": f"Type: {caption}"} if caption else None,
        click_pings=False,
        console=ConsoleCapture(tmp_path),
        layout=layout,
        env=dict(os.environ),
    )
    summary = clip_summary(clip, env=dict(os.environ))
    assert (summary["width"], summary["height"]) == (layout.width, layout.height)
    return frame(clip, (layout.width, layout.height))


# R-REC-12, R-REC-13
@pytest.mark.parametrize(
    ("position", "pixels", "clip", "gui", "console_panel"),
    [
        ("right", 640, (1280, 480), Rect(0, 0, 640, 480), Rect(640, 0, 640, 480)),
        ("right", 400, (1040, 480), Rect(0, 0, 640, 480), Rect(640, 0, 400, 480)),
        ("left", 640, (1280, 480), Rect(640, 0, 640, 480), Rect(0, 0, 640, 480)),
        ("left", 400, (1040, 480), Rect(400, 0, 640, 480), Rect(0, 0, 400, 480)),
        ("top", 640, (640, 1120), Rect(0, 640, 640, 480), Rect(0, 0, 640, 640)),
        ("top", 200, (640, 680), Rect(0, 200, 640, 480), Rect(0, 0, 640, 200)),
        ("bottom", 640, (640, 1120), Rect(0, 0, 640, 480), Rect(0, 480, 640, 640)),
        ("bottom", 200, (640, 680), Rect(0, 0, 640, 480), Rect(0, 480, 640, 200)),
    ],
)
def test_layout_places_console_panel_and_gui(
    position: ConsolePosition,
    pixels: int,
    clip: tuple[int, int],
    gui: Rect,
    console_panel: Rect,
) -> None:
    layout = console_panel_layout(GUI_SIZE, position, pixels)
    assert (layout.width, layout.height) == clip
    assert layout.gui == gui
    assert layout.console_panel == console_panel


# R-REC-12, R-REC-13
def test_console_panel_defaults_to_640_pixels_on_the_right() -> None:
    assert ConsolePanel() == ConsolePanel("right", 640)


def test_layout_without_a_console_panel_fills_the_clip_with_the_gui() -> None:
    assert clip_layout(GUI_SIZE, None) == plain_layout(GUI_SIZE)
    assert plain_layout(GUI_SIZE) == ClipLayout(640, 480, Rect(0, 0, 640, 480))


def test_default_console_panel_keeps_its_text_capacity() -> None:
    assert (text_columns(640, 1), text_rows(720, 1)) == (55, 36)


# R-REC-16
@pytest.mark.parametrize(
    ("position", "size", "message"),
    [
        ("left", 641, "must be even"),
        ("top", 201, "must be even"),
        ("right", 0, "positive even"),
        ("right", -2, "positive even"),
        ("right", True, "positive even"),
        ("right", "640", "positive even"),
        ("right", 16386, "at most 16384"),
        pytest.param("top", 10**4400, "at most 16384", id="unformattable"),
        ("left", 310, "at least 312"),
        ("right", 2, "at least 312"),
        ("top", 116, "at least 118"),
        ("bottom", 2, "at least 118"),
        ("middle", 640, "must be one of"),
    ],
)
def test_console_panel_rejects_invalid_values(
    position: ConsolePosition, size: int, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        ConsolePanel(position, size)


# R-REC-16
@pytest.mark.parametrize(
    ("position", "size"), [("left", 312), ("right", 312), ("top", 118), ("bottom", 118)]
)
def test_smallest_console_panel_has_the_minimum_text_capacity(
    position: ConsolePosition, size: int
) -> None:
    console_panel = console_panel_layout((312, 118), position, size).console_panel
    assert console_panel is not None
    assert text_columns(console_panel.width, 1) == 20
    assert text_rows(console_panel.height, 1) == 3
    # The minimums are the smallest sizes that hold that much text.
    assert text_columns(console_panel.width - 1, 1) == 19
    assert text_rows(console_panel.height - 1, 1) == 2


# R-REC-16
@pytest.mark.parametrize(
    ("display", "position", "size", "named"),
    [
        ((1280, 116), "right", 640, ["1280x116", "118", "taller", "top or bottom"]),
        ((1280, 100), "left", 640, ["1280x100", "118", "taller", "top or bottom"]),
        ((310, 480), "top", 200, ["310x480", "312", "wider", "left or right"]),
        ((240, 240), "bottom", 200, ["240x240", "312", "wider", "left or right"]),
    ],
)
def test_layout_names_the_display_when_the_following_dimension_is_too_small(
    display: tuple[int, int],
    position: ConsolePosition,
    size: int,
    named: list[str],
) -> None:
    error = clip_layout(display, ConsolePanel(position, size))
    assert isinstance(error, str)
    assert all(text in error for text in named), error


# R-REC-16
@pytest.mark.parametrize("position", CONSOLE_POSITIONS)
def test_layout_keeps_the_clip_within_the_encoder_limit(
    position: ConsolePosition,
) -> None:
    fitting = MAX_CLIP_DIMENSION - 640
    assert isinstance(
        clip_layout((640, 640), ConsolePanel(position, fitting)), ClipLayout
    )
    error = clip_layout((640, 640), ConsolePanel(position, fitting + 2))
    assert isinstance(error, str)
    assert str(MAX_CLIP_DIMENSION) in error
    assert "--console-size" in error


# R-REC-16
@pytest.mark.parametrize(
    ("display", "position", "fitting"),
    [
        ((16384, 8192), "top", 7936),
        ((16384, 8192), "bottom", 7936),
        ((8192, 16384), "left", 7936),
        ((8192, 16384), "right", 7936),
    ],
)
def test_layout_keeps_the_clip_within_the_frame_size_limit(
    display: tuple[int, int], position: ConsolePosition, fitting: int
) -> None:
    assert isinstance(clip_layout(display, ConsolePanel(position, fitting)), ClipLayout)
    error = clip_layout(display, ConsolePanel(position, fitting + 2))
    assert isinstance(error, str)
    assert "frame size limit" in error
    assert "--console-size" in error


# R-REC-16
@pytest.mark.parametrize(
    ("width", "height", "encodes"),
    [
        (16384, 16128, True),
        (16384, 16130, False),
        (16258, 16254, True),
        (16256, 16256, False),
    ],
)
def test_frame_size_limit_matches_ffmpeg(
    tmp_path: Path, width: int, height: int, encodes: bool
) -> None:
    assert ((width + 128) * (height + 128) < MAX_FRAME_CELLS) is encodes
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:r=30",
            "-vf",
            f"pad={width}:{height}:0:0",
            "-frames:v",
            "1",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            str(tmp_path / "frame.mp4"),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert (result.returncode == 0) is encodes, result.stderr


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        (
            {"position": "top", "size": 200, "cell_scale": 1.0},
            ConsolePanel("top", 200),
        ),
        (
            {"position": "left", "size": 640, "cell_scale": 1.5},
            ConsolePanel("left", 640, 1.5),
        ),
    ],
)
def test_request_value_round_trips(raw: object, expected: ConsolePanel | None) -> None:
    assert ConsolePanel.parse(raw) == expected
    if expected is not None:
        assert expected.parameters() == raw


@pytest.mark.parametrize(
    "raw",
    [
        True,
        "right",
        {"position": "left"},
        {"position": "left", "size": 640},
        {"position": "left", "size": 640, "cell_scale": 1, "extra": 1},
        {"position": "left", "size": 16386, "cell_scale": 1},
        pytest.param(
            {"position": "left", "size": 10**4400, "cell_scale": 1}, id="unformattable"
        ),
        pytest.param(
            {"position": "left", "size": 640, "cell_scale": 10**400}, id="huge-scale"
        ),
    ],
)
def test_request_value_rejects_other_shapes(raw: object) -> None:
    with pytest.raises(ValueError, match="console"):
        ConsolePanel.parse(raw)


PLACEMENTS: list[tuple[ConsolePosition, int]] = [
    ("right", 640),
    ("right", 392),
    ("left", 640),
    ("left", 392),
    ("top", 640),
    ("top", 200),
    ("bottom", 640),
    ("bottom", 200),
]


# R-REC-12, R-REC-13, R-REC-14
@pytest.mark.parametrize(("position", "pixels"), PLACEMENTS)
def test_console_panel_extends_the_clip_around_an_unchanged_gui(
    tmp_path: Path, position: ConsolePosition, pixels: int
) -> None:
    plain = tmp_path / "plain.mp4"
    source_video(plain, GUI_SIZE)
    original = frame(plain, GUI_SIZE)
    layout = console_panel_layout(GUI_SIZE, position, pixels)
    assert layout.console_panel is not None
    clip_frame = render(tmp_path, "console_panel", layout)
    assert difference(crop(clip_frame, layout.gui), original) <= TOLERANCE
    console_panel = crop(clip_frame, layout.console_panel)
    background = Image.new("RGB", console_panel.size, CONSOLE_PANEL_COLOUR)
    title = ink_box(console_panel, background)
    assert title is not None
    # Only the title is drawn, at the console panel's own top left.
    assert 14 <= title[0] <= 20 and 14 <= title[1] <= 24
    assert title[3] <= 44


# R-REC-15
@pytest.mark.parametrize(("position", "pixels"), PLACEMENTS)
def test_caption_stays_centred_on_the_gui(
    tmp_path: Path, position: ConsolePosition, pixels: int
) -> None:
    layout = console_panel_layout(GUI_SIZE, position, pixels)
    assert layout.console_panel is not None
    clip_frame = render(
        tmp_path,
        "captioned",
        layout,
        captions=CaptionOptions(key="all"),
        caption="centred",
    )
    bare = render(tmp_path, "bare", layout)
    box = ink_box(crop(clip_frame, layout.gui), crop(bare, layout.gui))
    assert box is not None
    assert (box[0] + box[2]) / 2 == pytest.approx(GUI_SIZE[0] / 2, abs=3)
    # The caption sits at the bottom of the GUI, not of the extended clip.
    assert GUI_SIZE[1] - 60 <= box[3] <= GUI_SIZE[1]
    assert (
        difference(
            crop(clip_frame, layout.console_panel), crop(bare, layout.console_panel)
        )
        <= TOLERANCE
    )


# R-REC-15
@pytest.mark.parametrize("position", ["top", "bottom"])
def test_console_panel_height_does_not_resize_a_caption(
    tmp_path: Path, position: ConsolePosition
) -> None:
    layout = console_panel_layout(GUI_SIZE, position, 640)
    plain = plain_layout(GUI_SIZE)
    clip_frame = render(
        tmp_path,
        "console_panel",
        layout,
        captions=CaptionOptions(key="all"),
        caption="same size",
    )
    bare = render(tmp_path, "bare", layout)
    alone = render(
        tmp_path,
        "alone",
        plain,
        captions=CaptionOptions(key="all"),
        caption="same size",
    )
    reference = render(tmp_path, "reference", plain)
    box = ink_box(crop(clip_frame, layout.gui), crop(bare, layout.gui))
    expected = ink_box(alone, reference)
    assert box is not None and expected is not None
    assert box[2] - box[0] == pytest.approx(expected[2] - expected[0], abs=2)
    assert box[3] - box[1] == pytest.approx(expected[3] - expected[1], abs=2)


# R-REC-15
@pytest.mark.parametrize(
    ("position", "pixels"),
    [("left", 640), ("right", 640), ("top", 200), ("bottom", 200)],
)
def test_wide_caption_never_reaches_the_console_panel(
    tmp_path: Path, position: ConsolePosition, pixels: int
) -> None:
    display = (400, 1000)
    layout = console_panel_layout(display, position, pixels)
    assert layout.console_panel is not None
    clip_frame = render(
        tmp_path,
        "captioned",
        layout,
        display=display,
        captions=CaptionOptions(key="all"),
        caption="W" * 70,
    )
    bare = render(tmp_path, "bare", layout, display=display)
    box = ink_box(crop(clip_frame, layout.gui), crop(bare, layout.gui))
    assert box is not None
    # The caption is wider than the GUI, so the clip decides where it stops.
    assert box[0] == 0 and box[2] == display[0]
    assert (
        difference(
            crop(clip_frame, layout.console_panel), crop(bare, layout.console_panel)
        )
        <= TOLERANCE
    )


# R-REC-14, R-REC-15
@pytest.mark.parametrize(
    ("position", "captions"),
    [
        ("left", CaptionOptions()),
        ("right", CaptionOptions(key="all")),
        ("top", CaptionOptions(pointer="all")),
        ("bottom", CaptionOptions(pointer="modifiers", key="all")),
    ],
)
def test_every_caption_mode_keeps_the_console_panel_and_gui(
    tmp_path: Path, position: ConsolePosition, captions: CaptionOptions
) -> None:
    (tmp_path / "console.jsonl").write_text(
        json.dumps({"time": 10.1, "text": "console panel output\n"}) + "\n"
    )
    layout = console_panel_layout(GUI_SIZE, position, 400)
    assert layout.console_panel is not None
    clip_frame = render(tmp_path, "mode", layout, captions=captions, caption="typed")
    bare = render(tmp_path, "bare", layout)
    shown = ink_box(crop(clip_frame, layout.gui), crop(bare, layout.gui)) is not None
    assert shown is (captions.key == "all")
    assert (
        difference(
            crop(clip_frame, layout.console_panel), crop(bare, layout.console_panel)
        )
        <= TOLERANCE
    )
    console_panel = crop(clip_frame, layout.console_panel)
    output = ink_box(
        console_panel, Image.new("RGB", console_panel.size, CONSOLE_PANEL_COLOUR)
    )
    assert output is not None and output[3] > 48


def test_text_wraps_to_the_console_panel_and_keeps_the_newest_rows(
    tmp_path: Path,
) -> None:
    log = tmp_path / "console.jsonl"
    log.write_text(json.dumps({"time": 10.1, "text": "x" * 100 + "\nlast\n"}) + "\n")
    console_panel = Rect(0, 0, 312, 118)
    frames = list(
        console_frames(
            log, origin=10, stopped=12, console_panel=console_panel, cell_scale=1
        )
    )
    lines = frames[-1].text.split("\n")
    assert len(lines) == 3
    assert [line.split(" | ")[1] for line in lines] == ["x" * 20, "x" * 20, "last"]


@pytest.mark.parametrize(("height", "rows"), [(118, 3), (136, 4), (200, 7)])
@pytest.mark.parametrize("position", ["top", "bottom"])
def test_short_console_panel_draws_only_the_rows_that_fit(
    tmp_path: Path, position: ConsolePosition, height: int, rows: int
) -> None:
    (tmp_path / "console.jsonl").write_text(
        "".join(
            json.dumps({"time": 10.1, "text": f"row {index}\n"}) + "\n"
            for index in range(10)
        )
    )
    layout = console_panel_layout(GUI_SIZE, position, height)
    assert layout.console_panel is not None
    clip_frame = render(tmp_path, "rows", layout)
    console_panel = crop(clip_frame, layout.console_panel)
    background = Image.new("RGB", console_panel.size, CONSOLE_PANEL_COLOUR)
    mask = ImageChops.difference(console_panel, background).convert("L")
    inked = [
        max(mask.crop((0, y, mask.width, y + 1)).tobytes()) > TOLERANCE
        for y in range(44, mask.height)
    ]
    bands = sum(1 for above, row in zip([False, *inked], inked) if row and not above)
    assert bands == rows


@pytest.mark.parametrize(
    ("first", "second", "pixels"), [("top", "bottom", 200), ("left", "right", 400)]
)
def test_console_panel_text_does_not_depend_on_the_edge(
    tmp_path: Path, first: ConsolePosition, second: ConsolePosition, pixels: int
) -> None:
    (tmp_path / "console.jsonl").write_text(
        json.dumps({"time": 10.1, "text": "M" * 100 + "\n"}) + "\n"
    )
    console_panels: list[Image.Image] = []
    for position in (first, second):
        layout = console_panel_layout(GUI_SIZE, position, pixels)
        assert layout.console_panel is not None
        console_panels.append(
            crop(render(tmp_path, position, layout), layout.console_panel)
        )
    assert difference(*console_panels) <= TOLERANCE
    background = Image.new("RGB", console_panels[0].size, CONSOLE_PANEL_COLOUR)
    box = ink_box(console_panels[0], background)
    assert box is not None
    # Wrapping keeps text inside the console panel instead of running into its clip.
    assert box[2] < console_panels[0].width - 16


def ink_rows(console_panel: Image.Image) -> list[tuple[int, int, int]]:
    """Each band of inked rows below the title, with its rightmost inked column."""
    mask = ImageChops.subtract(
        ImageChops.difference(
            console_panel, Image.new("RGB", console_panel.size, CONSOLE_PANEL_COLOUR)
        ).convert("L"),
        Image.new("L", console_panel.size, TOLERANCE),
    )
    bands: list[tuple[int, int, int]] = []
    start = None
    for y in range(44, mask.height + 1):
        inked = y < mask.height and mask.crop((0, y, mask.width, y + 1)).getbbox()
        if inked and start is None:
            start = y
        elif not inked and start is not None:
            box = mask.crop((0, start, mask.width, y)).getbbox()
            assert box is not None
            bands.append((start, y, box[2]))
            start = None
    return bands


# R-REC-24
PRINTABLE_ASCII = "".join(map(chr, range(0x21, 0x7F)))


# CJK and emoji go beyond R-REC-24's ASCII, but fit their two cells too.
@pytest.mark.parametrize(
    ("display", "position", "pixels", "fill"),
    [
        # ASCII exercises both sizes at every edge; blocks check full capacity.
        *(
            (display, position, pixels, fill)
            for display, position, pixels in [
                *(((640, 118), edge, 312) for edge in ("left", "right")),
                *(((312, 480), edge, 118) for edge in ("top", "bottom")),
            ]
            for fill in (PRINTABLE_ASCII, "█")
        ),
        *((GUI_SIZE, edge, 640, PRINTABLE_ASCII) for edge in CONSOLE_POSITIONS),
        ((640, 118), "left", 312, "你😀"),
        (GUI_SIZE, "bottom", 640, "你😀"),
    ],
)
def test_filled_console_panel_text_stays_inside_the_console_panel(
    tmp_path: Path,
    display: tuple[int, int],
    position: ConsolePosition,
    pixels: int,
    fill: str,
) -> None:
    layout = console_panel_layout(display, position, pixels)
    assert layout.console_panel is not None
    columns = text_columns(layout.console_panel.width, 1)
    rows = text_rows(layout.console_panel.height, 1)
    # Lines three console panels long wrap. Output from long before the clip has the
    # widest timestamps.
    (tmp_path / "console.jsonl").write_text(
        json.dumps({"time": -100000.0, "text": f"{fill * columns * 3}\n" * rows}) + "\n"
    )
    console_panel = crop(
        render(tmp_path, "filled", layout, display=display), layout.console_panel
    )
    background = Image.new("RGB", console_panel.size, CONSOLE_PANEL_COLOUR)
    text = ink_box(
        console_panel.crop((0, 44, *console_panel.size)),
        background.crop((0, 44, *console_panel.size)),
    )
    assert text is not None
    left, top, right, bottom = text[0], text[1] + 44, text[2], text[3] + 44
    assert left >= 16 and right <= console_panel.width - 16
    # Blocks ink a little past their 18-pixel line, into the bottom padding.
    assert bottom <= console_panel.height - 8
    if fill == "█":
        # Blocks fill their cells, so they show every row and leave less than a
        # spare cell or row.
        assert round((bottom - top) / 18) == rows
        assert right > console_panel.width - 16 - 10
        assert bottom > console_panel.height - 16 - 18


def even(pixels: int) -> int:
    return pixels + pixels % 2


# R-REC-25
# Thai rows are 20 pixels tall; Tamil letters are about 1.3 cells wide, and ஔ 3.2.
@pytest.mark.parametrize(
    ("position", "size", "fill", "scale"),
    [
        (position, size, fill, scale)
        for fill, scale, edges in [
            ("ก", 1.1, ("left", "top")),
            ("தமிழ்", 1.5, ("right", "bottom")),
            ("ஔ", 3.5, ("left", "bottom")),
        ]
        for position in edges
        for size in ("minimum", "default")
    ],
)
def test_cell_scale_keeps_larger_scripts_inside_the_console_panel(
    tmp_path: Path, position: ConsolePosition, size: str, fill: str, scale: float
) -> None:
    beside = position in ("left", "right")
    if size == "default":
        display, pixels = (1280, 720), 640
        if beside and pixels < min_console_panel_width(scale):
            with pytest.raises(ValueError, match=f"--console-cell-scale {scale}"):
                ConsolePanel(position, pixels, scale)
            return
    elif beside:
        display = (640, even(min_console_panel_height(scale)))
        pixels = even(min_console_panel_width(scale))
    else:
        display = (even(min_console_panel_width(scale)), 480)
        pixels = even(min_console_panel_height(scale))
    layout = clip_layout(display, ConsolePanel(position, pixels, scale))
    assert isinstance(layout, ClipLayout) and layout.console_panel is not None
    columns = text_columns(layout.console_panel.width, scale)
    rows = text_rows(layout.console_panel.height, scale)
    (tmp_path / "console.jsonl").write_text(
        json.dumps({"time": 10.1, "text": f"{fill * columns * 3}\n" * rows}) + "\n"
    )
    console_panel = crop(
        render(tmp_path, "scaled", layout, display=display), layout.console_panel
    )
    bands = ink_rows(console_panel)
    # Every row shows, and no ink reaches the console panel's clipped edges.
    assert len(bands) == rows
    assert bands[-1][1] < console_panel.height
    assert max(right for _, _, right in bands) < console_panel.width


# R-REC-25
def test_cell_scale_shrinks_capacity_and_minimums() -> None:
    assert (text_columns(640, 1.1), text_rows(720, 1.1)) == (49, 33)
    assert (min_console_panel_width(1), min_console_panel_height(1)) == (312, 118)
    assert (min_console_panel_width(1.1), min_console_panel_height(1.1)) == (340, 124)
    for scale in (1, 1.1, 1.25, 2.5, 3.7):
        width, height = min_console_panel_width(scale), min_console_panel_height(scale)
        assert text_columns(width, scale) == 20 > text_columns(width - 1, scale)
        assert text_rows(height, scale) == 3 > text_rows(height - 1, scale)


# R-REC-16, R-REC-25
@pytest.mark.parametrize(
    ("position", "size", "scale", "message"),
    [
        (
            "left",
            338,
            1.1,
            "at --console-cell-scale 1.1; a left console panel needs at least 340",
        ),
        (
            "top",
            122,
            1.1,
            "at --console-cell-scale 1.1; a top console panel needs at least 124",
        ),
        ("right", 640, 0.9, "from 1 to 58"),
        ("right", 640, 0, "from 1 to 58"),
        ("right", 640, float("nan"), "from 1 to 58"),
        ("right", 640, float("inf"), "from 1 to 58"),
        ("right", 640, 58.1, "from 1 to 58"),
        pytest.param("right", 640, 10**400, "from 1 to 58", id="huge"),
        ("right", 640, True, "from 1 to 58"),
        ("right", 640, "1.1", "from 1 to 58"),
    ],
)
def test_console_panel_rejects_a_scale_without_room(
    position: ConsolePosition, size: int, scale: float, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        ConsolePanel(position, size, scale)


# R-REC-16, R-REC-25
def test_layout_names_the_scale_when_the_display_is_too_small() -> None:
    message = clip_layout((1280, 122), ConsolePanel("right", 640, 1.1))
    assert isinstance(message, str)
    assert "at least 124 pixels tall" in message
    assert "--console-cell-scale 1.1" in message
    # 121 pixels hold three rows at 1.05, but clips need an even display.
    message = clip_layout((1280, 120), ConsolePanel("right", 640, 1.05))
    assert isinstance(message, str) and "at least 122 pixels tall" in message
    default = clip_layout((1280, 116), ConsolePanel("right", 640))
    assert isinstance(default, str) and "cell-scale" not in default


# R-REC-24
def test_braces_and_backslashes_draw_as_one_cell(tmp_path: Path) -> None:
    # A backslash before N, n or h, or a brace, would otherwise act as ASS syntax.
    # Lines can end with a backslash, or repeat one before a command letter.
    lines = ["M" * 26, r"{\pos(0,0)}\N\n\h\{x\}{}\\", r"\\N\\n\\h".rjust(26, "M")]
    (tmp_path / "console.jsonl").write_text(
        "".join(
            json.dumps({"time": 10.1, "text": f"{line}\n"}) + "\n" for line in lines
        )
    )
    layout = console_panel_layout(GUI_SIZE, "right", 640)
    assert layout.console_panel is not None
    bands = ink_rows(crop(render(tmp_path, "literal", layout), layout.console_panel))
    assert len(bands) == len(lines)
    rights = [right for _, _, right in bands]
    assert max(rights) - min(rights) <= 1


def test_timestamps_of_any_width_keep_the_separator_aligned(tmp_path: Path) -> None:
    # Clip-relative times -100.5, -10.5, -9.5 and 0.5 print 7, 6, 5 and 4 characters.
    (tmp_path / "console.jsonl").write_text(
        "".join(
            json.dumps({"time": 10 + offset, "text": "M\n"}) + "\n"
            for offset in (-100.5, -10.5, -9.5, 0.5)
        )
    )
    layout = console_panel_layout(GUI_SIZE, "right", 640)
    assert layout.console_panel is not None
    bands = ink_rows(crop(render(tmp_path, "aligned", layout), layout.console_panel))
    assert len(bands) == 4
    assert max(r for _, _, r in bands) - min(r for _, _, r in bands) <= 1
