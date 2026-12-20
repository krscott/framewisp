"""Run the activity service as systemd would, but with simulated devices.

Takes the descriptor to pass as the socket, if any. Reports on stdout which seats'
devices the service opens and closes.
"""

import os
import runpy
import sys
from unittest.mock import patch

from test_seat_clients import SimulatedDevices

from framewisp.seat_physical_input import SeatPhysicalInput


class Devices(SimulatedDevices):
    def __init__(self, seat: str) -> None:
        super().__init__()
        self._seat = seat
        print("opened", seat, flush=True)

    def close(self) -> None:
        super().close()
        print("closed", self._seat, flush=True)


if len(sys.argv) > 1:
    os.dup2(int(sys.argv[1]), 3)
else:
    os.closerange(3, 4)
# systemd sets this between fork and exec.
os.environ.setdefault("LISTEN_PID", str(os.getpid()))
with patch.object(SeatPhysicalInput, "open", Devices):
    runpy.run_module("framewisp.activity_service", run_name="__main__")
