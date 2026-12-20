"""The event that ends a session's runner."""

import time
from threading import Event

POLL_INTERVAL = 0.02


class StopEvent(Event):
    """An event that a signal handler can set with `request`.

    A signal handler must not call `set`. It can interrupt a `wait`, `set` or
    `clear` in the main thread while that call holds the event's lock, which is
    not reentrant, and would then wait for itself.
    """

    def __init__(self) -> None:
        super().__init__()
        self._requested = False

    def request(self) -> None:
        """Set the event for good without taking a lock or waking waiters."""
        self._requested = True

    def is_set(self) -> bool:
        return self._requested or super().is_set()

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for the event, noticing a request within `POLL_INTERVAL`."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            remaining = (
                POLL_INTERVAL if deadline is None else deadline - time.monotonic()
            )
            if remaining <= 0:
                return False
            super().wait(min(remaining, POLL_INTERVAL))
        return True
