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

From the repository root in `nix develop`, run the comparisons sequentially.
Each command starts a fresh private 60 Hz Sway session. Omit `--height` for 720p.

```sh
out=$(mktemp -d)
for h in 720 1080 1440 2160; do
    python docs/benchmark_control_loop.py --height "$h" > "$out/cli-$h.json"
    python docs/benchmark_control_loop.py --height "$h" --python > "$out/python-$h.json"
    python docs/benchmark_control_loop.py --height "$h" --stream > "$out/stream-$h.json"
    python docs/benchmark_stream.py --height "$h" > "$out/workloads-$h.json"
done
```

A full-screen GTK target increments a 16-bit counter on each button release.
The default launches the CLI for each click and screenshot. `--python` uses
one Python client with PNG screenshots. `--stream` reads the same 16 cell
centers directly from stream frames. Each path waits for the expected pixels,
retrying observations without repeating a click. After one warm-up, the loop
measures 40 clicks (`--samples N`) from issuing input through verification.
JSON includes raw samples, observation counts, median and nearest-rank p95.
A stream frame's age here ends at verification.

### Streaming workloads

`benchmark_stream.py` runs each workload for two seconds (`--seconds N`).
It closes a subscription during a wait, measures the idle runner, then
watches a static display and moves the pointer while a reader waits.
The headless source omits the cursor, so motion alone may produce no frames.
One click starts animation on every GTK tick. The benchmark reads with
`after()`, polls `latest()` at 60 Hz, adds a second full-speed reader, tries
a 5 Hz reader alongside the fast one, then disconnects a second full-speed
reader halfway through the final phase.
After the last close it measures the runner again. Both headless runs without
subscribers check that the capture mappings have gone away.

- `source_fps` counts observed sequence advances per second of the workload.
  Use the uncapped probe below to measure the headless source separately.
- `delivered_fps` counts distinct new sequences per elapsed second.
  `changed_fps` counts observed counter changes. `skipped` counts missing
  sequences between reads. Neither rate counts frames after the last read
  or changes the runner never captured.
- `request_ms` includes time waiting for a change with `after()`. Use the
  `latest` phase for retrieval latency. Frame age ends at client delivery.
  Raw timestamps are monotonic nanoseconds. `interrupt_ms` is null if the
  wait completed before it could be interrupted.
- Both scripts report CPU as a percentage of one core for the runner and
  benchmark client separately, including reaped children such as CLI
  commands. The click run includes warm-up in resource totals. Runner RSS
  is sampled at the start and end in MiB. It excludes client-held frame
  storage. Each distinct retained frame costs `frame_mib` MiB, shared by
  readers of that sequence. These figures exclude long-lived processes
  such as Sway and the GTK target.

Compare headless stream p95 click latency with 30 ms at 60 Hz and p95 `latest()`
with 5 ms at 1080p. Check for 60 fps at 1080p and 30 fps at 4K during
animation. Host load and actual display cadence affect these results.
CI checks correctness and cleanup without performance thresholds.

### Attached measurements

Use a dedicated idle desktop with an [approved share](../README.md#attach-to-an-existing-desktop).
Run the same commands on the shared monitor, replacing `--height "$h"` with
`--attached SESSION`. Set each resolution on the desktop before attaching.
Use a fresh share after each layout change. Compare ordinary `attach` with
`attach --low-latency` at the same resolution and refresh rate. The flag
shortens the wait between pointer placement and button press from 50 ms to
5 ms in all click tests. It also requests faster PipeWire scheduling while
streaming. Use the streaming workloads to compare delivery rate and CPU use
independently of the click delay.

Keep results separate from headless runs. Attached presentation times and
frame ages are unknown.
Check that the PipeWire capture link disappears after the last reader closes.

These commands **move your real pointer and click the center of the monitor**.
Move the pointer near the top before starting so it cannot cover the counter.
Keep the target unobscured and do not use the desktop during the run.
Another window could intercept input after verification. Screenshot modes
save full monitor images in a temporary directory cleaned up on exit.
Stop sharing separately after the run.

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
