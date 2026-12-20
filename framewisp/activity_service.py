"""Run the activity service on a socket from systemd (R-ACTIVITY-11).

Start it as `python -m framewisp.activity_service` from a service unit whose
socket unit sets ListenSequentialPacket= and Accept=no. It needs permission to
read the input devices of every seat, and access to the system bus.

It opens a seat's devices only for an authorized client. It exits with a failure
once it cannot follow logind, so the service unit should restart it then. systemd
keeps the socket open meanwhile, so clients wait in its backlog.

Its output never mentions devices or input, or when clients come and go.
"""

import os
import signal
import socket
import sys

from framewisp.access_watch import watch_access
from framewisp.activity_listener import listen
from framewisp.physical_input import Unavailable
from framewisp.seat_physical_input import SeatPhysicalInput

# The first descriptor systemd passes (sd_listen_fds(3)).
_FIRST_FD = 3


def _inherited_socket() -> socket.socket | Unavailable:
    """Return the one listening socket systemd passed to this process."""
    refused = Unavailable(
        "The activity service must be started by systemd with exactly one socket, "
        "from a socket unit with ListenSequentialPacket= and Accept=no."
    )
    # Without its own PID there, the variables and descriptors are another process's.
    if (
        os.environ.get("LISTEN_PID") != str(os.getpid())
        or os.environ.get("LISTEN_FDS") != "1"
    ):
        return refused
    try:
        listener = socket.socket(fileno=_FIRST_FD)
    except OSError:
        return refused
    if (
        listener.family != socket.AF_UNIX
        or listener.type != socket.SOCK_SEQPACKET
        or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
    ):
        listener.close()
        return refused
    return listener


def main() -> str | None:
    """Serve clients until SIGTERM, or return why the service failed."""
    listener = _inherited_socket()
    if isinstance(listener, Unavailable):
        return listener.reason
    # Never closed, since SIGTERM can arrive until the process exits.
    stop, wake = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    lost: list[str] = []

    def on_lost(reason: str) -> None:
        lost.append(reason)
        os.write(wake, b"x")

    with listener:
        watch = watch_access(SeatPhysicalInput.open, on_lost)
        if isinstance(watch, Unavailable):
            return watch.reason
        try:
            # Until here, SIGTERM ends the process at once, even while it waits for
            # logind. No client was accepted and no device opened by then.
            # Writing from the handler could come too late: Python does not run it
            # if SIGTERM arrives just before `listen` starts to wait.
            signal.set_wakeup_fd(wake)
            signal.signal(signal.SIGTERM, lambda signum, frame: None)
            # If logind was already lost, this accepts no one.
            listen(listener, watch.clients.serve, stop=stop)
        finally:
            # This also waits for a call of `on_lost`.
            watch.close()
    return lost[0] if lost else None


if __name__ == "__main__":
    sys.exit(main())
