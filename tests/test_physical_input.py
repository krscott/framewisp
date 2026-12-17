"""Thresholds use the specified values, not the module's constants."""

import struct
from dataclasses import fields

import pytest

from framewisp.physical_input import (
    Axis,
    Device,
    DeviceAdded,
    DeviceRemoved,
    InputSample,
    Moved,
    PhysicalInputTracker,
    Pressable,
    Pressed,
    Released,
    ScreenResized,
    TouchMoved,
)
from framewisp.xorg_physical_input import (
    decode_device_state,
    decode_hierarchy,
    decode_raw_event,
)

MOUSE = Device(injected=False, x=Axis(), y=Axis(), scroll=frozenset({2, 3}))
# A 1000-unit tablet on a 2000x1000 screen: 1 unit is 2 px across, 1 px down.
TABLET = Device(injected=False, x=Axis(1000), y=Axis(1000))
XTEST = Device(injected=True, x=Axis(), y=Axis())
KEYBOARD = Device(injected=False)


@pytest.fixture
def tracker() -> PhysicalInputTracker:
    tracker = PhysicalInputTracker(2000, 1000)
    for device_id, device in enumerate((MOUSE, TABLET, XTEST, KEYBOARD), 1):
        tracker.apply(DeviceAdded(device_id, device))
    return tracker


