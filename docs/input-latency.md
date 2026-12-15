# Input latency measurements

## Persistent input

Measured September 20, 2026 UTC against baseline `d20cd47`, with the same
bundled demo app, 1280x720 Pixman display, complete CLI launches, input logging
enabled, and no recording. Each warm result uses 40 wall-clock samples after
one warm-up per action. p95 uses the nearest-rank method. Host, compositor and
input tool versions are included with the [raw samples in PR #59](https://github.com/krscott/framewisp/pull/59#issuecomment-5751288124).

| Wayland operation | Before p50 / p95 (ms) | Persistent p50 / p95 (ms) | Median speedup |
| --- | ---: | ---: | ---: |
| Click | 907 / 1046 | 135 / 155 | 6.7x |
| Key | 832 / 927 | 135 / 151 | 6.2x |
| Eight ASCII characters, interval 0 | 826 / 868 | 138 / 165 | 6.0x |

These warm medians meet the 120-250 ms engineering estimate in #54. This
baseline was slower than the earlier #53 sample of about 750 ms; host load and
measurement runs differ. Some baseline samples overlapped regression testing.
The samples describe this host, not a latency guarantee or agent inference time.

| Xwayland operation | Before p50 / p95 (ms) | Persistent p50 / p95 (ms) | Median speedup |
| --- | ---: | ---: | ---: |
| Click | 930 / 982 | 278 / 438 | 3.3x |
| Key | 826 / 931 | 133 / 158 | 6.2x |
| Eight ASCII characters, interval 0 | 820 / 896 | 139 / 169 | 5.9x |

Xwayland clicks exceed the ordinary-input estimate, with a wider observed tail.
They retain the 100 ms pointer priming pause. Its cold-start median was 651 ms
before and 758 ms afterward, across six launches each (maxima 724 and 830 ms).
Some Xwayland samples overlapped type checks and targeted GUI tests.

Cold startup is measured separately, from launching the runner to session
metadata appearing. Across six launches, the median was 567 ms before and
667 ms afterward; maxima were 609 and 703 ms. Six launches are not enough to
characterize a startup tail. The extra 100 ms settles the persistent keyboard
before readiness. The app can still be painting at this point.

The per-command VNC handshake and focus pause are gone. Scrolling no longer
needs its 100 ms disconnect pause because the pointer remains alive. Xwayland
pointer priming still waits 100 ms per pointer action, and its Unicode XTest
helper retains its 100 ms keyboard initialization. Double-click spacing and
requested typing/drag pacing remain. Unicode helpers still run as subprocesses;
these measurements make no Unicode speed claim.

Regression checks cover first keys, modifier release, Unicode and pacing,
scroll targeting, drags, double-click recognition, Xwayland coordinates, and
Qt popup lifetime between commands. Separate tests interrupt held gestures,
cancel ASCII/Unicode typing, query status and stop during long actions, reject
invalid requests, and disconnect the VNC server without replaying queued input.

To reproduce inside the development shell, preserve the baseline source in a
separate directory, then run these commands sequentially on an otherwise idle host:

```sh
python docs/benchmark_input.py before.json --source /path/to/baseline
python docs/benchmark_input.py after.json
python docs/benchmark_input.py before-x11.json --source /path/to/baseline --x11
python docs/benchmark_input.py after-x11.json --x11
```

The script starts and stops its own private sessions. It records all raw
samples and versions. Selection/reset actions stay outside the timed samples.

## Earlier import deferral measurements

The following report describes the earlier implementation, before persistent input.

Measured on the development NixOS x86_64 host with Python 3.14.7 and the pinned
vncdotool 1.2.0. The target was the bundled demo app on Wayland at 1280x720. Each entry
is the median of five subprocess wall-clock measurements after one warm-up.
These are local measurements, not latency guarantees; host load varies.

| Invocation | Before (seconds) | After deferring imports (seconds) |
| --- | ---: | ---: |
| `framewisp --help` | 0.777 | 0.235 |
| `vncdo --help` | 0.711 | 0.796 |
| VNC connection and `pause 0` | 0.819 | 0.848 |
| VNC connection and `pause 0.1` | 0.925 | 0.939 |
| VNC click with the 100 ms settling delay | 0.930 | 0.977 |
| Complete `framewisp SESSION click 120 100` | 1.738 | 1.180 |

`python -X importtime -m framewisp --help` attributed about 368 ms to
`vncdotool.api` and its imports, and 174 ms to `framewisp.attach` and its imports
in a separate baseline sample. Neither is needed by a screenshot or input CLI:
the runner uses the API for its idle VNC connection, and only the runner of an
attached or teaching session needs the desktop portal libraries. Importing those
modules when the commands that use them run removed about 0.56 seconds from a complete click in
this sample, roughly 32%, without changing input delivery.

The remaining VNC subprocess startup is substantial. Its measured connection
cost also includes protocol setup and scheduling, so these timings do not isolate
network processing alone. The extra `pause 0.1` accounts for approximately 100 ms,
as requested. Framewisp retains that settling delay and the existing scroll/X11
delays because they address observed dropped input. No batching or persistent
input transport was added. Those are separate design choices if further speed
improvements are needed. Agent thinking time remains outside these measurements.

## Reproduce

In `nix develop`, start `framewisp /tmp/latency-demo run -- framewisp-demo` in
another terminal. Then run this from the development shell:

```python
import json
import statistics
import subprocess
import time
from pathlib import Path

session_dir = Path('/tmp/latency-demo')
metadata = json.loads((session_dir / 'session.json').read_text())
socket = str(Path(metadata['runtime_directory']) / 'vnc.sock')
vnc = ['vncdo', '-s', socket, '--delay', '0']
commands = [
    ['framewisp', '--help'],
    ['vncdo', '--help'],
    vnc + ['pause', '0'],
    vnc + ['pause', '0.1'],
    vnc + ['pause', '0.1', 'move', '120', '100', 'click', '1'],
    ['framewisp', str(session_dir), 'click', '120', '100'],
]
for command in commands:
    samples = []
    for _ in range(6):
        started = time.perf_counter()
        result = subprocess.run(command, capture_output=True, check=False, timeout=20)
        assert result.returncode == 0, result.stderr
        samples.append(time.perf_counter() - started)
    print(command, statistics.median(samples[1:]))
```

Stop the demo app with `framewisp /tmp/latency-demo stop` afterward.

## Click to visible change

From the repository root in `nix develop`, run:

```sh
python docs/benchmark_control_loop.py > cli.json
python docs/benchmark_control_loop.py --python > python.json
```

Each run starts and stops a headless session. The default launches a CLI
process per command. `--python` reuses one [Python client](../README.md#python-client)
for clicks and screenshots, including with `--attached`. A full-screen GTK app
displays a 16-bit counter as a strip of dark and light cells. Each click
increments it. After one warm-up, the benchmark times 40 clicks by default
(`--samples N`). Each sample starts before issuing the click and ends
after decoding the first screenshot that shows the expected count. It retries
screenshots of stale content without repeating the click. JSON includes raw
times, medians, nearest-rank p95s and screenshot counts. The total includes
command startup, capture, PNG I/O and verification. It measures when a
client can see the result, not when the display first painted it.

For an attached session, use a dedicated, idle desktop. Follow the
[attach instructions](../README.md#attach-to-an-existing-desktop) in another
terminal. Move the pointer near the top of the shared monitor so it cannot
cover the initial counter. On that monitor, run:

```sh
python docs/benchmark_control_loop.py --attached /tmp/debug-app > attached.json
```

This moves your real pointer and clicks the center of the shared monitor.
Keep the target unobscured and do not use the desktop during the run.
The benchmark checks the counter before each click, but another window could
intercept input after a check. It writes full monitor screenshots in a temporary
directory removed on normal exit. Stop sharing separately after the run.

## Headless capture source

In `nix develop`, run the following command from the repository root. The
probe uses the image capture bindings in PyWayland 0.4.19 or newer.

```sh
python docs/benchmark_capture.py --width 1920 --height 1080 --samples 120 > capture.json
```

The probe starts its own private Sway session. It requests full-buffer copies
via `ext-image-copy-capture-v1` into one reusable XRGB8888 shared memory buffer
(little-endian BGRx bytes). With the pointer centered, it compares the first
capture to a `grim` screenshot and rejects extra colors such as a visible
cursor. Recording can add the cursor to both images even when cursor painting
is disabled. The probe runs without recording. It counts additional frames for
one idle second, then clicks the GTK counter to advance it on every GTK tick.

The JSON includes counter values decoded from pixels, compositor presentation
times and Python receipt times in monotonic nanoseconds. `fps` counts delivered
frames per second of presentation time. `changed_fps` counts transitions between
different counter values over that interval. `max_gap_ms` measures the longest
presentation interval. `age_ms` summarizes the time from presentation to the
Wayland ready callback. These source measurements exclude subscriber delivery,
input latency and image encoding. The probe applies no frame rate cap.
