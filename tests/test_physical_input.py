"""Thresholds use the specified values, not the module's constants."""

import struct

import pytest

from framewisp.physical_input import (
    Axis,
    Control,
    Device,
    DeviceAdded,
    DeviceChanged,
    DeviceRemoved,
    InputSample,
    Moved,
    PhysicalInputTracker,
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

MOUSE = Device(injected=False, x=Axis(False), y=Axis(False), scroll=frozenset({2, 3}))
# A 1000-unit tablet on a 2000x1000 screen: 1 unit is 2 px across, 1 px down.
TABLET = Device(injected=False, x=Axis(True, 0, 1000), y=Axis(True, 0, 1000))
XTEST = Device(injected=True, x=Axis(False), y=Axis(False))
KEYBOARD = Device(injected=False)


@pytest.fixture
def tracker() -> PhysicalInputTracker:
    tracker = PhysicalInputTracker(2000, 1000)
    for device_id, device in enumerate((MOUSE, TABLET, XTEST, KEYBOARD), 1):
        tracker.apply(DeviceAdded(device_id, device), 0)
    return tracker


def test_keys_buttons_and_touches_count_at_once_and_hold(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-5
    for device_id, control in (
        (4, Control.KEY),
        (1, Control.BUTTON),
        (2, Control.TOUCH),
    ):
        assert tracker.apply(Pressed(device_id, control, 9), 1)
        assert tracker.held
        assert tracker.apply(Released(device_id, control, 9), 1)
        assert not tracker.held


def test_hold_lasts_until_every_control_is_released(
    tracker: PhysicalInputTracker,
) -> None:
    tracker.apply(Pressed(4, Control.KEY, 50), 1)
    tracker.apply(Pressed(4, Control.KEY, 38), 1)
    tracker.apply(Pressed(4, Control.KEY, 38), 1)
    tracker.apply(Released(4, Control.KEY, 38), 1)
    assert tracker.held
    # A release whose press was never seen is still input.
    assert tracker.apply(Released(1, Control.BUTTON, 3), 1)
    assert tracker.held
    tracker.apply(Released(4, Control.KEY, 50), 1)
    assert not tracker.held


def test_input_held_before_observation_holds_until_released() -> None:
    # R-TAKEOVER-5
    tracker = PhysicalInputTracker(2000, 1000)
    held = frozenset({(Control.KEY, 37), (Control.BUTTON, 1)})
    tracker.apply(DeviceAdded(4, KEYBOARD, held), 0)
    assert tracker.held
    tracker.apply(Released(4, Control.KEY, 37), 1)
    assert tracker.held
    tracker.apply(Released(4, Control.BUTTON, 1), 1)
    assert not tracker.held


def test_touch_that_began_before_observation_holds_once_it_moves(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-5
    assert tracker.apply(TouchMoved(2, 7), 1)
    assert tracker.held
    tracker.apply(Released(2, Control.TOUCH, 7), 2)
    assert not tracker.held


def test_injected_input_never_counts(tracker: PhysicalInputTracker) -> None:
    # R-TAKEOVER-5
    assert not tracker.apply(Pressed(3, Control.KEY, 38), 1)
    assert not tracker.apply(Pressed(3, Control.BUTTON, 1), 1)
    assert not tracker.apply(Moved(3, {0: 500.0, 1: 500.0}), 1)
    assert not tracker.apply(Moved(3, {2: 1.0}), 1)
    assert not tracker.held
    assert not tracker.apply(Released(3, Control.KEY, 38), 1)
    tracker.apply(DeviceAdded(5, XTEST, frozenset({(Control.KEY, 38)})), 1)
    assert not tracker.held


def test_scrolling_counts_at_once(tracker: PhysicalInputTracker) -> None:
    # R-TAKEOVER-5
    assert tracker.apply(Moved(1, {2: 0.1}), 1)
    assert tracker.apply(Moved(1, {0: 0.1, 3: -0.1}), 2)


def test_motion_counts_after_5_pixels_within_250_ms(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-5
    assert not tracker.apply(Moved(1, {0: 3.0}), 1.0)
    assert not tracker.apply(Moved(1, {1: 3.9}), 1.1)
    assert tracker.apply(Moved(1, {1: 0.1}), 1.25)
    # The count starts again after motion that counted.
    assert not tracker.apply(Moved(1, {0: 4.9}), 1.26)
    assert tracker.apply(Moved(1, {0: 0.1}), 1.27)


def test_motion_spread_over_more_than_250_ms_is_jitter(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-5
    assert not tracker.apply(Moved(1, {0: 4.0}), 1.0)
    assert not tracker.apply(Moved(1, {0: 4.0}), 1.26)
    # Back-and-forth jitter cancels out.
    for step in range(20):
        assert not tracker.apply(
            Moved(1, {0: 3.0 if step % 2 else -3.0}), 2 + step / 100
        )


def test_motion_on_each_device_counts_separately(
    tracker: PhysicalInputTracker,
) -> None:
    tracker.apply(DeviceAdded(6, MOUSE), 0)
    assert not tracker.apply(Moved(1, {0: 3.0}), 1)
    assert not tracker.apply(Moved(6, {0: 3.0}), 1)


def test_absolute_motion_is_scaled_to_the_screen(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-5
    # The first position after observation starts is only a reference.
    assert not tracker.apply(Moved(2, {0: 500.0, 1: 500.0}), 1.0)
    assert not tracker.apply(Moved(2, {0: 502.4}), 1.1)
    assert tracker.apply(Moved(2, {0: 502.5}), 1.2)
    assert not tracker.apply(Moved(2, {1: 504.9}), 1.5)
    assert tracker.apply(Moved(2, {1: 505.0}), 1.6)
    tracker.apply(ScreenResized(4000, 1000), 2)
    assert tracker.apply(Moved(2, {0: 503.75}), 2)


def test_unknown_devices_count_as_physical() -> None:
    tracker = PhysicalInputTracker(2000, 1000)
    assert tracker.apply(Moved(9, {0: 0.5}), 1)
    assert tracker.apply(Pressed(9, Control.KEY, 38), 1)
    assert tracker.held


def test_removing_a_device_drops_its_held_input(
    tracker: PhysicalInputTracker,
) -> None:
    tracker.apply(Pressed(4, Control.KEY, 38), 1)
    tracker.apply(DeviceChanged(4, KEYBOARD), 2)
    assert tracker.held
    assert not tracker.apply(DeviceRemoved(4), 3)
    assert not tracker.held


def test_samples_and_events_never_show_keys_or_positions(
    tracker: PhysicalInputTracker,
) -> None:
    # R-TAKEOVER-7
    tracker.apply(Pressed(4, Control.KEY, 38), 1)
    tracker.apply(Moved(2, {0: 777.0, 1: 778.0}), 1)
    shown = " ".join(
        map(
            repr,
            [
                tracker,
                Pressed(4, Control.KEY, 38),
                Released(4, Control.KEY, 38),
                TouchMoved(2, 38),
                Moved(2, {0: 777.0}),
                DeviceAdded(4, KEYBOARD, frozenset({(Control.KEY, 38)})),
                InputSample(1.0, True, True),
            ],
        )
    )
    assert "38" not in shown and "777" not in shown


def raw_event(
    evtype: int, device: int, source: int, detail: int, values: dict[int, float]
) -> bytes:
    mask = bytearray(4)
    for number in values:
        mask[number // 8] |= 1 << number % 8
    body = struct.pack("=HIIHHI4x", device, 0, detail, source, 1, 0) + bytes(mask)
    for value in values.values():
        integral = int(value // 1)
        body += struct.pack("=iI", integral, int((value - integral) * 2**32))
    # Unaccelerated values follow and are ignored.
    return body + b"\xff" * 8 * len(values)


def test_raw_events_decode_from_their_slave_device() -> None:
    assert decode_raw_event(13, raw_event(13, 7, 7, 38, {})) == Pressed(
        7, Control.KEY, 38
    )
    assert decode_raw_event(16, raw_event(16, 6, 6, 3, {})) == Released(
        6, Control.BUTTON, 3
    )
    assert decode_raw_event(22, raw_event(22, 8, 8, 4, {})) == Pressed(
        8, Control.TOUCH, 4
    )
    assert decode_raw_event(23, raw_event(23, 8, 8, 4, {})) == TouchMoved(8, 4)
    assert decode_raw_event(17, raw_event(17, 6, 6, 0, {0: -1.5, 3: 2.25})) == Moved(
        6, {0: -1.5, 3: 2.25}
    )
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
    assert decode_device_state(state, 3) == {(Control.KEY, 38), (Control.BUTTON, 3)}
