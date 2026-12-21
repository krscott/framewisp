"""Connect an attached session to the activity service, if it is installed.

An administrator opts in by installing the service, whose socket systemd creates
as root. The client asks for reports only once it knows that root listens on it.
Its path is fixed, so that neither the user's environment nor another program of
the user can name a different service.
"""

import os
import socket
import stat
import struct
from collections.abc import Callable
from pathlib import Path

from framewisp.activity_transport import RemoteReports
from framewisp.physical_input import Unavailable

SOCKET = Path("/run/framewisp-activity.sock")
# The user who must own the socket and its directory, and listen on it.
OWNER = 0


def connect(interrupted: Callable[[], bool]) -> RemoteReports | Unavailable:
    """Connect to the activity service and wait until it observes the seat.

    Call it only once the user has approved the desktop share. While waiting, it
    keeps calling `interrupted` and gives up once that returns True.
    """
    try:
        directory, info = os.lstat(SOCKET.parent), os.lstat(SOCKET)
    except FileNotFoundError:
        return Unavailable(
            f"The activity service is not installed: {SOCKET} does not exist."
        )
    except OSError as error:
        return Unavailable(f"Cannot check {SOCKET}: {error.strerror}.")
    if (
        not stat.S_ISDIR(directory.st_mode)
        or directory.st_uid != OWNER
        or directory.st_mode & 0o022
        or not stat.S_ISSOCK(info.st_mode)
        or info.st_uid != OWNER
    ):
        return Unavailable(
            f"{SOCKET} is not a socket of root's in a directory only root can change."
        )
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        # Fail at once, instead of waiting, when too many clients are queued.
        sock.setblocking(False)
        sock.connect(str(SOCKET))
        # The user who started to listen: systemd, whoever runs the service.
        _, uid, _ = struct.unpack(
            "iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
    except OSError as error:
        sock.close()
        return Unavailable(f"Cannot connect to the activity service: {error.strerror}.")
    if uid != OWNER:
        sock.close()
        return Unavailable(f"Root does not listen on {SOCKET}.")
    reports = RemoteReports(sock)
    return reports.start(interrupted) or reports
