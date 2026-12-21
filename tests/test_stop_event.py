"""Stopping a runner with a signal, whatever the signal interrupts."""

import subprocess
import sys
from pathlib import Path

from framewisp.recovery import JOURNAL
from framewisp.stop_event import StopEvent

# Python for a child process, so that a deadlock cannot hang the tests.
INTERRUPT_NEXT_WAIT = """
import signal
import threading
def interrupt_next_wait():
    # Deliver SIGTERM to the next event wait while it holds the event's lock.
    original = threading.Condition.wait
    def interrupted(condition, timeout=None):
        threading.Condition.wait = original
        assert not condition.acquire(blocking=False)
        signal.raise_signal(signal.SIGTERM)
        return original(condition, timeout)
    threading.Condition.wait = interrupted
"""

_HEADLESS = INTERRUPT_NEXT_WAIT + """
import sys
from contextlib import contextmanager
from pathlib import Path
import framewisp.headless as headless
from framewisp.finalization import CaptionOptions
from framewisp.recovery import session_lock
@contextmanager
def start_sway(runtime_dir, *, stop, **options):
    assert runtime_dir.is_dir()
    print(runtime_dir)
    interrupt_next_wait()
    assert stop.wait()
    yield None
headless.start_sway = start_sway
session_dir = Path(sys.argv[1])
previous = signal.getsignal(signal.SIGTERM)
with session_lock(session_dir) as lock:
    result = headless._run_session(
        session_dir, ['unused'], lock=lock, clip_destination=None,
        captions=CaptionOptions(), click_pings=False, console_panel=None,
        compact=False, size=(800, 600), x11=False, fonts='unused', portal=None,
        drivers=None, real_env=False,
    )
assert signal.getsignal(signal.SIGTERM) is previous
raise SystemExit(result)
"""


# R-LIFE-2
def test_signal_during_a_wait_stops_a_starting_headless_session(
    tmp_path: Path,
) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _HEADLESS, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not Path(result.stdout.strip()).exists()
    assert not (tmp_path / JOURNAL).exists()


def test_stop_event_waits_until_it_is_set() -> None:
    stop = StopEvent()
    assert not stop.wait(0)
    assert not stop.wait(0.03)
    stop.set()
    assert stop.is_set()
    assert stop.wait()
