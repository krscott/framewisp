"""Observe physical input on an Xorg desktop through XInput 2 raw events.

An unprivileged X client sees every device's raw events on the root window,
including during grabs, and can read which keys and buttons each device holds.
Input injected through XTEST, such as the portal's actions on GNOME Xorg, comes
from devices the server marks with the "XTEST Device" property, so it never
counts. Xwayland sees only input sent to its own clients, so it is refused.
"""

import struct
import time
from collections.abc import Iterator
from typing import Any

from Xlib import X
from Xlib import display as xdisplay
from Xlib import error as xerror
from Xlib.ext import ge, xinput
from Xlib.protocol import rq

from framewisp.physical_input import (
    Axis,
    Control,
    Device,
    DeviceAdded,
    DeviceChanged,
    DeviceEvent,
    DeviceRemoved,
    InputSample,
    Moved,
    PhysicalInputTracker,
    Pressed,
    Released,
    ScreenResized,
    TouchMoved,
    Unavailable,
)

# Raw touch events need XInput 2.2; raw events carry their source since 2.1.
XI_VERSION = (2, 2)

_DEVICE_CHANGED = 1
_HIERARCHY_CHANGED = 11
_RAW_KEY_PRESS = 13
_RAW_KEY_RELEASE = 14
_RAW_BUTTON_PRESS = 15
_RAW_BUTTON_RELEASE = 16
_RAW_MOTION = 17
_RAW_TOUCH_BEGIN = 22
_RAW_TOUCH_UPDATE = 23
_RAW_TOUCH_END = 24
_RAW_EVENTS: dict[int, tuple[type[Pressed] | type[Released], Control]] = {
    _RAW_KEY_PRESS: (Pressed, Control.KEY),
    _RAW_KEY_RELEASE: (Released, Control.KEY),
    _RAW_BUTTON_PRESS: (Pressed, Control.BUTTON),
    _RAW_BUTTON_RELEASE: (Released, Control.BUTTON),
    _RAW_TOUCH_BEGIN: (Pressed, Control.TOUCH),
    _RAW_TOUCH_END: (Released, Control.TOUCH),
}
_EVENT_MASK = sum(
    1 << event
    for event in (
        _DEVICE_CHANGED,
        _HIERARCHY_CHANGED,
        *_RAW_EVENTS,
        _RAW_MOTION,
        _RAW_TOUCH_UPDATE,
    )
)
# Device uses (XIQueryDevice) and hierarchy flags (XIHierarchyEvent).
_SLAVES = {xinput.SlavePointer, xinput.SlaveKeyboard, xinput.FloatingSlave}
_GONE = xinput.SlaveRemoved | xinput.DeviceDisabled
_ARRIVED = xinput.SlaveAdded | xinput.DeviceEnabled
_XI1_KEY_STATE = 0
_XI1_BUTTON_STATE = 1


