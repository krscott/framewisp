"""Validation shared by individual and batched headless inputs."""

import math
from dataclasses import dataclass
from typing import cast

from framewisp.keys import (
    CLICK_BUTTONS,
    DEFAULT_KEY_HOLD,
    DEFAULT_MODIFIER_LEAD,
    MODIFIERS,
    SCROLL_BUTTONS,
    parse_chord,
    physical_keys,
)
from framewisp.pointer import DEFAULT_MOVE_DURATION

ACTION_FIELDS = {
    "move": ("x", "y", "move_duration"),
    "click": (
        "x",
        "y",
        "button",
        "count",
        "modifier",
        "modifier_lead",
        "move_duration",
    ),
    "drag": (
        "x1",
        "y1",
        "x2",
        "y2",
        "duration",
        "button",
        "modifier",
        "modifier_lead",
        "move_duration",
    ),
    "scroll": ("x", "y", "direction", "ticks", "move_duration"),
    "type": ("text", "interval"),
    "key": ("chord", "hold", "modifier_lead"),
}


@dataclass(frozen=True)
class InputAction:
    action: str
    parameters: dict[str, object]

    @property
    def modifiers(self) -> list[str]:
        """Return the modifiers held around this action, in press order."""
        if self.action == "key":
            chord = physical_keys(cast(str, self.parameters["chord"]))
            assert chord is not None
            return chord[0]
        return cast(list[str], self.parameters.get("modifier", []))

    @staticmethod
    def parse(action: object, raw: object) -> "InputAction":
        if not isinstance(raw, dict) or not isinstance(action, str):
            raise ValueError("Input requires an action and parameters object.")
        supplied = cast(dict[str, object], raw)
        p = supplied
        if action in {"move", "click", "drag", "scroll"}:
            p = {"move_duration": DEFAULT_MOVE_DURATION} | p
        if action in {"click", "drag", "key"}:
            p = {"modifier_lead": DEFAULT_MODIFIER_LEAD} | p
        if action == "key":
            p = {"hold": DEFAULT_KEY_HOLD} | p
        if action not in ACTION_FIELDS or any(
            name not in p for name in ACTION_FIELDS[action]
        ):
            raise ValueError("Unsupported or incomplete input action.")
        p = {name: p[name] for name in ACTION_FIELDS[action]}
        for name, value in p.items():
            if name in {"x", "y", "x1", "y1", "x2", "y2", "count", "ticks"}:
                if type(value) is not int:
                    raise ValueError(f"{name} must be an integer.")
                if (
                    name in {"x", "y", "x1", "y1", "x2", "y2"}
                    and not 0 <= value <= 65535
                ):
                    raise ValueError("Coordinates must be between 0 and 65535.")
            elif name in {
                "duration",
                "hold",
                "interval",
                "modifier_lead",
                "move_duration",
            }:
                if (
                    type(value) not in {int, float}
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    or value < 0
                ):
                    raise ValueError(f"{name} must be finite and nonnegative.")
                if name in {"hold", "modifier_lead", "move_duration"} and value > 300:
                    raise ValueError(f"{name} must not exceed 300 seconds.")
            elif name == "modifier":
                if not isinstance(value, list):
                    raise ValueError("modifier must be a list.")
                values = cast(list[object], value)
                if any(
                    not isinstance(item, str) or item not in MODIFIERS
                    for item in values
                ) or len(set(cast(list[str], values))) != len(values):
                    raise ValueError("Invalid or duplicate modifier.")
            elif not isinstance(value, str):
                raise ValueError(f"{name} must be a string.")
        if "button" in p and p["button"] not in CLICK_BUTTONS:
            raise ValueError("Unsupported button.")
        if "count" in p and p["count"] not in (1, 2):
            raise ValueError("Click count must be 1 or 2.")
        if "ticks" in p and cast(int, p["ticks"]) < 1:
            raise ValueError("Scroll ticks must be positive.")
        if "direction" in p and p["direction"] not in SCROLL_BUTTONS:
            raise ValueError("Unsupported scroll direction.")
        if action == "type" and not all(c.isprintable() for c in cast(str, p["text"])):
            raise ValueError("type supports printable characters only.")
        if action == "key" and parse_chord(cast(str, p["chord"])) is None:
            raise ValueError("Unsupported key combination.")
        if action == "drag" and not math.isfinite(cast(float, p["duration"]) * 60):
            raise ValueError("Drag duration is too large.")
        if action == "type":
            interval = cast(float, p["interval"])
            length = len(cast(str, p["text"]))
            if not math.isfinite(interval * 1000) or not math.isfinite(
                15 + max(0, length - 1) * interval + length * 0.004
            ):
                raise ValueError("Typing interval or total duration is too large.")
        if "private" in supplied:
            private = supplied["private"]
            if action not in {"key", "type"} or not isinstance(private, bool):
                raise ValueError(
                    "private must be a boolean and is only for key and type."
                )
            p["private"] = private
        return InputAction(action, p)