def test_keys_buttons_and_touches_count_at_once_and_hold(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-9
    for device_id, pressable in (
        (4, Pressable.KEY),
        (1, Pressable.BUTTON),
        (2, Pressable.TOUCH),
    ):
        assert tracker.apply(Pressed(device_id, pressable, 9))
        assert tracker.held
        assert tracker.apply(Released(device_id, pressable, 9))
        assert not tracker.held


def test_hold_lasts_until_everything_is_released(
    tracker: PhysicalInputTracker,
) -> None:
    tracker.apply(Pressed(4, Pressable.KEY, 50))
    tracker.apply(Pressed(4, Pressable.KEY, 38))
    tracker.apply(Pressed(4, Pressable.KEY, 38))
    tracker.apply(Released(4, Pressable.KEY, 38))
    assert tracker.held
    # A release whose press was never seen is still input.
    assert tracker.apply(Released(1, Pressable.BUTTON, 3))
    assert tracker.held
    tracker.apply(Released(4, Pressable.KEY, 50))
    assert not tracker.held


def test_input_held_before_observing_holds_until_released() -> None:
    # R-TAKEOVER-9
    tracker = PhysicalInputTracker(2000, 1000)
    held = frozenset({(Pressable.KEY, 37), (Pressable.BUTTON, 1)})
    tracker.apply(DeviceAdded(4, KEYBOARD, held))
    assert tracker.held
    tracker.apply(Released(4, Pressable.KEY, 37))
    assert tracker.held
    tracker.apply(Released(4, Pressable.BUTTON, 1))
    assert not tracker.held


def test_touch_that_began_before_observing_holds_once_it_moves(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-9
    assert tracker.apply(TouchMoved(2, 7))
    assert tracker.held
    tracker.apply(Released(2, Pressable.TOUCH, 7))
    assert not tracker.held


def test_injected_input_never_counts(tracker: PhysicalInputTracker) -> None:
    # R-TAKEOVER-9
    assert not tracker.apply(Pressed(3, Pressable.KEY, 38))
    assert not tracker.apply(Pressed(3, Pressable.BUTTON, 1))
    assert not tracker.apply(Moved(3, 0, {0: 500.0, 1: 500.0}))
    assert not tracker.apply(Moved(3, 0, {2: 1.0}))
    assert not tracker.held
    assert not tracker.apply(Released(3, Pressable.KEY, 38))
    tracker.apply(DeviceAdded(5, XTEST, frozenset({(Pressable.KEY, 38)})))
    assert not tracker.held


def test_scrolling_counts_at_once(tracker: PhysicalInputTracker) -> None:
    # R-TAKEOVER-9
    assert tracker.apply(Moved(1, 1000, {2: 0.1}))
    assert tracker.apply(Moved(1, 2000, {0: 0.1, 3: -0.1}))


def test_motion_counts_after_5_pixels_within_250_ms(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-9
    assert not tracker.apply(Moved(1, 1000, {0: 3.0}))
    assert not tracker.apply(Moved(1, 1100, {1: 3.9}))
    assert tracker.apply(Moved(1, 1250, {1: 0.1}))
    # The count starts again after motion that counted.
    assert not tracker.apply(Moved(1, 1260, {0: 4.9}))
    assert tracker.apply(Moved(1, 1270, {0: 0.1}))


def test_motion_spread_over_more_than_250_ms_is_jitter(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-9
    assert not tracker.apply(Moved(1, 1000, {0: 4.0}))
    assert not tracker.apply(Moved(1, 1251, {0: 4.0}))
    # Back-and-forth jitter cancels out.
    for step in range(20):
        assert not tracker.apply(Moved(1, 2000 + 10 * step, {0: (-1) ** step * 3.0}))


def test_motion_window_survives_the_clock_wrapping_around(
    tracker: PhysicalInputTracker,
) -> None:
    assert not tracker.apply(Moved(1, 2**32 - 100, {0: 3.0}))
    assert tracker.apply(Moved(1, 100, {0: 2.0}))
    assert not tracker.apply(Moved(1, 2**32 - 100, {0: 3.0}))
    assert not tracker.apply(Moved(1, 200, {0: 2.0}))


def test_motion_on_each_device_counts_separately(
    tracker: PhysicalInputTracker,
) -> None:
    tracker.apply(DeviceAdded(6, MOUSE))
    assert not tracker.apply(Moved(1, 1000, {0: 3.0}))
    assert not tracker.apply(Moved(6, 1000, {0: 3.0}))


def test_absolute_motion_is_scaled_to_the_screen(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-9
    # The first position after observing starts is only a reference.
    assert not tracker.apply(Moved(2, 1000, {0: 500.0, 1: 500.0}))
    assert not tracker.apply(Moved(2, 1100, {0: 502.4}))
    assert tracker.apply(Moved(2, 1200, {0: 502.5}))
    assert not tracker.apply(Moved(2, 1500, {1: 504.9}))
    assert tracker.apply(Moved(2, 1600, {1: 505.0}))
    tracker.apply(ScreenResized(4000, 1000))
    assert tracker.apply(Moved(2, 2000, {0: 503.75}))


def test_scrolling_still_tracks_position(tracker: PhysicalInputTracker) -> None:
    pen = Device(injected=False, x=Axis(1000), y=Axis(1000), scroll=frozenset({2}))
    tracker.apply(DeviceAdded(5, pen))
    assert not tracker.apply(Moved(5, 1000, {0: 100.0}))
    assert tracker.apply(Moved(5, 1100, {0: 500.0, 2: 1.0}))
    assert not tracker.apply(Moved(5, 9000, {0: 500.1}))


def test_other_axes_do_not_start_a_motion_window(
    tracker: PhysicalInputTracker,
) -> None:
    # Pressure at 1000 must not end the window before the motion at 1260.
    assert not tracker.apply(Moved(1, 1000, {4: 0.5}))
    assert not tracker.apply(Moved(1, 1240, {0: 4.9}))
    assert tracker.apply(Moved(1, 1260, {0: 4.9}))


def test_unknown_devices_count_as_physical() -> None:
    tracker = PhysicalInputTracker(2000, 1000)
    assert tracker.apply(Moved(9, 1000, {0: 0.5}))
    assert tracker.apply(Pressed(9, Pressable.KEY, 38))
    assert tracker.held


def test_adding_or_removing_a_device_replaces_its_held_input(
    tracker: PhysicalInputTracker,
) -> None:
    tracker.apply(Pressed(4, Pressable.KEY, 38))
    tracker.apply(DeviceAdded(4, KEYBOARD, frozenset({(Pressable.KEY, 50)})))
    tracker.apply(Released(4, Pressable.KEY, 38))
    assert tracker.held
    # A device that becomes injected drops what it held.
    tracker.apply(DeviceAdded(4, XTEST))
    assert not tracker.held
    tracker.apply(DeviceAdded(4, KEYBOARD, frozenset({(Pressable.KEY, 50)})))
    assert not tracker.apply(DeviceRemoved(4))
    assert not tracker.held


def test_samples_and_events_never_show_keys_or_positions(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-11
    tracker.apply(Pressed(4, Pressable.KEY, 38))
    tracker.apply(Moved(2, 1000, {0: 777.0, 1: 778.0}))
    shown = " ".join(
        map(
            repr,
            [
                tracker,
                Pressed(4, Pressable.KEY, 38),
                Released(4, Pressable.KEY, 38),
                TouchMoved(2, 38),
                Moved(2, 1000, {0: 777.0}),
                DeviceAdded(4, KEYBOARD, frozenset({(Pressable.KEY, 38)})),
                InputSample(1.0, True, True),
            ],
        )
    )
    assert "38" not in shown and "777" not in shown
    assert [f.name for f in fields(InputSample)] == ["now", "active", "held"]


def raw_event(
    evtype: int,
    device: int,
    source: int,
    detail: int,
    values: dict[int, float],
    time: int = 0,
) -> bytes:
    mask = bytearray(4)
    for number in values:
        mask[number // 8] |= 1 << number % 8
    body = struct.pack("=HIIHHI4x", device, time, detail, source, 1, 0) + bytes(mask)
    for value in values.values():
        integral = int(value // 1)
        body += struct.pack("=iI", integral, int((value - integral) * 2**32))
    # Unaccelerated values follow and are ignored.
    return body + b"\xff" * 8 * len(values)


def test_raw_events_decode_from_their_slave_device() -> None:
    assert decode_raw_event(13, raw_event(13, 7, 7, 38, {})) == Pressed(
        7, Pressable.KEY, 38
    )
    assert decode_raw_event(16, raw_event(16, 6, 6, 3, {})) == Released(
        6, Pressable.BUTTON, 3
    )
    assert decode_raw_event(22, raw_event(22, 8, 8, 4, {})) == Pressed(
        8, Pressable.TOUCH, 4
    )
    assert decode_raw_event(23, raw_event(23, 8, 8, 4, {})) == TouchMoved(8, 4)
    motion = raw_event(17, 6, 6, 0, {0: -1.5, 3: 2.25}, time=2**32 - 1)
    assert decode_raw_event(17, motion) == Moved(6, 2**32 - 1, {0: -1.5, 3: 2.25})
    # The master's copy of the same event.
    assert decode_raw_event(13, raw_event(13, 3, 7, 38, {})) is None


def test_hierarchy_and_device_state_decode() -> None:
    hierarchy = struct.pack("=HIIH10x", 0, 0, 0, 2)
    hierarchy += struct.pack("=HHBBHI", 12, 2, 3, 1, 0, 4)
    hierarchy += struct.pack("=HHBBHI", 13, 3, 4, 0, 0, 8)
    assert decode_hierarchy(hierarchy) == [(12, 4, True), (13, 8, False)]
    keys = bytearray(32)
    keys[38 // 8] |= 1 << 38 % 8
    buttons = bytearray(32)
    buttons[0] |= 1 << 3
    state = struct.pack("=BBBx", 0, 36, 248) + keys
    state += struct.pack("=BBBB", 2, 12, 2, 0) + bytes(8)
    state += struct.pack("=BBBx", 1, 36, 10) + buttons
    assert decode_device_state(state, 3) == {
        (Pressable.KEY, 38),
        (Pressable.BUTTON, 3),
    }