def _valuators(data: bytes, offset: int, words: int) -> tuple[list[int], int]:
    """Return the valuator numbers set in a raw event's mask, and the offset
    of the values after it."""
    mask = data[offset : offset + 4 * words]
    numbers = [n for n in range(8 * len(mask)) if mask[n // 8] >> (n % 8) & 1]
    return numbers, offset + 4 * words


def decode_raw_event(
    evtype: int, data: bytes
) -> Pressed | Released | TouchMoved | Moved | None:
    """Decode a raw event's body after the generic event header.

    Raw events arrive once from the slave device that produced them and again
    from its master. Only the slave copy, where the device is its own source,
    is kept.
    """
    device_id, _, detail, source_id, words, _ = struct.unpack_from("=HIIHHI", data)
    if device_id != source_id:
        return None
    if evtype in _RAW_EVENTS:
        kind, control = _RAW_EVENTS[evtype]
        return kind(device_id, control, detail)
    if evtype == _RAW_TOUCH_UPDATE:
        return TouchMoved(device_id, detail)
    if evtype != _RAW_MOTION:
        return None
    # 22 bytes of fixed fields, then the mask, then accelerated values as
    # FP3232, then the unaccelerated ones.
    numbers, offset = _valuators(data, 22, words)
    values: dict[int, float] = {}
    for index, number in enumerate(numbers):
        integral, fraction = struct.unpack_from("=iI", data, offset + 8 * index)
        values[number] = integral + fraction / 2**32
    return Moved(device_id, values)


def decode_hierarchy(data: bytes) -> list[tuple[int, int, bool]]:
    """Return each changed device's id, hierarchy flags and enabled state."""
    (count,) = struct.unpack_from("=H", data, 10)
    changes: list[tuple[int, int, bool]] = []
    for index in range(count):
        device_id, _, _, enabled, _, flags = struct.unpack_from(
            "=HHBBHI", data, 22 + 12 * index
        )
        changes.append((device_id, flags, bool(enabled)))
    return changes


def decode_device_state(data: bytes, classes: int) -> frozenset[tuple[Control, int]]:
    """Return the keys and buttons down in an XI 1 QueryDeviceState reply."""
    held: set[tuple[Control, int]] = set()
    offset = 0
    for _ in range(classes):
        kind, length = data[offset], data[offset + 1]
        if length < 2:
            break
        control = {_XI1_KEY_STATE: Control.KEY, _XI1_BUTTON_STATE: Control.BUTTON}
        if kind in control:
            bits = data[offset + 4 : offset + length]
            held.update(
                (control[kind], n)
                for n in range(8 * len(bits))
                if bits[n // 8] >> (n % 8) & 1
            )
        offset += length
    return frozenset(held)


# Mypy sees python-xlib as Any, as no stubs are packaged for it.
class _QueryDeviceState(rq.ReplyRequest):  # type: ignore[misc]
    # XInput 1's QueryDeviceState: XInput 2 does not report held keys.
    _request = rq.Struct(
        rq.Card8("opcode"),
        rq.Opcode(30),
        rq.RequestLength(),
        rq.Card8("deviceid"),
        rq.Pad(3),
    )
    _reply = rq.Struct(
        rq.ReplyCode(),
        rq.Card8("xi_reply_type"),
        rq.Card16("sequence_number"),
        rq.ReplyLength(),
        rq.Card8("classes"),
        rq.Pad(23),
        rq.Binary("state"),
    )


def _device_held(
    display: xdisplay.Display, opcode: int, device_id: int
) -> frozenset[tuple[Control, int]]:
    """Return the keys and buttons a device holds; raise XError if it is gone."""
    state = _QueryDeviceState(
        display=display.display, opcode=opcode, deviceid=device_id
    )
    return decode_device_state(state.state, int(state.classes))


def _device(info: Any, injected: bool) -> Device:
    axes: dict[int, Axis] = {}
    scroll: set[int] = set()
    for item in info.classes:
        if item.type == xinput.ValuatorClass and int(item.number) in (0, 1):
            axes[int(item.number)] = Axis(
                absolute=item.mode == xinput.ModeAbsolute,
                minimum=float(item.min),
                maximum=float(item.max),
            )
        elif item.type == xinput.ScrollClass:
            scroll.add(int(item.number))
    return Device(injected, axes.get(0), axes.get(1), frozenset(scroll))


class XorgPhysicalInput:
    """Physical input on one Xorg display.

    Call `read` when `fileno` is readable and before acting on the takeover
    state. Once coverage is lost, `read` keeps returning `Unavailable`; open a
    new instance to observe again.
    """

    def __init__(self, display: xdisplay.Display, opcode: int) -> None:
        self._display = display
        self._opcode = opcode
        self._xtest = int(display.intern_atom("XTEST Device"))
        screen = display.screen()
        self._root = screen.root
        self._tracker = PhysicalInputTracker(
            int(screen.width_in_pixels), int(screen.height_in_pixels)
        )
        self._lost: Unavailable | None = None
        display.set_error_handler(self._failed)

    @classmethod
    def open(cls, name: str | None = None) -> "XorgPhysicalInput | Unavailable":
        """Start observing the display `name`, or $DISPLAY.

        Input held before this call counts as held; a touch that began
        before it counts once it moves.
        """
        try:
            display = xdisplay.Display(name)
        except (xerror.DisplayError, xerror.ConnectionClosedError, OSError) as error:
            return Unavailable(f"Could not connect to the X display: {error}")
        try:
            opcode = _xinput_opcode(display)
            if isinstance(opcode, Unavailable):
                _close(display)
                return opcode
            # Parse XInput's generic events here: python-xlib decodes device
            # change events with the wrong layout.
            parsed = getattr(display.display, "ge_event_data", {})
            for key in [key for key in parsed if key[0] == opcode]:
                del parsed[key]
            source = cls(display, opcode)
            source._start()
        except (xerror.XError, xerror.ConnectionClosedError, OSError) as error:
            _close(display)
            return Unavailable(f"Could not observe X input devices: {error}")
        if source._lost is not None:
            _close(display)
            return source._lost
        return source

    def fileno(self) -> int:
        return int(self._display.fileno())

    def close(self) -> None:
        _close(self._display)

    def __enter__(self) -> "XorgPhysicalInput":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def read(self) -> InputSample | Unavailable:
        """Apply all input the X server handled before this call.

        Waits for one round trip to the X server.
        """
        if self._lost is not None:
            return self._lost
        now = time.monotonic()
        active = False
        try:
            self._display.sync()
            while self._display.pending_events():
                for change in self._changes(self._display.next_event()):
                    active |= self._tracker.apply(change, now)
        except (xerror.ConnectionClosedError, OSError) as error:
            self._lost = Unavailable(f"Lost the X display connection: {error}")
        if self._lost is not None:
            return self._lost
        return InputSample(now, active, self._tracker.held)

    def _failed(self, error: Any, request: Any) -> None:
        # Requests with replies raise their own errors; this sees the others,
        # such as a rejected event selection, which leave coverage unknown.
        self._lost = Unavailable(f"The X server rejected an input request: {error}")

    def _start(self) -> None:
        xinput.XISelectEvents(
            display=self._display.display,
            opcode=self._opcode,
            window=self._root,
            masks=[(xinput.AllDevices, _EVENT_MASK)],
        )
        self._root.change_attributes(event_mask=X.StructureNotifyMask)
        # Devices are listed after selecting their events, so input between
        # the two is replayed onto the listed state rather than lost.
        reply = xinput.XIQueryDevice(
            display=self._display.display,
            opcode=self._opcode,
            deviceid=xinput.AllDevices,
        )
        for info in reply.devices:
            if info.use in _SLAVES and info.enabled:
                added = self._added(int(info.deviceid))
                if added is not None:
                    self._tracker.apply(added, time.monotonic())

    def _added(self, device_id: int) -> DeviceAdded | None:
        """Describe a device and what it holds, or None if it is gone."""
        try:
            info = self._describe(device_id)
            if info is None:
                return None
            held = _device_held(self._display, self._opcode, device_id)
        except xerror.XError:
            return None
        return DeviceAdded(device_id, info, held)

    def _describe(self, device_id: int) -> Device | None:
        reply = xinput.XIQueryDevice(
            display=self._display.display, opcode=self._opcode, deviceid=device_id
        )
        infos = [info for info in reply.devices if info.use in _SLAVES]
        if not infos:
            return None
        injected = xinput.XIGetProperty(
            display=self._display.display,
            opcode=self._opcode,
            deviceid=device_id,
            property=self._xtest,
            type=X.AnyPropertyType,
            offset=0,
            length=1,
            delete=False,
        )
        return _device(infos[0], injected.type != X.NONE)

    def _changes(self, event: Any) -> Iterator[DeviceEvent]:
        if event.type == X.ConfigureNotify and event.window == self._root:
            yield ScreenResized(int(event.width), int(event.height))
            return
        if event.type != ge.GenericEventCode or event.extension != self._opcode:
            return
        data = bytes(event.data)
        if event.evtype == _HIERARCHY_CHANGED:
            for device_id, flags, enabled in decode_hierarchy(data):
                if flags & _GONE:
                    yield DeviceRemoved(device_id)
                elif flags & _ARRIVED and enabled:
                    added = self._added(device_id)
                    yield DeviceRemoved(device_id) if added is None else added
        elif event.evtype == _DEVICE_CHANGED:
            device_id, _, _, source_id = struct.unpack_from("=HIHH", data)
            if device_id == source_id:
                try:
                    device = self._describe(device_id)
                except xerror.XError:
                    device = None
                if device is not None:
                    yield DeviceChanged(device_id, device)
        else:
            decoded = decode_raw_event(int(event.evtype), data)
            if decoded is not None:
                yield decoded


def _xinput_opcode(display: xdisplay.Display) -> int | Unavailable:
    """Return XInput's opcode, or why this display cannot report physical input."""
    xwayland = Unavailable(
        "This X display is Xwayland, which sees only input sent to X apps. "
        "Physical input cannot be observed there."
    )
    if display.query_extension("XWAYLAND") is not None:
        return xwayland
    info = display.query_extension("XInputExtension")
    if info is None:
        return Unavailable("The X server lacks the XInput extension.")
    opcode = int(info.major_opcode)
    version = xinput.XIQueryVersion(
        display=display.display,
        opcode=opcode,
        major_version=XI_VERSION[0],
        minor_version=XI_VERSION[1],
    )
    if (int(version.major_version), int(version.minor_version)) < XI_VERSION:
        return Unavailable(
            f"The X server supports XInput {version.major_version}."
            f"{version.minor_version}; observing physical input needs "
            f"{XI_VERSION[0]}.{XI_VERSION[1]}."
        )
    devices = xinput.XIQueryDevice(
        display=display.display, opcode=opcode, deviceid=xinput.AllDevices
    ).devices
    # Xwayland without the extension still names its devices this way.
    if any(str(device.name).startswith("xwayland-") for device in devices):
        return xwayland
    return opcode


def _close(display: xdisplay.Display) -> None:
    try:
        display.close()
    except (xerror.ConnectionClosedError, OSError):
        pass
