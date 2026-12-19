"""Observe physical input on an Xorg desktop through XInput 2 raw events.

An unprivileged X client sees every device's raw events on the root window,
including during grabs, and can read which keys and buttons each device holds.
Input injected through XTEST, such as the portal's actions on GNOME Xorg, comes
from devices the server marks with the "XTEST Device" property, so it never
counts. Xwayland sees only input sent to its own clients, so it is refused.
"""

import select
import struct
import time
from collections.abc import Iterator
from typing import Any

from Xlib import X, Xatom
from Xlib import display as xdisplay
from Xlib import error as xerror
from Xlib.ext import ge, xinput
from Xlib.protocol import request as xrequest
from Xlib.protocol import rq

from framewisp.physical_input import (
    Axis,
    Device,
    DeviceAdded,
    DeviceEvent,
    DeviceRemoved,
    InputSample,
    Moved,
    PhysicalInputTracker,
    Pressable,
    Pressed,
    Released,
    ScreenResized,
    TouchMoved,
    Unavailable,
)

# Raw touch events need XInput 2.2; raw events carry their source since 2.1.
XI_VERSION = (2, 2)
# Seconds that `open`, once connected, or one `read` may take in total. Callers
# hold up the user's controls meanwhile, but a server that is only slow, such as
# while it probes a new monitor, must not end observation.
READ_TIMEOUT = 1.0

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
_RAW_EVENTS: dict[int, tuple[type[Pressed] | type[Released], Pressable]] = {
    _RAW_KEY_PRESS: (Pressed, Pressable.KEY),
    _RAW_KEY_RELEASE: (Released, Pressable.KEY),
    _RAW_BUTTON_PRESS: (Pressed, Pressable.BUTTON),
    _RAW_BUTTON_RELEASE: (Released, Pressable.BUTTON),
    _RAW_TOUCH_BEGIN: (Pressed, Pressable.TOUCH),
    _RAW_TOUCH_END: (Released, Pressable.TOUCH),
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
# XInput 1 state classes that report what is held.
_XI1_HELD = {0: Pressable.KEY, 1: Pressable.BUTTON}


def decode_raw_event(
    evtype: int, data: bytes
) -> Pressed | Released | TouchMoved | Moved | None:
    """Decode a raw event's body after the generic event header.

    Raw events arrive once from the slave device that produced them and again
    from its master. Only the slave copy, where the device is its own source,
    is kept.
    """
    device_id, when, detail, source_id, words, _ = struct.unpack_from("=HIIHHI", data)
    if device_id != source_id:
        return None
    if evtype in _RAW_EVENTS:
        kind, pressable = _RAW_EVENTS[evtype]
        return kind(device_id, pressable, detail)
    if evtype == _RAW_TOUCH_UPDATE:
        return TouchMoved(device_id, detail)
    if evtype != _RAW_MOTION:
        return None
    # 22 bytes of fixed fields, then the valuator mask, then accelerated values
    # as FP3232, then the unaccelerated ones.
    mask = data[22 : 22 + 4 * words]
    numbers = [n for n in range(8 * len(mask)) if mask[n // 8] >> (n % 8) & 1]
    values: dict[int, float] = {}
    for index, number in enumerate(numbers):
        integral, fraction = struct.unpack_from("=iI", data, 22 + 4 * words + 8 * index)
        values[number] = integral + fraction / 2**32
    return Moved(device_id, when, values)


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


def decode_device_state(data: bytes, classes: int) -> frozenset[tuple[Pressable, int]]:
    """Return the keys and buttons down in an XI 1 QueryDeviceState reply."""
    held: set[tuple[Pressable, int]] = set()
    offset = 0
    for _ in range(classes):
        kind, length = data[offset], data[offset + 1]
        if length < 2:
            break
        if kind in _XI1_HELD:
            bits = data[offset + 4 : offset + length]
            held.update(
                (_XI1_HELD[kind], n)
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


# The public Display wraps its connection, leaving no way to bound its waits.
class _Connection(
    xdisplay._BaseDisplay  # type: ignore[misc]  # pyright: ignore[reportPrivateUsage]
):
    """An X connection that stops reading from the server at a deadline.

    It is for one thread at a time, and every request that has a reply must be
    awaited before the next one.
    """

    def __init__(self, name: str | None) -> None:
        self.restart_deadline()
        super().__init__(name)
        self.add_extension_event(ge.GenericEventCode, ge.GenericEvent)

    def restart_deadline(self) -> None:
        self._deadline = time.monotonic() + READ_TIMEOUT

    def send_and_recv(
        self,
        flush: bool = False,
        event: bool = False,
        request: int | None = None,
        recv: bool = False,
    ) -> None:
        # python-xlib does all its I/O here. It would wait for a reply without a
        # limit, but `recv` makes it only send and receive what it can at once.
        # It wants send_recv_lock held, and releases it. Reading queued events
        # also comes here, so a flood of them cannot outlast the deadline. Only
        # closing the connection flushes, which the deadline must not prevent.
        super().send_and_recv(flush=flush, event=event, request=request, recv=True)
        while not flush:
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Reading from the X server took over {READ_TIMEOUT:g} s."
                )
            if request is None or not self.sent_requests:
                return
            unsent = [self.socket] if self.data_send else []
            select.select([self.socket], unsent, [], remaining)
            self.send_recv_lock.acquire()
            super().send_and_recv(request=request, recv=True)


def _device_held(
    connection: _Connection, opcode: int, device_id: int
) -> frozenset[tuple[Pressable, int]]:
    """Return the keys and buttons a device holds; raise XError if it is gone."""
    state = _QueryDeviceState(display=connection, opcode=opcode, deviceid=device_id)
    return decode_device_state(state.state, int(state.classes))


def _device(info: Any, injected: bool) -> Device:
    axes: dict[int, Axis] = {}
    scroll: set[int] = set()
    for item in info.classes:
        if item.type == xinput.ValuatorClass and int(item.number) in (0, 1):
            absolute = item.mode == xinput.ModeAbsolute
            span = float(item.max) - float(item.min) if absolute else None
            axes[int(item.number)] = Axis(span)
        elif item.type == xinput.ScrollClass:
            scroll.add(int(item.number))
    return Device(injected, axes.get(0), axes.get(1), frozenset(scroll))


class XorgPhysicalInput:
    """Physical input on one Xorg display.

    Call `read` right after `open`, whenever `fileno` is readable, and before
    sending an action. Once coverage is lost, `read` keeps returning
    `Unavailable`; open a new instance to observe again.
    """

    def __init__(self, connection: _Connection, opcode: int) -> None:
        self._connection = connection
        self._opcode = opcode
        # python-xlib raises once the connection is lost; event loops still
        # need the descriptor to unregister it.
        self._fileno = int(connection.fileno())
        self._xtest = int(connection.get_atom("XTEST Device"))
        screen = connection.info.roots[connection.default_screen]
        self._root = screen.root
        self._tracker = PhysicalInputTracker(
            int(screen.width_in_pixels), int(screen.height_in_pixels)
        )
        self._lost: Unavailable | None = None
        connection.set_error_handler(self._failed)

    @classmethod
    def open(
        cls, name: str | None = None, *, vt: int | None = None
    ) -> "XorgPhysicalInput | Unavailable":
        """Start observing the display `name`, or $DISPLAY.

        With `vt`, refuse any X server but the one on that virtual terminal,
        before asking it for any input.
        Input held before this call counts as held; a touch that began
        before it counts once it moves or ends.
        """
        try:
            connection = _Connection(name)
        except (xerror.DisplayError, xerror.ConnectionClosedError, OSError) as error:
            return Unavailable(f"Could not connect to the X display: {error}")
        try:
            if vt is not None and _virtual_terminal(connection) != vt:
                _close(connection)
                return Unavailable(
                    f"This X display is not the desktop on virtual terminal {vt}."
                )
            opcode = _xinput_opcode(connection)
            if isinstance(opcode, Unavailable):
                _close(connection)
                return opcode
            source = cls(connection, opcode)
            source._start()
        except (xerror.XError, xerror.ConnectionClosedError, OSError) as error:
            _close(connection)
            return Unavailable(f"Could not observe X input devices: {error}")
        if source._lost is not None:
            _close(connection)
            return source._lost
        return source

    def fileno(self) -> int:
        return self._fileno

    def close(self) -> None:
        _close(self._connection)

    def __enter__(self) -> "XorgPhysicalInput":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def read(self) -> InputSample | Unavailable:
        """Apply all input the X server handled before this call.

        Takes at most about READ_TIMEOUT seconds, then gives up: until all that
        input is read, the user may not be idle, so coverage is lost.
        """
        if self._lost is not None:
            return self._lost
        active = False
        try:
            self._connection.restart_deadline()
            # Any reply follows the events of all input handled before it.
            xrequest.GetInputFocus(display=self._connection)
            while self._connection.pending_events():
                for change in self._changes(self._connection.next_event()):
                    active |= self._tracker.apply(change)
        except (xerror.ConnectionClosedError, OSError) as error:
            self._lost = Unavailable(f"Lost the X display connection: {error}")
        if self._lost is not None:
            # The server would otherwise keep queueing events for this client.
            self.close()
            return self._lost
        return InputSample(time.monotonic(), active, self._tracker.held)

    def _failed(self, error: Any, request: Any) -> None:
        # Requests with replies raise their own errors; this sees the others,
        # such as a rejected event selection, which leave coverage unknown.
        self._lost = Unavailable(f"The X server rejected an input request: {error}")

    def _start(self) -> None:
        xinput.XISelectEvents(
            display=self._connection,
            opcode=self._opcode,
            window=self._root,
            masks=[(xinput.AllDevices, _EVENT_MASK)],
        )
        self._root.change_attributes(event_mask=X.StructureNotifyMask)
        # Devices are listed after selecting their events, so input between
        # the two is replayed onto the listed state rather than lost.
        reply = xinput.XIQueryDevice(
            display=self._connection,
            opcode=self._opcode,
            deviceid=xinput.AllDevices,
        )
        for info in reply.devices:
            if info.use in _SLAVES and info.enabled:
                self._tracker.apply(self._added(int(info.deviceid)))

    def _added(self, device_id: int) -> DeviceAdded | DeviceRemoved:
        """Describe a device and what it holds now, or forget it if that fails,
        so its input counts as physical."""
        try:
            info = self._describe(device_id)
            if info is None:
                return DeviceRemoved(device_id)
            held = _device_held(self._connection, self._opcode, device_id)
        except xerror.XError:
            return DeviceRemoved(device_id)
        return DeviceAdded(device_id, info, held)

    def _describe(self, device_id: int) -> Device | None:
        reply = xinput.XIQueryDevice(
            display=self._connection, opcode=self._opcode, deviceid=device_id
        )
        infos = [info for info in reply.devices if info.use in _SLAVES]
        if not infos:
            return None
        injected = xinput.XIGetProperty(
            display=self._connection,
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
        # Any client can send a ConfigureNotify; only the server's is the screen.
        if (
            event.type == X.ConfigureNotify
            and event.window == self._root
            and not event.send_event
        ):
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
                    yield self._added(device_id)
        elif event.evtype == _DEVICE_CHANGED:
            device_id, _, _, source_id = struct.unpack_from("=HIHH", data)
            if device_id == source_id:
                yield self._added(device_id)
        else:
            decoded = decode_raw_event(int(event.evtype), data)
            if decoded is not None:
                yield decoded


def _virtual_terminal(connection: _Connection) -> int | None:
    """Return the virtual terminal an X server shows on.

    Xorg names it on its root window. Nested, virtual and Xwayland servers have
    none.
    """
    root = connection.info.roots[connection.default_screen].root
    value = root.get_full_property(connection.get_atom("XFree86_VT"), Xatom.INTEGER)
    # A property of another type reads as empty.
    return int(value.value[0]) if value is not None and len(value.value) else None


def _extension(connection: _Connection, name: str) -> int | None:
    """Return an extension's major opcode, or None if the server lacks it."""
    info = xrequest.QueryExtension(display=connection, name=name)
    return int(info.major_opcode) if info.present else None


def _xinput_opcode(connection: _Connection) -> int | Unavailable:
    """Return XInput's opcode, or why this display cannot report physical input."""
    xwayland = Unavailable(
        "This X display is Xwayland, which sees only input sent to X apps. "
        "Physical input cannot be observed there."
    )
    if _extension(connection, "XWAYLAND") is not None:
        return xwayland
    opcode = _extension(connection, "XInputExtension")
    if opcode is None:
        return Unavailable("The X server lacks the XInput extension.")
    version = xinput.XIQueryVersion(
        display=connection,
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
        display=connection, opcode=opcode, deviceid=xinput.AllDevices
    ).devices
    # Xwayland without the extension still names its devices this way.
    if any(str(device.name).startswith("xwayland-") for device in devices):
        return xwayland
    return opcode


def _close(connection: _Connection) -> None:
    try:
        connection.close()
    except (xerror.ConnectionClosedError, OSError):
        pass
