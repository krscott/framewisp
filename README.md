<p align="center"><img src="logo.svg" width="96" height="96" alt=""></p>

# framewisp

Run a Wayland or X11 app without a physical display, save PNG screenshots or MP4 clips, and
send clicks, drags, and keystrokes from the CLI. The MVP targets this repo's NixOS
development environment and includes a small GTK demo app.

## Stack

Framewisp's Python CLI manages the session and calls these tools:

| Component | Role |
| --- | --- |
| Sway / wlroots 0.20.3 or newer | Runs the headless Wayland display with Pixman software rendering. Older wlroots can leave an X11 window unmapped. |
| wayvnc | Provides virtual pointer and keyboard devices through a VNC server on a private Unix socket. |
| vncdotool API | Sends clicks, drags, scrolling, and keyboard input to wayvnc. |
| Mesa | Provides the software drivers (lavapipe and llvmpipe) that draw Vulkan and OpenGL apps. |
| Xwayland | Runs X11 clients inside the private Sway session when `run --x11` is selected. |
| xmodmap / xdotool | Keep X11 Unicode key mappings and send their key events. |
| wtype | Types non-ASCII text through a Wayland virtual keyboard with a matching keymap. |
| grim | Captures the Wayland display as a PNG. Screenshots do not use VNC. |
| python-xlib | Observes [physical input](docs/physical-input.md) on Xorg desktops through XInput 2, so that attached sessions on GNOME can pause actions. |
| pyudev 0.24 or newer, with libudev | Finds the [input devices of the user's seat](docs/physical-input.md#linux-input-devices) for the optional activity service, so that attached sessions on COSMIC can pause actions. |
| PyWayland 0.4.19 or newer | Streams native display pixels from a private compositor supporting `ext-image-copy-capture-v1`. |
| PipeWire and GStreamer with GstVideo | Stream the approved desktop monitor. Attached streaming requires a `pipewiresrc` with `on-disconnect` support. |
| wf-recorder | Records the display as silent H.264 MP4 when requested, using its FFmpeg libraries. |
| xdg-desktop-portal / xdg-desktop-portal-gtk | Open the app's portal file dialogs on the private display. |
| GdkPixbuf with SVG support (librsvg) | Render the sharing indicator logo. Without SVG support, framewisp requests the desktop’s camera icon. |
| GTK 4.10 or newer, GLib, and PyGObject | Provide the bundled demo app and test apps, event loops, Python bindings and monitor change notifications for attached input. |

The Nix flake pins and packages these dependencies and wraps the installed
commands with their runtime environment. The apps you run, including Flatpaks,
are installed separately.

Development uses pytest and Pillow to run real GUI tests and compare screenshots.
FFmpeg's `ffmpeg` and `ffprobe` commands render overlays, inspect finished clips,
and decode clips in tests. The package supplies them for Framewisp's internal
use; the development shell also puts them on PATH. Mypy and Pyright check types; Black, isort, and
nixfmt format the source. Setuptools builds the Python package, and Just provides
development command recipes.

See [GLOSSARY.md](GLOSSARY.md) for framewisp's terms, [docs/adr](docs/adr) for
the decisions behind its design, and [flake.nix](flake.nix),
[default.nix](default.nix), and [pyproject.toml](pyproject.toml) for dependency
declarations.

## Install or run with Nix

The flake supports `x86_64-linux`. The package supplies framewisp's display,
input, screenshot, and recording tools, plus the bundled GTK demo app. No development
shell, checkout, virtual environment, or sudo is needed for `nix run`. Other
apps, such as Flatpaks, still need their own installation.

Run directly from the public repository:

```sh
nix run github:krscott/framewisp -- \
  demo run -- framewisp-demo
```

Repeat the same `nix run ... --` prefix for input and screenshot commands.
The first invocation builds or downloads the package and its dependencies.

The packaged `framewisp` and `framewisp-demo` commands use Python's isolated
mode. They ignore inherited `PYTHONPATH`, `PYTHONHOME`, and user site-packages
when loading their own modules, so a development shell's PyGObject cannot
replace the packaged version. Apps launched by `run` still receive the caller's
lookup paths, including `PATH`, `PYTHONPATH`, `PYTHONHOME`, `GI_TYPELIB_PATH`,
`XDG_DATA_DIRS`, and plugin paths. Framewisp's packaged dependencies
affect its own tools only. A command such as `run -- python -m myapp` resolves
`python` through the caller's PATH, including an activated virtual environment.
The private display, accessibility settings, and
[sanitized app environment](#app-environment) override the corresponding settings.
If `framewisp-demo` is absent from the caller's PATH, `run` resolves that bundled
demo app through framewisp's own PATH. This keeps the `nix run` example working
without adding framewisp's dependencies to an external app's PATH.
Editable installs and `python -m framewisp` use the active Python environment.

To put `framewisp` and `framewisp-demo` on PATH, add the flake to your NixOS or
Home Manager configuration's inputs:

```nix
inputs.framewisp.url = "github:krscott/framewisp";
```

Pass `inputs` to your modules through `specialArgs` (NixOS) or
`extraSpecialArgs` (standalone Home Manager). Then select the package:

```nix
{ inputs, pkgs, ... }:
{
  # Home Manager:
  home.packages = [
    inputs.framewisp.packages.${pkgs.stdenv.hostPlatform.system}.default
  ];

  # For NixOS, use environment.systemPackages instead of home.packages.
}
```

Apply your configuration normally. On COSMIC on Wayland, an administrator can
also install the optional [activity service](docs/activity-service.md), which
lets your own input pause agent actions.

## Agent instructions

Print an agent skill with every command's syntax, options, and workflow examples:

```sh
framewisp --agent-skill
# Without framewisp on PATH:
nix run github:krscott/framewisp -- --agent-skill
```

This prints the bundled [skill body](framewisp/SKILL.md) as plain Markdown and
exits. It needs no session or display and does not start an app.
The skill also covers [delegating repeated GUI interactions](framewisp/SKILL.md#delegate-repeated-interactions),
with model choice and observation method left to the main agent.

## Try it

Apps started with `run` use a private display and run as the invoking user,
with the file and account access allowed by the surrounding environment.
The private display does not restrict that access.

For known targets with an accessible outcome, batch the inputs and a bounded
check. Use screenshots to discover unknown pointer coordinates and to check
appearance, layout, canvas content, or controls missing from accessibility.
Accessible bounds are window-relative toolkit units, not necessarily display
pixels. Inspection cost and coverage vary by app.

After installation, start a fresh demo app session in the first terminal:

```sh
check_dir=$(mktemp -d /tmp/framewisp-check.XXXXXX)
cd "$check_dir"
framewisp demo run -- framewisp-demo
```

Wait for `Session ready:` and keep that process running. The app may still be
drawing. In a second terminal, change to the working directory chosen in the
first terminal, then create and run this batch:

```sh
check_dir=$(pwd)
cat > check.json <<'JSON'
{
  "steps": [
    {"check": "wait", "timeout": 5, "condition": {"role": "text box", "field": "text", "equals": ""}},
    {"action": "click", "x": 120, "y": 100},
    {"action": "type", "text": "HelloGUI", "interval": 0},
    {"action": "key", "chord": "Return"},
    {"check": "wait", "timeout": 5, "condition": {"role": "label", "name": "Entered:", "field": "text", "equals": "Entered: HelloGUI"}}
  ],
  "failure_screenshot": {"path": "check-failed.png"}
}
JSON
framewisp demo batch --file check.json
```

The first wait checks that the fresh demo app's empty entry is accessible before
clicking its known coordinates. `interval: 0` removes deliberate typing pauses;
use paced typing for demonstrations or timing-sensitive behavior. The final wait
checks for `Entered: HelloGUI`. Read `status: "completed"` and `verified: true` in
the JSON. This verifies the requested accessible conditions, not appearance or
every app effect. Successful input without checks has `verified: null`.

To try failure, repeat with a fresh demo app session and working directory, changing
only the last `equals` to `"Entered: Wrong"`. The batch exits 1 with
`status: "failed"`, `verified: false`, `failed_phase: "check"`, and `failed_index: 4`.
Read `error` and `results[4].observation` for the last accessible result and its
diagnostics. Open the failure PNG listed in `artifacts`, or read
`failure_screenshot_error` if that screenshot failed. Earlier input remains in the app;
inspect its state before deciding what to do next. The fresh working directory
ensures the failure screenshot uses a new filename.

No success screenshot needs inspection. For visual evidence or an accessibility
gap, capture a PNG and open it, or have the agent use its image-viewing tool.
Choose a delay when intentionally allowing time for rendering or an animation:

```sh
framewisp demo screenshot --delay 0.3 "$check_dir/visual.png"
```

Stop the session when finished:

```sh
framewisp demo stop
```

The primary path uses three CLI invocations (run, batch, stop) and zero images
inspected. The optional visual fallback adds one screenshot and image inspection.
Ctrl+C in the first terminal or SIGTERM to the runner also stops it. An agent can
keep the foreground runner alive through its shell tool while sending the batch.

The installed package supplies the display and input tools. You can also use
these commands inside `nix develop` when working on the source.

## Commands

Every command takes a session name or the path of a session directory before the subcommand: `framewisp SESSION COMMAND ...`.
Use a bare name such as `browser` or `demo` by default. Names resolve to
`.framewisp/NAME` in the project. Inside Git, the project is
the worktree root, so commands from its subdirectories agree. Separate worktrees
have separate session directories. Outside Git, the project is the current working directory.
Symlinked project paths resolve to the same canonical path. Git must be installed
(it is included in the Nix package).

Starting a named session creates `.framewisp` with a `.gitignore` that hides it from
Git (R-SESSION-8). `git clean -dx` still deletes it, so stop named sessions first. In a
project you cannot write, give a path instead of a name.

Explicit paths such as `/tmp/framewisp-demo`, `./browser`, and `sessions/browser`
resolve as ordinary paths; relative ones use the current directory. A bare name
never resolves to `./NAME` (R-SESSION-3). Empty
names and `.`/`..` are invalid (R-SESSION-4); use `./` or `../` to explicitly
select those directories. Names over 255 bytes are also invalid (R-SESSION-4).

Agents in the same project must choose distinct names to avoid sharing a session.
Both `run` and user-started `attach` print the resolved session directory at
startup. Use that explicit path to send session commands from another project.
`TMPDIR` does not affect names (R-SESSION-7), so they work across `nix develop` shells.
A headless session's runtime directory, which holds its sockets, is under `TMPDIR`
when that is a writable directory, normally `/tmp` otherwise. Startup checks the
108-byte Unix socket limit, including the terminating NUL, and asks for a shorter
`TMPDIR` if needed. Cleanup and recovery use the runtime directory path in the
recovery journal, even when `TMPDIR` changes. If the journal is unreadable, the manual steps
recovery prints assume the current `TMPDIR`.
Project scoping does not change sandbox socket permissions. `--stop-sharing`
remains session-independent.

| Command | Behavior |
| --- | --- |
| `teach DIRECTORY --goal TEXT` | Capture a lesson of the user performing a task on one desktop monitor into a new directory, without keyboard or pointer access. |
| `teach-note TEXT` | Add a timestamped explanation to an active teaching session. |
| `run [--real-env] [--width W] [--height H] [--record FILE] [--console] [--console-position POSITION] [--console-size PIXELS] [--console-cell-scale FACTOR] [--pointer-captions all\|modifiers] [--key-captions all\|non-text] [--compact] [--no-click-pings] -- APP [ARGS...]` | Start the display, optional recording, and app; stay in the foreground. |
| `attach [--low-latency]` | Share one monitor for continuous viewing, screenshots and desktop input. Stay in the foreground. |
| `--stop-sharing` (no session) | Emergency stop for whichever session is sharing your desktop; leave your apps running. |
| `record-start [--console] [--console-position POSITION] [--console-size PIXELS] [--console-cell-scale FACTOR] [--pointer-captions all\|modifiers] [--key-captions all\|non-text] [--compact] [--no-click-pings] FILE` | Start a clip in the running session. |
| `record-stop` | Finalize the clip without stopping the app; print its measured summary as JSON. |
| `status` | Query the live headless runner and print app, display, and recording state as JSON. |
| `inspect --json [--role ROLE] [--name TEXT] [--text TEXT]` | Query a bounded set of accessible controls in a headless session. |
| `stop` | Stop the headless session and wait for cleanup and finalization of any clip. |
| `recover` | Recover a session directory after its session's runner and supervisors exit, preserving logs. |
| `screenshot [--delay SECONDS] [--region X Y WIDTH HEIGHT] [--json] PATH` | Write a full-resolution PNG. Replaces an ordinary file, but rejects the active recording's clip destination. Headless sessions support crops and JSON origin, dimensions, display size, path, and screenshot time. Attached sessions report path, dimensions and geometry generation with `--json`. Default delay: 0. |
| `batch --file FILE` | Execute a JSON list of steps in a headless session, optionally take a screenshot, and print ordered results and timing. |
| `move [--move-duration SECONDS] X Y` | Move the pointer without pressing any button. Headless movement takes 0.3 seconds by default. |
| `scroll [--move-duration SECONDS] X Y DIRECTION [--ticks N]` | Move to the pane, then send wheel ticks; directions: up, down, left, right. |
| `click [--move-duration SECONDS] [--button left\|middle\|right] [--count 1\|2] [--modifier NAME] [--modifier-lead SECONDS] X Y` | Move the pointer and click (default: one left click). Coordinates start at the top left. |
| `drag [--move-duration SECONDS] [--button left\|middle\|right] [--modifier NAME] [--modifier-lead SECONDS] [--duration SECONDS] X1 Y1 X2 Y2` | Move to the start, then hold the chosen button while moving along a straight path (default: left, 0.4 seconds). |
| `type [--private] [--interval SECONDS] TEXT` | Send printable Unicode with a pause between characters (default: 0.08 seconds). |
| `key [--private] [--hold SECONDS] [--modifier-lead SECONDS] CHORD` | Press one or more keys, with optional Ctrl, Shift, and Alt modifiers, hold them (default: 0.05 seconds), then release them. |

The automated tests cover the bundled demo app on Wayland and Xwayland. Swell Foop 50.0 and
KolourPaint 26.04.3 have also been tested manually as Flatpaks (see below).
Attaching to an X11 desktop without RemoteDesktop and ScreenCast portals, such as
most standalone window managers, and apps that need a real GPU are outside this MVP.
Vulkan and OpenGL apps draw on the CPU (see [Graphics drivers](#graphics-drivers)).

Clipboard forwarding between VNC clients and the session is disabled. The app
can still use Ctrl+C/Ctrl+V and primary selection. Framewisp's Nix package patches
wayvnc to disable forwarding independently of keyboard and pointer input, avoiding
the clipboard-offer crash described in [#30](https://github.com/krscott/framewisp/issues/30).

The display defaults to 1280 by 720 pixels. Set `run --width 1600 --height 900`
for more room. Screenshots and input use those pixel dimensions, with `(0, 0)`
at the top left. Width and height are positive integers (R-INPUT-3); recording also
requires both to be even (R-REC-2), because the recorder crops odd dimensions.

`Session ready:` means the display and input sockets exist and the app's
process has started. The app may still be drawing its first frame. A screenshot
captures the current display; it does not wait for the app to finish responding
to input automatically. Prefer a [bounded check](docs/checks.md) for
a known accessible result. For visual-only changes such as animations, choose
a delay before capture:

```sh
framewisp demo screenshot --delay 0.5 /tmp/after.png
```

The delay accepts finite, nonnegative seconds, including fractions. It defaults
to zero and does not count toward the capture process's ten-second timeout.
Capture again when necessary.

## Demo app controls

`framewisp-demo` includes controls for every input command. The demo app uses bundled DejaVu Sans 11 to keep its control positions stable. At the default
1280x720 session size, use these targets:

| Interaction | Target and result |
| --- | --- |
| Type, Return, Ctrl+A, Shift+arrows | Entry near `(120, 100)`; Return displays `Entered: TEXT`. |
| Click | Apply near `(120, 170)` displays `Applied: TEXT`; the option near `(54, 266)` toggles. |
| Double-click | A word in the entry, for example `(80, 100)` after typing `alpha beta`; replacement typing changes only that word. |
| Right-click | The entry opens GTK's text menu. Select All followed by BackSpace clears the entry. |
| Move / hover | Move to `(150, 266)` and capture with `--delay 1` to see the option's tooltip. |
| Drag | Move the slider from `(147, 382)` toward `(350, 382)`; its number changes. The entry also supports selection drags and Shift-click. |
| Key | Space toggles a focused option; arrow keys adjust the focused slider. Tab and Shift+Tab move between controls. |
| Scroll | At `(700, 250)`, scroll down/up or right/left. Row/column labels and the `Scroll: x=... y=...` label show the position. |
| Reset | Click `(700, 513)` to clear text, turn the option off, restore the slider to 25, scroll to the origin, and focus the entry. |
| File dialogs | Click Save text near `(815, 567)` to save the entry's text to a file, or Open text near `(585, 567)` to load a file into the entry. See [File dialogs](#file-dialogs). |

Coordinates apply to the packaged demo app in the default headless session. Inspect a
screenshot when using a different window size, desktop theme, or display scale.
Use `--duration` for paced drags, `--interval` for paced typing, and screenshot
`--delay` when a tooltip or scroll animation needs time. The demo app logs resulting
widget state to `app.log`; screenshots show the same values. Run `framewisp-demo`
directly to use these controls on your desktop.

## Teach an agent with a lesson

To show an agent a task in an app on your normal desktop, run this yourself in a
desktop terminal:

```sh
framewisp teaching teach ./customer-lesson --goal 'Update a customer and verify the saved changes'
```

Choose a new lesson directory. Read the instructions, type `TEACH`, and select
one monitor in the desktop's screen sharing dialog. Teaching requests no keyboard or
pointer access; the teaching session refuses agent mouse and keyboard commands.
It prints `Teaching session ready:` once it saves its first frame. Perform the task normally, then
stop with Ctrl+C in the teaching terminal. Your apps keep running. The sharing
indicator and `framewisp --stop-sharing` can also stop capture.

You or the agent can add explanations from another terminal during the teaching session:

```sh
framewisp teaching teach-note 'The customer name is an input; verify the saved address before finishing.'
```

The lesson contains `lesson.json` with the goal and completion status,
`video.webm` with the silent video and cursor, `frames/` with roughly one PNG
frame per second, and `timeline.jsonl` mapping frames and notes to capture
times in seconds. The agent can study the frames directly, even while the teaching session runs,
and extract additional frames from the video for fast interactions. Notes,
frames, and video are unredacted. Teaching does not capture physical key events,
audio, or clipboard contents; explain shortcuts and choices in notes.

Ask the agent to turn the lesson into a procedure with variable inputs
and outcome checks, clarify uncertain steps, and try it on a fresh example.
Framewisp supplies the lesson; your agent writes the procedure. A `capturing`
status after the process exits means capture was interrupted; `failed` includes
an error. A partial lesson keeps what it saved. See the
[agent guide](framewisp/SKILL.md#learn-from-a-lesson) for the full
workflow.

## Python client

In the development shell, use one Python process to click and take screenshots
of an existing session. Pass its directory, such as `.framewisp/demo` for the
named session `demo` at the project root.

```python
from pathlib import Path

from framewisp.client import Client

client = Client(Path(".framewisp/demo"))
client.click(120, 100)
client.screenshot(Path("after.png"))
```

`click` sends one left click with the CLI's default pointer movement.
A successful click means the input was sent. The app may still be painting,
so check the PNG before deciding what to do next. Clicks, screenshots and new subscriptions recheck
session metadata. A client follows headless sessions started in the same directory.
It refuses to switch into or out of a desktop share or follow a replacement
share. Create a new client for a new share. Teaching sessions allow only
screenshots. Clicks and desktop screenshots have a 15-second socket timeout.
On a session failure, catch `framewisp.errors.SessionError`. A failed click
may already have reached the app, so avoid automatically retrying it. When an
attached session blocks an action, its `blocked` attribute gives the
`action_state` and `retry_after` seconds, or `None` when it depends on the
user.

See the [click latency benchmark](docs/input-latency.md#click-to-visible-change)
to compare the client with separate CLI invocations.

### Observe a headless or attached session

Use `Client.stream()` to follow changes while input runs. Capture begins with
the first subscription and stops when the last one closes. Teaching sessions
refuse subscriptions. This example uses a headless session.

```python
with client.stream() as stream:
    before = stream.latest()
    client.click(120, 100)
    frame = stream.after(before, timeout=1.0)
    if frame is not None:
        offset = 100 * frame.stride + 120 * 4
        blue, green, red = frame.pixels[offset : offset + 3]
```

`latest()` can return the same frame repeatedly. `after(frame)` waits for a
later sequence on this subscription. In headless sessions, `captured_after(timestamp_ns)` waits for
a presentation strictly later than a `time.monotonic_ns()` reading. Either
wait returns the newest qualifying frame, skipping intermediate frames, or
`None` on timeout. Timeouts are in seconds. Use zero to poll. An omitted
timeout can wait indefinitely on an idle display. Check the pixels for the
expected result before assuming an action succeeded.

`frame.pixels` is a read-only BGRx memoryview. Even a retained slice keeps the
full frame alive after shutdown. Release old views when done.
`frame.cursor_may_be_embedded` is true on attached displays and once headless
recording starts. Cursor pixels can remain after recording stops.

Attached frames have `captured_ns=None`. The runner knows when it received
the sample, but the portal provides no reliable presentation time.
`captured_after()` raises `ValueError` on these streams. Check dimensions on
each frame before indexing pixels. Use `client.click(x, y, geometry_generation=before.geometry_generation)`
for targets chosen from an attached frame. A missing generation disables guarded clicks.

Open another subscription for concurrent reads. Overlapping requests and
unrelated frame references raise `ValueError`. Calling `stream.close()` from
another thread interrupts a wait. Closure and transport failures raise
`SessionError` on reads. Open a fresh subscription for a replacement session.
See the [wire protocol](docs/display-stream.md) for limits and frame metadata.

## Attach to an existing desktop

Use this when an app is already running on your desktop and you want an agent to
inspect its current state. Tested desktops are COSMIC on Wayland and GNOME 42 on
Xorg (X11); see [verification](docs/sharing-indicator.md). Your desktop
must provide the RemoteDesktop and ScreenCast portals; framewisp supplies its own
capture tools through the Nix package.

Before sharing, configure a desktop shortcut that runs:

```sh
framewisp --stop-sharing
```

In COSMIC Settings, open **Input devices > Keyboard > Keyboard shortcuts** and add
custom shortcuts with that command for both Ctrl+Alt+Escape and
Ctrl+Alt+Shift+Escape. The second binding lets physical Ctrl+Alt+Escape stop
sharing while framewisp holds Shift for a gesture. Use the absolute path to
the installed `framewisp` executable if your desktop does not have it on PATH.
The same bindings work for every session. Only one desktop share can be active
at a time.
Verify the shortcuts appear in the saved list. On the tested COSMIC version,
the custom-shortcut form displayed the chord without saving it. The equivalent
entries in `~/.config/cosmic/com.system76.CosmicSettings.Shortcuts/v1/custom` are:

```ron
(
    modifiers: [Ctrl, Alt], key: "Escape",
    description: Some("framewisp-stop-sharing"),
): Spawn("framewisp --stop-sharing"),
(
    modifiers: [Ctrl, Alt, Shift], key: "Escape",
    description: Some("framewisp-stop-sharing-held-shift"),
): Spawn("framewisp --stop-sharing"),
```

Close Settings before editing that file. Add the entries inside its existing
outer braces, keeping your other bindings.

GNOME binds both chords to `cycle-panels` by default. Clear those defaults and add
the bindings. This replaces your custom-shortcut list, so first check that
`gsettings get org.gnome.settings-daemon.plugins.media-keys custom-keybindings`
is empty, or add these paths to the list it prints:

```sh
wm=org.gnome.desktop.wm.keybindings
keys=org.gnome.settings-daemon.plugins.media-keys
path=/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings
gsettings set $wm cycle-panels "[]"
gsettings set $wm cycle-panels-backward "[]"
gsettings set $keys custom-keybindings "['$path/fw-stop-sharing/', '$path/fw-stop-sharing-shift/']"
for entry in "fw-stop-sharing <Control><Alt>Escape" "fw-stop-sharing-shift <Shift><Control><Alt>Escape"; do
  gsettings set "$keys.custom-keybinding:$path/${entry%% *}/" name "${entry%% *}"
  gsettings set "$keys.custom-keybinding:$path/${entry%% *}/" command "framewisp --stop-sharing"
  gsettings set "$keys.custom-keybinding:$path/${entry%% *}/" binding "${entry#* }"
done
```

Sharing starts only from an interactive terminal on the user's desktop
(R-ATTACH-1):

```sh
framewisp /tmp/debug-app attach
```

For faster feedback, use `attach --low-latency`. Throughout the share, each
`click` waits 5 ms instead of 50 ms between moving the pointer and pressing
the button. If clicks land at the previous pointer position, stop sharing
and attach again without the flag. Drag, scroll and modifier timing stay
unchanged.

While a display stream is open, the flag also asks PipeWire for a 1/60 second
scheduling interval for all readers. Actual timing depends on the desktop.
This can substantially increase CPU use even on a static screen. One-shot
screenshots keep their usual timing.

Read the instructions and type `ATTACH` to confirm your stop bindings are configured
and you understand the access. Then approve keyboard/pointer access and select one
monitor in the desktop dialog.
Keep that terminal open. Do not background or suspend the command. Agents must ask
the user to run it, never allocate a terminal to bypass the startup check. The
terminal check prevents accidental agent startup; it is not a security boundary
against programs running under the same user account.

Other processes with access to the attached session's metadata and command
socket can send input and continuously view the selected monitor and cursor.
Stopping prevents further delivery. Readers can keep pixels already delivered.
Portal approval grants the desktop share to the
attached session; it does not authenticate a particular agent.

Wait for `Attached:`. An agent running under the same user account can now use
another terminal:

```sh
framewisp /tmp/debug-app screenshot /tmp/current.png
framewisp /tmp/debug-app click 400 300
framewisp /tmp/debug-app type 'Hello'
```

Coordinates refer to pixels in the selected monitor's screenshot. Input shares
your live pointer and keyboard focus. Keyboard input goes to the focused app,
even if that app is on another monitor. Screenshots include everything visible
on the shared monitor.

Use the original PNG pixels even on scaled desktops. Framewisp measures the
frame on each screenshot and verifies dimensions before every pointer command.
While streaming, it checks the live source. Otherwise each pointer command
includes capture startup and a 100 ms wait for the latest frame.
It converts both axes to the portal's coordinates, including during drags.
To guard against a change between observing and acting, take a screenshot
with `--json` and pass its `geometry_generation` to `move`, `click`, `scroll`
or `drag` with `--geometry-generation NUMBER`. In Python, pass the value
returned by `client.screenshot(path)` to `client.click(x, y, geometry_generation=value)`.
Passing `None` explicitly refuses the click. Omit the keyword for an unguarded click.
A stale generation means you need a fresh screenshot and new targets.

A null generation (`None` in Python) means attached pointer input is unavailable.
Screenshots and keyboard commands still work. The portal supplies input
dimensions only at startup. After a detected change to any monitor's layout
or scale, stop sharing and attach again to refresh them.

Once sharing becomes active, framewisp registers a sharing indicator with the
label "framewisp desktop share is active" and a "Stop sharing" menu item. Open
its menu to end the desktop share. Supported tray hosts are KDE Plasma, COSMIC's status area,
and GNOME with an enabled StatusNotifierItem/AppIndicator extension (for example,
AppIndicator and KStatusNotifierItem Support). Framewisp uses its existing Gio
runtime dependency; no root access or extra indicator library is required.
The desktop controls indicator placement, overflow, panel auto-hide, and visibility.
Registration does not guarantee a visible sharing indicator. If no compatible host is available,
the terminal reports that the indicator is unavailable and gives the shortcut
and Ctrl+C stop methods. Keep the emergency shortcuts configured even with a sharing
indicator: its menu requires a responsive runner. The indicator disappears when the
session ends, and framewisp registers a new one for the next attached or teaching session.
See [sharing indicator verification](docs/sharing-indicator.md) for setup and verification status.

Stop a session with Ctrl+C in its terminal. Loss of the controlling terminal,
pressing Ctrl+Z, or portal revocation also ends the desktop share. Detaching from tmux
or screen can leave that terminal and the session's runner running, so press Ctrl+C in
the session's terminal before disconnecting from a terminal multiplexer. Ctrl+Alt+Escape
runs `framewisp --stop-sharing`, the emergency stop for whichever session is sharing. If the
runner crashes or is killed, its private portal connection and capture handles
close with it. The stop command escalates to killing an unresponsive runner
after three seconds. This allows lessons to finalize. It uses Linux
6.5 or newer to identify the process holding the socket safely.
Locking the screen, switching to another user or virtual terminal, logging out
or suspending the computer also ends the desktop share, as reported by
systemd-logind. Framewisp watches the login session of the attach terminal, or
the user's only graphical login session when the terminal runs outside one,
and losing contact with logind during the share ends it too. When framewisp
cannot tell which login session that is, as for an ssh login, the terminal says
that locking will not stop the share, though suspending still does. When logind
is unavailable, the terminal says that neither will stop the share. Desktops
that lock without telling logind go unnoticed; on COSMIC, framewisp also
checks the locker's lock file.
Disconnecting cancels ongoing input and releases framewisp's held keys and buttons. Your app stays
open in its current state. Reconnecting requires running `attach` and approving
the dialog again. Test your binding before handing control to an agent.

While the agent holds Shift, Ctrl+C in the attach terminal arrives as
Ctrl+Shift+C, which many terminals treat as copy. Use the Shift shortcut or the
sharing indicator instead.

To hold the agent off without ending the desktop share, press Enter in the
attach terminal or choose "Suspend actions" in the sharing indicator. Framewisp
cancels the action in progress, releases the keys and buttons it holds, and
refuses agent input until you press Enter again or choose "Resume actions".
Agents can still take screenshots and stream, and every stop method still works.
Only Enter on an empty line resumes, and only 2 seconds after the suspension
and any earlier line in that terminal, so a repeated or held Enter cannot
resume actions. Input typed before `Attached:` is ignored, and from then until
the share ends Ctrl+S does not pause that terminal's output. The terminal
announces each change, and the indicator's icon and menu show whether actions
are enabled or suspended. Agents have no command to resume actions.

On GNOME on Xorg, and on COSMIC on Wayland if an administrator has installed the
[activity service](docs/activity-service.md), framewisp watches for your own
keyboard, mouse and touch input from when you approve the share until it ends.
Using the desktop pauses agent actions until you stop for 5 seconds; using it
for 15 seconds, or three times within a minute, suspends them until you resume.
Typing a command or a prompt to your agent on that desktop counts too.
After you approve the share or resume actions, they start once you release
every key and button and stop for 1 second. Framewisp does not log which keys
or buttons you use, or where you point. If it loses track of your input during
the share, it stops sharing. See [physical input](docs/physical-input.md) for
what it cannot detect.

On other desktops, or when it cannot watch the desktop you are sharing, the
terminal says before `Attached:` that your input will not pause actions, and
why. Suspend actions yourself before you work on the shared desktop. Keep the
emergency shortcuts configured either way.

### X11 desktops

On X11 the portal dialog asks for consent but is not a permission boundary. Any
program running as you can read the desktop display and send input through the X display
without it. GNOME on Xorg shows no screen-sharing indicator of its own, so the
framewisp sharing indicator is the visible sign of sharing. Its dialog leaves remote
interaction off until you switch it on; attach fails without it.

GNOME's X11 backend leaves keys and buttons held when sharing ends. Attach
therefore starts a release helper, which takes no screenshots and does not use
the portal. When the runner exits, however it exits, the helper releases every key and button
held by the X server's test input device, which only injected input uses. Your
physical keyboard and mouse are unaffected. Attach refuses to start on X11
without `DISPLAY` or a working `xdotool`; the Nix package provides `xdotool`.

Whether a desktop share on Wayland covers X11 apps running through Xwayland
has not been verified yet; see [verification](docs/sharing-indicator.md).

Attached sessions support screenshots and input commands, including input logs.
Keyboard shortcuts currently assume a US keyboard layout.
Attached and teaching sessions cannot record; clips come from headless sessions only.

## Hover feedback

Move over a control, then allow time for its tooltip to appear:

```sh
framewisp paint move 510 50
framewisp paint screenshot --delay 1 /tmp/tooltip.png
```

`move` sends no button presses. Coordinates start at the display's top left.
The app decides what hover feedback to show and when.

Headless `move`, `click`, `scroll`, and movement to a drag's start use a straight
path with gentle acceleration and deceleration over 0.3 seconds by default,
whether recording is active or not. `--move-duration SECONDS` changes that time;
`0` moves immediately. Values are finite, nonnegative, and at most 300 seconds (R-INPUT-3).
The runner tracks the last pointer position it sent across commands and batches,
including drag movement and cancelled movement. The first pointer action positions
immediately because its starting position is unknown. An unchanged tracked
position adds no movement delay. Coordinates beyond the display clamp to its
edge. Movement by apps or other clients does not update this tracking, so the
next animation may jump to the tracked position
before continuing to its target. Tracking works during recording without a
compositor patch or cursor query.
Attached sessions retain immediate positioning and reject `--move-duration`.

```sh
framewisp paint click 500 400 --move-duration 0.6
framewisp paint move 510 50 --move-duration 0
framewisp paint drag 100 100 500 300 --move-duration 0.3 --duration 1
```

For drags, `--move-duration` controls the approach to the start and `--duration`
controls movement while holding the button. Double-click spacing and wheel ticks
keep their existing timing. Batch actions use `move_duration` with the same
default; it counts toward the batch's 300-second pacing limit.

## Mouse buttons and double-click

Choose the mouse button and click count:

```sh
framewisp paint click --button right 500 400
framewisp paint click --button middle 500 400
framewisp paint click --count 2 500 400
```

`--button` accepts `left` (default), `middle`, or `right`. `--count` accepts
`1` (default) or `2`. Two clicks use the same connection and position, with a
0.1-second pause between them. Every click presses and releases the chosen
button. The app's settings and the control under the pointer determine how it
responds. Plain `click X Y` still sends one left click.

The runner sends input through one persistent connection for the session. It
serializes concurrent commands, including Unicode typing. This keeps the
keyboard and pointer available between commands, so Qt context menus remain open
for a later screenshot or click. Disconnecting an input CLI cancels its queued
or running action and releases held keys/buttons before the next action. Status
and stop remain available during paced input. Connection failures stop the session
without replaying input; restart the session before trying again.

## Batch known actions

The primary example above batches input and checks an accessible outcome.
For a visual-only outcome, save known inputs and an optional final screenshot as `visual-check.json`:

```json
{
  "steps": [
    {"action": "click", "x": 120, "y": 100},
    {"action": "type", "text": "HelloGUI", "interval": 0},
    {"action": "key", "chord": "Return"}
  ],
  "screenshot": {"path": "/tmp/result.png"}
}
```

```sh
framewisp demo batch --file visual-check.json
```

The headless runner validates the complete sequence, then executes it without
interleaving other clients' input, including during the screenshot. Defaults match the
individual commands. `interval: 0` removes deliberate typing pauses; explicit
pacing remains available. An optional screenshot `delay` waits before capturing.
Relative screenshot paths use the CLI's working directory. Use a new filename in an
existing directory. The PNG appears only after successful capture.

The CLI prints structured results, timing, completed-step count, and artifact
paths. This input-and-screenshot example returns `verified: null`; inspect its PNG
before claiming visual success. On runtime failure it exits with status 1 and reports the zero-based
`failed_index` and `failed_phase`. A failed final `screenshot` has a null failed index;
a failed `failure_screenshot` keeps the original failure's phase and index and adds
`failure_screenshot_error`.
Execution stops at that point; completed inputs cannot be rolled back, and even
the failed step may have sent partial input. Never replay a failed batch without
inspecting the app first. Disconnecting cancels queued or remaining work and
releases held input. A missing reply leaves completion uncertain; consult the app
and per-action input log. A screenshot does not prove the app has finished processing.

Batches require 1 to 256 steps, at most 16,384 typed characters and 10,000 scroll
ticks, and at most 300 seconds of requested pacing and check deadlines. File and wire request sizes
are limited to 1 MiB each. Each step is an action (`"action"`: `move`, `click`,
`drag`, `scroll`, `type`, or `key`) or a check (`"check"`: `wait`, `assert`, or
`baseline`); the screenshot is separate. No attached sessions, loops, lifecycle
commands. Checks support known accessible text, name, value, and checked/enabled
state. Checks keep conservative traversal defaults. For larger trees, set
`"limits": {"max_nodes": 1024, "max_depth": 16, "timeout": 5}` on each
`baseline`, `wait`, or `assert` step. The step's own `timeout` remains the total
deadline; partial observations never verify state (R-CHECK-1). See [checks](docs/checks.md) for waits, assertions,
transition baselines, and failure screenshots. See the [agent skill](framewisp/SKILL.md#batch-known-actions)
for the schema and error handling, and [batch measurements](docs/batch-latency.md)
for complete CLI timings with app acknowledgements.

## Pointer gestures with modifiers

Clicks and drags accept `--modifier ctrl`, `--modifier shift`, or
`--modifier alt`. Names are case-insensitive. Repeat the option to combine
different modifiers; duplicates are rejected.

```sh
framewisp drawing click --modifier shift 480 330
framewisp drawing drag --modifier ctrl 310 330 410 330
framewisp drawing drag --button right 300 300 500 300
```

Modifiers stay pressed for the entire gesture, then release in reverse order
on the same connection. They do not remain held for the next command. Drags
accept the same left, middle, and right button choices as clicks. The app
decides what each combination does.

## Scrolling

Move the pointer to the pane you want to scroll, then send wheel ticks:

```sh
framewisp paint scroll 500 400 down --ticks 3
framewisp paint scroll 500 400 up --ticks 3
```

Directions are `up`, `down`, `left`, and `right`. The tick count is a positive
integer (R-INPUT-3) and defaults to one. Ticks are discrete, not pixels; the
widget under the pointer determines how far content moves. Each tick presses and
releases its wheel button. All ticks use one connection, with no buttons left
held. There is no smooth scrolling or momentum control.

## Keyboard shortcuts

Use `key` for a chord: one or more keys, with optional modifiers:

```sh
framewisp demo key Ctrl+a
framewisp demo type 'Replacement text'
framewisp demo key Shift+Left
framewisp demo key Escape
framewisp paint key Ctrl+z
framewisp paint key Ctrl+Shift+z
framewisp paint key Ctrl+s
```

Accepted keys are `a` through `z`, `0` through `9`, `Space`, `Return`, `Tab`,
`BackSpace`, `Escape`, `Delete`, `Left`, `Right`, `Up`, `Down`, `Home`, `End`,
`Page_Up`, `Page_Down`, and `F1` through `F12`. Prefix them
with any combination of `Ctrl+`, `Shift+`, and `Alt+`, each at most once.
Names are case-insensitive: `Ctrl+A` and `ctrl+a` mean the same shortcut.
Letter case does not add Shift; use `Shift+a` to send a capital A, or `type`
to enter literal text.

ASCII punctuation accepts literals and X keysym names: `comma`, `period`, `slash`,
`minus`, `equal`, `semicolon`, `apostrophe`, `bracketleft`, `bracketright`,
`backslash`, `grave`, `exclam`, `quotedbl`, `numbersign`, `dollar`, `percent`,
`ampersand`, `parenleft`, `parenright`, `asterisk`, `plus`, `colon`, `less`,
`greater`, `question`, `at`, `asciicircum`, `underscore`, `braceleft`, `bar`,
`braceright`, and `asciitilde`. For example, `key Ctrl+comma` and `key 'Ctrl+,'`
send the same Preferences shortcut. Use `key Ctrl+plus` or `key 'Ctrl++'` for
Ctrl with `+`; `Ctrl+` alone is incomplete. Quote literal shell metacharacters.
Shift selects the US-layout shifted symbol: `Ctrl+Shift+comma` sends Ctrl+`<`.
Shifted punctuation names and literals imply Shift, so `Ctrl+less` also sends
Ctrl+`<`. Attached sessions use their documented US-layout keycodes.

Each command presses the modifiers, then the keys in the order written, holds
them all, and releases them in reverse order on the same connection. Nothing
remains held for the next command. Unknown keys and malformed combinations are rejected
before connecting. Shortcut behavior depends on the focused app and control.

### Hold keys

`key` holds its chord for 0.05 seconds, long enough for a game or emulator that
reads the keyboard once per frame at 30 fps or more. Use `--hold SECONDS` to hold
it longer, and join several keys with `+` to hold them together (R-INPUT-7):

```sh
framewisp game key x
framewisp game key --hold 2 z+Right
framewisp game key --hold 0 Return
```

`--hold 0` releases immediately. Use it for a shortcut that quits the app,
because an app that exits during the hold can make the command or batch step
fail. Add `--modifier-lead 0` when the shortcut has modifiers, such as
`key --hold 0 --modifier-lead 0 Ctrl+q`, since the lead also waits after the
keys come up. The modifier then goes down with the key, which an app that reads
input once per frame can miss. The maximum is 300 seconds. In a batch, set
`"hold"` on the `key` step; it counts toward the batch's 300-second pacing limit.
A chord names each physical key once, so `a+a` and `1+exclam` are rejected. Keys
held longer than the keyboard's repeat delay can repeat, as on a real keyboard.
No other input runs during a hold, so one key cannot be tapped while another
stays held. Attached sessions accept the same options.

### Modifier lead

`key`, `click`, and `drag` press their modifiers 0.05 seconds before the rest of
the input and release them 0.05 seconds after it (R-INPUT-9). An app that reads
input once per frame then sees the modifier already held, as when a person
presses Shift first. Without the lead, Dolphin reads `Shift+F8` as F8 (load
state) as well as Shift+F8 (save state). Use `--modifier-lead SECONDS` for an app
with a slower frame, or `--modifier-lead 0` to send everything together. In a
batch, set `"modifier_lead"` on the step; with modifiers, twice the lead counts
toward the pacing limit. The maximum is 300 seconds.

## Record a session

Add `--record` before the app command to save a silent MP4:

```sh
framewisp demo run --record /tmp/demo.mp4 -- framewisp-demo
```

Recording starts before the app launches. You can also start and stop individual
clips after setting up the app:

```sh
framewisp demo record-start /tmp/first.mp4
framewisp demo type 'First demonstration'
framewisp demo record-stop
# Change the app's state, then record another clip.
framewisp demo record-start /tmp/second.mp4
framewisp demo type 'Second demonstration'
framewisp demo record-stop
```

`record-start FILE` returns when capture is ready. `record-stop` returns after the
MP4 is finalized and playable, leaving the app running. It can also stop a clip
started with `run --record FILE`. Only one recording can be active at a time;
starting another or stopping when none is active reports an error.

On success, `record-stop` prints JSON with the clip's `path`, `duration_seconds`,
`width`, `height`, and `size_bytes`. Framewisp uses ffprobe and the completed file
to measure these values after finalization; duration is not a wall-clock estimate.
`duration_seconds` is `null` for a clip with no measurable duration, such as one
stopped before it encoded a frame. Such a clip skips overlays, the console
panel, and compaction. `width` and `height` are also `null` when the clip has no
video stream.

Clips are silent H.264 MP4 files at 30 fps and the session's display size,
plus the console panel when `--console` is enabled, 640 pixels of width by default.
Recording requires even width and height (R-REC-2). An existing file at the
clip destination is never overwritten (R-REC-1). The clip does not appear there
until it is finalized. Until then, framewisp records to a hidden
`.framewisp-clip-*` directory beside it, so the clip destination's directory must be writable and
on a filesystem with hard links, such as ext4, btrfs, xfs or tmpfs. vfat and exFAT are rejected
when the clip starts (R-REC-19).

If the recorder fails to finalize, the incomplete clip stays in the hidden
directory, and the error names it.

The session runner manages the recorder and finalizes
an active clip on normal app exit, Ctrl+C, or SIGTERM (R-REC-3). A recorder failure stops the session;
an invalid `record-start` request or failed `record-start` leaves the app running.
The recorder writes diagnostics to `recorder.log`, replaced for each clip.
Keep the runner alive until shutdown completes so it can finalize the MP4.
The development shell includes FFmpeg for video inspection.

Add `--console` to show the launched app's combined stdout/stderr in a console
panel, a scrolling text strip on the right and 640 pixels wide by default:

```sh
framewisp demo run --record /tmp/startup.mp4 --console -- framewisp-demo
# Or capture a later clip, with or without input captions:
framewisp demo record-start --console /tmp/console.mp4
framewisp demo record-stop
# Or place a 200-pixel console panel under the GUI:
framewisp demo record-start --console --console-position bottom --console-size 200 /tmp/below.mp4
framewisp demo record-stop
```

`--console-position` takes `left`, `right`, `top`, or `bottom`. `--console-size`
sets the console panel's width for `left` and `right` and its height for `top` and `bottom`;
the other dimension follows the GUI. The size must be even, and the console panel must hold
at least 20 text columns and 3 text rows, so at least 312 pixels wide and 118 tall,
including the dimension that follows the GUI.
Printable ASCII always fits its cells. Some other scripts draw larger than the
console font: Thai, Devanagari and Vietnamese rows are taller, and Tamil letters are
wider. `--console-cell-scale FACTOR` (default 1, from 1 to 58) makes framewisp assume
each text cell is FACTOR times larger in both directions, so fewer rows and columns
fit and the minimum console panel size grows by the same factor. About 1.1 suits Thai,
Devanagari and Vietnamese, and 1.5 suits Tamil (3.5 for text with many ஔ). The
`--console-*` options require `--console` and can differ per clip. The clip can't exceed 16384 pixels in either dimension or FFmpeg's frame size limit, about 16128x16384. A rejected
`record-start` leaves the app running.

The GUI keeps its original size, coordinates, and screenshots. Console lines show
seconds relative to the clip's first frame. A short tail of earlier output provides
context with negative timestamps. Text wraps and scrolls within the console panel. ANSI
formatting is stripped; carriage returns replace the current progress line. This
is plain text capture, without terminal emulation, colors, or cursor positioning.

Every headless session preserves the original output bytes in `app.log` and writes
received UTF-8 text and monotonic timestamps to `console.jsonl`, including when
no recording is active. Invalid UTF-8 becomes replacement characters in the
sidecar and console panel. Timestamps describe receipt, so app buffering can delay output;
Framewisp does not change the app's buffering or attach a pseudo-terminal.
Only the launched process tree's inherited stdout/stderr is captured. Output from
separately activated D-Bus services or other processes is outside this capture.
Console text is not redacted by the input-content policy.

Add `--compact` to remove gaps between commands when the clip is finalized:

```sh
framewisp demo run --record /tmp/demo.mp4 --compact -- framewisp-demo
# Or compact a later clip:
framewisp demo record-start --compact /tmp/compact.mp4
framewisp demo record-stop
```

Compaction keeps each input's full duration, including paced typing and drags.
It keeps 1 second before and 2 seconds after, merging overlapping sections. The
same padding keeps the opening 1 second and closing 2 seconds. `run --compact`
requires `--record`. Cuts round outward to 30 fps frames.

Batch checks (`baseline`, `wait`, and `assert`) and batch screenshot delays remain
in full, including failed and cancelled steps. Their timestamp-only spans are
stored in `SESSION/activity.jsonl`; conditions and error text are not retained
there. Inputs that overlap the clip boundary remain for their captured duration.
Each clip chooses compaction independently; the default keeps the full clip.

Cuts use command timestamps, not pixel changes. Blinking cursors do not prevent
trimming. Animations, app output, and delayed responses in removed gaps can be
omitted. Use a batch wait when an app needs time to respond; leave compaction off
when the entire timeline matters. External sleeps between commands are gaps and
can be removed. Captions, click pings, and console text stay aligned with the
retained GUI frames; console timestamps still show original clip time. The reported duration measures the compacted MP4. Session logs keep their original
timestamps and content.

Finalization applies compaction and draws the console panel and overlays in one
FFmpeg pass after capture stops. `record-stop` and normal shutdown wait for it.
If the recorder writes an unreadable file, framewisp does not publish it; the
file stays in the hidden directory and the error names its path (R-REC-26). If
finalization fails on a readable clip, the raw clip remains at the clip
destination, and the error names its path and `finalization.log` (R-REC-10). If
framewisp cannot publish the clip there, for example because a file takes the
clip destination first or its directory is no longer writable, it leaves any
file there intact. The clip stays in the hidden directory with whatever
finalization completed, and the error names its path (R-REC-18). A session that
hits any of these failures stops, even when `record-stop` triggered it.

## Share media in GitHub comments

[GitHub CLI 2.99.0](https://github.com/cli/cli/releases/tag/v2.99.0) and newer
can upload PNG screenshots and MP4 clips directly to issue and PR comments.
Check `gh pr comment --help` for `--attach`. Install or update `gh` separately;
Framewisp does not include it.

After reviewing the screenshot and waiting for `record-stop` to finish, post both
files with a comment body saved in `/tmp/review.md`:

```sh
gh pr comment 123 --repo OWNER/REPO --body-file /tmp/review.md \
  --attach '/tmp/after.png#The app after the verified interaction' \
  --attach /tmp/demo.mp4
```

Replace `123` and `OWNER/REPO` with the destination PR and repository. Use
`gh issue comment` with the issue number for an issue. Each `--attach` uploads
one file; unreferenced files are appended to the comment. The `#` suffix supplies
image alt text. Videos render as inline players and do not accept alt text.
To place an image within the body, write `![Result](/tmp/after.png)` in
`/tmp/review.md` and attach the same path; `gh` replaces it with the uploaded URL.
For a video, use `![](/tmp/demo.mp4)` alone in its paragraph.

Uploads require repository write access and supported authentication, such as
an OAuth token or a classic or fine-grained personal access token. CLI attachments
support GitHub.com and GitHub Enterprise Cloud. If `--attach` is unavailable or
access is insufficient, upload through the browser's comment editor. A separate
media branch adds binary files to Git history and requires keeping the referenced
commit available; direct attachments avoid that maintenance.

[GitHub's attachment limits](https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/attaching-files)
are 10 MB per image, 10 MB per video on free plans, and up to 100 MB per video on
paid plans with the required access. Framewisp's H.264 MP4 matches GitHub's
recommended codec. Uploaded files in public repositories are publicly accessible;
private/internal attachments require repository access. Review display content
before publishing, even when input logs omit typed text.
See [GitHub's CLI attachment guide](https://docs.github.com/en/github-cli/github-cli/attaching-files-with-github-cli)
for Markdown placement and supported commands.

## Input logs and overlays

Every accepted input command appends start and end records to `SESSION/inputs.jsonl`,
even without a recording. In headless sessions, each click press and drag press
adds a `press` record, and each drag release adds a `release` record, with the
time and display position `x` and `y`. Records include an action ID, monotonic timestamp in
seconds, the command and retained parameters, and its return code or exception type. They
record what framewisp attempted and whether the input command completed, not
whether the app responded as intended. A start without an end indicates an
unfinished command. Reusing a session directory starts a fresh log.

Input logs omit typed text and individual letter, digit, punctuation, and Space
keystrokes, including with Shift alone. They retain Ctrl/Alt shortcuts and named
keys such as Return and arrows. In a chord without Ctrl or Alt, one such
keystroke makes the log omit every key but the modifiers, including the `Right`
in `z+Right`. Keyboard failures preserve actionable errors
and exit codes while omitting input tool details that could expose input.

Text captions are off by default. Select them independently for each clip with
`run --record` or `record-start`:

| Option | Captioned inputs |
| --- | --- |
| `--pointer-captions all` | Moves, clicks, drags, and scrolls. |
| `--pointer-captions modifiers` | Clicks and drags with Ctrl, Alt, or Shift held. |
| `--key-captions all` | Key actions and typed text, including literal characters. |
| `--key-captions non-text` | Ctrl/Alt shortcuts and chords of only named non-printing keys, such as Return and arrows. |

A clip can use both flags. With `--key-captions all`, literal input is collected
for the clip and abbreviated for display. Rendering writes it to a temporary
subtitle file in the clip's private working directory. A forced kill during
rendering can leave that file behind. To skip a particular
keyboard caption and omit its value from the input log, use `key --private` or
`type --private`. In a batch, set `"private": true` on the `key` or `type` step.
Private inputs still count as activity and retain their timing and outcome.
Apps can still display or log the input. Attached sessions support input logging
and private input but cannot record.

Captions stay visible during paced input and briefly after quick commands, until
the next captioned input. Inputs between clips are excluded from the next clip.
Captions appear only in clips, never in app screenshots (R-LOG-2).

```sh
framewisp demo record-start --pointer-captions modifiers --key-captions non-text /tmp/gestures.mp4
framewisp demo run --record /tmp/plain.mp4 -- framewisp-demo
```

Click pings mark each pointer press in a clip: a red ring grows and fades
over half a second at the press position. Each click of a double click and the
press of a drag get their own click ping. While a completed drag holds its button, a
translucent red hold disc follows the pointer, then fades over half a second
after the release. A cancelled drag shows only its click ping. Scrolls and moves
get none.
Clips with `run --record` and `record-start` show them by default, independently
of the caption flags. Screenshots never include them (R-LOG-3), and `inspect` and
input coordinates are unaffected. Disable them for a clip with:

```sh
framewisp demo record-start --no-click-pings /tmp/plain.mp4
# Or start the session with a clip without click pings:
framewisp demo run --record /tmp/plain.mp4 --no-click-pings -- framewisp-demo
```

A clip with a click is encoded again to draw its click pings, even when text captions
are off. Add `--no-click-pings` to keep the recorder's output unprocessed when
nothing else needs rendering. `run --no-click-pings` requires `--record`.

Overlays are rendered into the clip's frames so
GitHub's inline player displays them; viewers cannot toggle them off afterward.
`record-stop` and normal session shutdown wait for finalization to finish.
This adds encoding time when stopping a clip that finalization draws on or compacts.

The recorder log retains diagnostics and the first frame's timestamp used to
align overlays, the console panel and compaction. Framewisp filters the remaining Wayland protocol trace as it
arrives instead of retaining it for every frame.

The Nix package includes FFmpeg and caption fonts for Latin, Greek, Cyrillic, CJK,
and monochrome emoji. Captions, console panels and apps use the same
[font file](#app-environment). Caption and console text escapes braces and
backslashes, so they draw as themselves and never act as subtitle formatting.
Screenshots and clips
can still show secrets displayed by apps. Omitting input content does not redact
display content or provide a general app-log redaction guarantee. Shell history,
batch files, app logs, and runtime input state are outside this policy.
Review artifacts before sharing.

## App environment

By default, `run` sanitizes the app's environment, so the same app build shows
the same pixels whichever environment started it. `--real-env` turns this off
for one session (see [Use the real environment](#use-the-real-environment)).

Each session gives the app private HOME, XDG config/cache/data/state directories
and TMPDIR under its runtime directory. `XDG_CONFIG_DIRS` points at the
private config directory too. Successful shutdown deletes them after stopping the
app and its services. **Anything the app writes there is lost.** Save wanted data
to the working directory or another explicit path. After a failed cleanup, use
`recover` as usual; it preserves logs and removes the abandoned runtime directory.

The app gets `LANG` and `LC_ALL` set to `C.UTF-8`, `TZ=UTC`, and the configured
Fontconfig file. The Nix package's file loads DejaVu and Noto fonts and no host
rules or font directories. GTK 3/4 use Adwaita, DejaVu Sans 11, a light theme, 96 DPI and scale
1, with animations and overlay scrollbars disabled. GSettings use the keyfile
backend instead of the user's dconf database. Qt uses Fusion, 96 DPI, scale 1 and
software Qt Quick rendering. Inherited `LC_*`, `QT_*`, `GTK_*`, `GDK_*` and `XKB_*`
settings, Fontconfig overrides, X resources and desktop identity such as
`XDG_CURRENT_DESKTOP` are removed, except Qt plugin lookup paths and GdkPixbuf
loader settings. The display uses scale 1 and
the US keyboard layout. Input methods and non-US shortcuts are unsupported.
Vulkan and OpenGL use framewisp's software drivers (see
[Graphics drivers](#graphics-drivers)).

Everything else stays, including `PATH`, library and plugin paths, XDG data search
directories, the working directory and app-specific variables. With `--x11`,
framewisp puts a directory that holds only its GLX driver first in
`LD_LIBRARY_PATH`.

### Change the environment

Put `env` on the app command to set or remove any variable. It runs after
framewisp has sanitized the environment, so it always wins:

```sh
# Different appearance.
framewisp app run -- env GTK_THEME=Adwaita:dark your-app
framewisp app run -- env -u TZ your-app

# The user's home and config, such as a logged-in profile or Git identity.
framewisp app run -- env HOME="$HOME" XDG_CONFIG_HOME="$HOME/.config" your-app

# User-installed Flatpaks.
framewisp app run -- env XDG_DATA_HOME="$HOME/.local/share" flatpak run your.app

# Host fonts.
framewisp app run -- env FONTCONFIG_FILE=/etc/fonts/fonts.conf your-app
```

Prefer an app's own option when it has one, such as Chromium's
`--user-data-dir=PATH`. Restoring HOME does not restore the look: the theme, scale
and locale stay fixed unless you change those too. Tool caches under HOME, such as
those of `cargo`, `uv` and `npm`, start cold in each session unless you point them
somewhere else, and tools managed under HOME, such as `rustup` toolchains, are
missing. Build first and `run` the built program, or use a virtual environment.
`env` hides a bare `framewisp-demo` from the bundled demo app fallback,
so use its full path if it is not on your PATH.

### Use the real environment

To debug a problem caused by the user's own environment, add `--real-env`:

```sh
framewisp app run --real-env -- your-app
```

The app then gets the environment framewisp was started with, including its
HOME, XDG directories, TMPDIR, fonts, theme, graphics drivers, locale, time zone
and desktop identity. Only the private session settings still apply: the display and its
backend selection (`GDK_BACKEND`, `QT_QPA_PLATFORM`), the D-Bus and
accessibility buses, `XDG_RUNTIME_DIR` and `GSK_RENDERER=cairo`. Settings that
apps read over D-Bus, such as the desktop portal's color scheme, are not
available. [File dialogs](#file-dialogs) from the private portal open in the real
HOME but keep framewisp's GTK settings. The app uses the user's real profile, so anything it writes stays
after the session. A copy of the app the user already has open may take over the
launch or make it refuse to start; ask the user to close it, or point the app at
a separate profile. Captions, console panels, title bars and the cursor that
framewisp draws stay fixed. App output can differ between hosts.

### Graphics drivers

Vulkan and OpenGL apps draw on the CPU with the Mesa software drivers that come
with framewisp. The host's GPU and drivers are not used, so output does not depend
on them. Inherited variables that select a driver or device, such as
`VK_DRIVER_FILES`, `LIBGL_*`, `MESA_*` and `__GLX_VENDOR_LIBRARY_NAME`, are removed.
Implicit Vulkan layers, such as the MangoHud overlay, do not load; put
`env -u VK_IMPLICIT_LAYER_PATH` on the app command to allow them. Vulkan loaders from
before late 2024 ignore that variable; `env VK_LOADER_LAYERS_DISABLE='~implicit~'`
turns the layers off there.

Chromium has no WebGL by default. Pass it `--use-angle=swiftshader` to draw WebGL on
the CPU.

The drivers load into the app, so the app's glibc must be recent enough for them. An
app built against an older glibc reports that it found no Vulkan device or could not
initialize EGL or GLX. `VK_LOADER_DEBUG=error` on the app command shows the reason
for Vulkan. Give such an app a Mesa built for its own libraries: the one from its
nixpkgs or, for an app from the host's distribution, the host's. With `MESA` set to that
Mesa's output path (`mesa.drivers` in nixpkgs releases that have that output):

```sh
# Vulkan
framewisp app run -- env VK_ICD_FILENAMES="$MESA/share/vulkan/icd.d/lvp_icd.x86_64.json" your-app

# OpenGL through EGL
framewisp app run -- env LIBGL_DRIVERS_PATH="$MESA/lib/dri" \
  __EGL_VENDOR_LIBRARY_FILENAMES="$MESA/share/glvnd/egl_vendor.d/50_mesa.json" your-app

# OpenGL through GLX
framewisp app run --x11 -- env LIBGL_DRIVERS_PATH="$MESA/lib/dri" \
  LD_LIBRARY_PATH="$MESA/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" your-app
```

Flatpak apps use the drivers in their Flatpak runtime. OpenGL still draws in
software there, but Vulkan may select the GPU. Flatpak releases before 1.14.7 may
pass framewisp's driver paths into the sandbox, where they do not exist; put
`env -u VK_ICD_FILENAMES -u __EGL_VENDOR_LIBRARY_DIRS` before `flatpak run` there.

`--real-env` leaves the choice to the host and the caller, so an app may fail to
start there.

### File dialogs

A file dialog that a native app opens through the XDG desktop portal appears on the
session's display. Drive it with `type`, `key`, `click` and `inspect` like any other
window. It opens in the app's HOME unless the app names a folder; type an absolute
path to go elsewhere. Only the FileChooser portal is supported. Opening URIs,
screenshots, settings and other portals that need a desktop are not available.

In a Flatpak app the dialog opens, but the app receives no file, because its sandbox
needs the document portal.

The private portal starts when the app first contacts it, which GTK 4 apps and some
others do at launch. GTK 4 then warns in `app.log` that it cannot get the Settings
and Inhibit portal versions; these warnings are harmless. The portal runs with the environment
framewisp prepared. Variables set with `env` on the app command do not reach it, so
after `env HOME=...` the dialog still opens in the session's private HOME. An app
under its own `dbus-run-session` does not see the private portal. Portal messages
are in the session's `dbus.log`.

### D-Bus services

The private session bus can activate only the private portal, and the accessibility
bus activates nothing. If an app requires another activated service, give it its own bus with a directory
containing only the `.service` files it needs. `dbus-run-session` must be on your
PATH:

```sh
cat > app-bus.conf <<'EOF'
<busconfig>
  <type>session</type>
  <auth>EXTERNAL</auth>
  <listen>unix:tmpdir=/tmp</listen>
  <policy context="default">
    <allow send_destination="*"/>
    <allow receive_sender="*"/>
    <allow own="*"/>
  </policy>
  <servicedir>/path/to/app-services</servicedir>
</busconfig>
EOF
framewisp app run -- dbus-run-session --config-file=app-bus.conf -- your-app
```

Activated services receive the environment of `dbus-run-session`, including the
display and any `env` settings placed before it. `inspect` keeps working, and
stopping the session stops the services. User systemd activation is not configured.

### Limits

Matching output needs the same framewisp and app builds, display size, backend and
app state. These stay outside framewisp's control: system-wide app configuration
such as `/etc/chromium/policies`, installed schemas and icons, time-dependent and
remote content, and timing such as a blinking caret. Apps with hard-coded settings
paths, separate daemons or their own font engines need app-specific configuration.
Flatpak can remap HOME, XDG directories and fonts inside its sandbox, so these
guarantees apply to native apps, not arbitrary Flatpaks.

This is not a security sandbox. The app can still access the host filesystem,
network and system bus. Existing session and artifact path protections apply; save
artifacts outside the disposable runtime directory.

Without Nix, `run` needs a font file. It fails before starting a session when
`FRAMEWISP_FONTCONFIG_FILE` does not name one. Set it to a Fontconfig file that
selects a fixed set of fonts. Pointing it at `/etc/fonts/fonts.conf` works, but
output can then differ between hosts.

It also needs `xdg-desktop-portal` and `xdg-desktop-portal-gtk` for file dialogs.
Set `FRAMEWISP_PORTAL` and `FRAMEWISP_PORTAL_GTK` to the paths of the two programs,
which are often in `/usr/libexec` or `/usr/lib` and not on PATH.

Unless you use `--real-env`, it also needs Mesa's software drivers. Set
`FRAMEWISP_SOFTWARE_DRIVERS` to a directory that links to them:

| Path | Links to |
| --- | --- |
| `vulkan/lvp_icd.json` | Mesa's lavapipe manifest, often in `/usr/share/vulkan/icd.d`. |
| `egl/50_mesa.json` | Mesa's EGL vendor manifest, often in `/usr/share/glvnd/egl_vendor.d`. |
| `glx/libGLX_mesa.so.0` | Mesa's GLX library, often in `/usr/lib` or `/usr/lib/x86_64-linux-gnu`. |
| `dri/swrast_dri.so` | Mesa's software DRI driver for Xwayland, often in `dri` beside the GLX library. |

## Flatpak game

The [real-app compatibility runs](docs/ui-inspection.md#real-app-compatibility-runs)
cover a GTK 3 Writer Flatpak and Blender on private Wayland and Xwayland, with
versions, launch commands, input outcomes, accessibility limits, and opt-in tests.

With the `org.gnome.SwellFoop` Flatpak installed system-wide, run:

```sh
framewisp swell run -- \
  flatpak run --socket=wayland org.gnome.SwellFoop
```

Use the same screenshot and click commands as for the demo app. A manual test of
Swell Foop 50.0 with GNOME runtime 50 covered starting a game, removing tile
groups, Undo, Redo, and stopping the runner with SIGTERM. All test processes,
including the Flatpak wrapper and game, exited on shutdown.

The game rendered and accepted input despite warnings about the missing D-Bus
session and settings portal. Other Flatpak apps may need those services. An
immediate screenshot after clicking Let's Play still showed the welcome screen;
later screenshots showed the board. Waiting 0.5 seconds after subsequent moves was
enough for this test; use `screenshot --delay 0.5 PATH` to request that wait.
This is not a general animation-completion guarantee.

## Drawing with a drag

With the `org.kde.kolourpaint` Flatpak installed system-wide, run:

```sh
framewisp paint run -- \
  flatpak run --socket=wayland --env=QT_QPA_PLATFORM=wayland org.kde.kolourpaint
```

In the tested default layout, select the Rectangle tool, drag across the blank
canvas, and capture the result:

```sh
framewisp paint click 57 301
framewisp paint drag 150 130 400 300
framewisp paint screenshot --delay 0.5 /tmp/rectangle.png
framewisp paint click 310 50  # Undo
framewisp paint screenshot --delay 0.5 /tmp/undone.png
```

Inspect a screenshot first if your toolbar or canvas layout differs. The manual
test used KolourPaint 26.04.3 with KDE runtime 6.10. The gesture sends intermediate positions along a straight path while holding the
left button. By default it takes about 0.4 seconds. Choose a duration for slower
or faster gestures:

```sh
framewisp paint drag --duration 1.2 150 130 400 300
framewisp demo type --interval 0.15 'Slower typing'
```

Typing waits 0.08 seconds between characters by default, with no extra pause
after the last character. Both options accept finite, nonnegative seconds;
use zero for immediate input. Input timeouts allow for the requested duration.
These defaults provide a readable pace, not a simulation of human behavior.
Scheduling and app rendering can affect the observed timing.

Headless clicks and movement to a drag's starting point take 0.3 seconds by
default. Use `--move-duration` to change that time, including zero for immediate
positioning. Paths are straight and timing has no random variation.
`screenshot --delay` remains a separate wait before capture.

## Headless X11 apps

Add `--x11` to `run` to start a private Xwayland server inside the headless compositor:

```sh
framewisp x11 run --x11 -- framewisp-demo
# In another terminal:
framewisp x11 type 'Hello X11! café 日本語 😀'
framewisp x11 key Return
framewisp x11 screenshot /tmp/x11.png
```

The demo app prints `Display: X11Display` in `app.log` and shows that backend in its
heading. This verifies GTK is using X11. The same click, drag, scroll, keyboard,
screenshot, and recording commands work in this mode. All required tools and the
demo app come with the Nix package; no X11 desktop or development shell is needed.

The runner discovers Xwayland's allocated display number. It removes the host's
`DISPLAY`, `WAYLAND_DISPLAY`, and `XAUTHORITY`, then gives the app the private
`DISPLAY` and `XAUTHORITY=/dev/null`. It sets `GDK_BACKEND=x11`,
`QT_QPA_PLATFORM=xcb`, and `SDL_VIDEODRIVER=x11` for the app. Display selection is
not a security sandbox for untrusted apps. Sway owns Xwayland and shuts
it down when the session ends.

The bundled GTK demo app is the tested X11 target. Games and desktop services
are outside this mode's scope; to share an X11 desktop, use `attach` for screenshots and input, or `teach` for a lesson that only watches. X11 Flatpak
launching has not been verified. The first X11 pointer command primes the virtual
pointer with a one-pixel motion and a 100 ms pause to avoid losing its first
motion. The worker primes beside its tracked position, or beside the destination
when the position is unknown. Later commands reuse that pointer.

## Unicode text

```sh
framewisp writer type 'café Ελληνικά Русский 日本語 😀'
```

`type` accepts characters that Python classifies as printable, including combining
accents and individual emoji. Use `key Return` and `key Tab` for those keys.
Control characters, line breaks, and format characters such as zero-width joiners
are rejected before input. This does not implement an input method or compose
emoji sequences with joiners. The app's fonts determine how characters look.

ASCII text uses VNC. In a Wayland session, a command containing non-ASCII text uses `wtype`, included
in the Nix package, to create a keymap for its characters. Unicode intervals round
up to whole milliseconds; `wtype` also adds about 4 ms per character for key
press/release. `--interval 0` removes the between-character pauses.

In an X11 session, a command containing non-ASCII text uses persistent mappings
in the private server and `xdotool` key events. A 100 ms pause initializes XTest
input before typing; then pauses occur between characters. `--interval 0` removes
the between-character pauses. Each mapping gives a character its own key, with
the same character with or without Shift, because Xwayland can ignore Shift
sent through XTest. Non-ASCII characters need a mapping, and so do uppercase
letters and Shift punctuation such as `!` in a command that also contains
non-ASCII. Each session supports at most 128 distinct mapped characters across
its text commands; repeats do not count again. Pure ASCII commands, and lowercase
letters, digits, and unshifted punctuation in mixed commands, use ordinary US
keys and never count. Start a new session to use a different character set
once that limit is reached. A command that would exceed the limit fails before
sending any input. These mappings use upper keycodes reserved by framewisp;
ordinary US keys and the supported shortcuts retain their mappings.

LibreOffice Writer was tested as a system-wide Flatpak with a private D-Bus session:

```sh
framewisp writer run -- \
  dbus-run-session -- flatpak run --socket=wayland --nosocket=x11 \
  --env=SAL_USE_VCLPLUGIN=gtk3 org.libreoffice.LibreOffice --writer
```

Inkscape 1.4.4 was tested with Shift-click selection and Ctrl-drag constraints.
Papers 50.2 was tested with PDF navigation, zoom, and search at 1600x900.

## Logs and cleanup

Use `framewisp SESSION status` to query the live headless runner. Its JSON output
includes the backend, display dimensions, app PID and running state, and the
active recording's clip destination, PID and running state (or null).

Use `framewisp SESSION stop` to request normal shutdown. It waits for managed
processes to exit, the runtime directory and session metadata to be removed, and any
active clip to be finalized. Success prints JSON with `status: "stopped"` and the
summary of the last clip under `clip`, if one exists. Neither command sends signals to stored
PIDs. Disconnected sessions and metadata copied from another session are rejected.
These commands manage headless sessions. End an attached or teaching session with
Ctrl+C in its terminal; `framewisp --stop-sharing` is the emergency stop for
whichever session is sharing. Stop requires a responsive runner; it is not a forced crash-recovery command.
Session metadata publishes the runner's command protocol version. A session
command refuses a session that publishes a different version from its own, or
none, before it sends the session anything (R-CONTROL-3). Stop a headless
session's runner with Ctrl+C or SIGTERM and start the session again; if the runner
has died, first run `framewisp SESSION recover` with the framewisp version that
started the session. End an attached or teaching session with Ctrl+C in its
terminal and start it again; a teaching session needs a new lesson directory.

A headless session's directory contains `sway.log`, `wayvnc.log`, `app.log`, and the
timestamped app-output sidecar `console.jsonl`, plus
`recorder.log` when recording. During a headless
session, `session.json` records the private runtime directory, command socket,
Wayland socket name, and managed process IDs. Normal shutdown removes the runtime directory and
`session.json`, and keeps the logs. Reusing the directory replaces its logs.

The runner stops its managed processes on Ctrl+C, SIGTERM, or app
exit. It returns the app's exit code when the app exits on its own.
Each managed process has a private supervisor, a Linux subreaper, that also stops
forked helpers and detached descendants. Cleanup allows five seconds for SIGTERM
and two more for SIGKILL per tree, and reports failures with process IDs and logs.
Other sessions and unrelated processes remain outside these trees.

Headless sessions require Linux 5.3+, readable procfs (including task `children`), and
permission for `prctl`, `pidfd_open`, and `pidfd_send_signal`. Startup checks these
before launching apps and fails if supervision is unavailable. Neither root nor a
systemd user service is required. Supervisors end forked processes; they do not restrict
access to your files or end work launched by an existing external service.
After runner SIGKILL or interrupted startup, run `framewisp SESSION recover`
with the framewisp version that started the session,
then reuse the directory with `framewisp SESSION run -- APP`. Supervisors start
cleanup on runner loss. Recovery refuses while the session lock is held. A
live session holds it: stop that session with Ctrl+C in its runner's terminal
(for a headless session that is ready, `framewisp SESSION stop` also works), or
use another session directory. A starting session holds it before it is ready,
and supervisors hold it while they clean up after a runner that just died: wait
a few seconds and retry. Recovery removes the
runtime directory and stale session metadata, preserves logs and clips, and
prints JSON with `status: "recovered"`. Copy those diagnostics before the next
session replaces its logs. If a private clip remains, the JSON also has
`interrupted_clip`, the path of that clip in a hidden
`.framewisp-clip-*` directory beside the clip destination. The clip may be
incomplete. Recovery leaves it in place, and it does not block later clips.
Move what you want to keep and delete the directory.

Recovery never signals PIDs from session metadata or follows its runtime directory path.
The recovery journal records the identities (device and inode) of the session directory,
session lock and runtime directory. Recovery refuses a journal copied into a different
session directory, or one whose recorded lock or runtime directory identity does not match. Keep `.session.lock` in place, including between sessions.
If it does not match the identity the recovery journal recorded, recovery refuses, removes nothing (R-LIFE-5), and
prints the steps to stop the session or clean up manually. `stop` still works. Use a private session directory. Startup and recovery reject session
directories owned by another user or writable by the group or others. Same-user programs that deliberately
replace files or remove the session lock or recovery journal are outside this protocol's protection.

If a supervisor dies or cannot finish cleanup, recovery fails and lists the
remaining supervisor records in the runtime directory. Inspect those records and
processes manually; their PIDs are diagnostic, not safe signal targets. Resources
and the recovery journal remain so recovery cannot claim success. Recovery also
refuses missing or unverifiable journals and replaced runtime directories. It removes nothing
and prints the steps to stop the session or clean up manually (R-LIFE-7).

An attached or teaching session whose runner was killed leaves only its session
metadata to clean up. `run`, `attach` and `teach` replace it, and `recover` removes it
(R-LIFE-8). Attached and teaching sessions take the same session lock as headless
sessions and refuse directories that a headless session left unrecovered.

Headless sessions start private D-Bus session and accessibility buses plus an
AT-SPI registry. These buses activate only the
[private portal](#file-dialogs), never the desktop's services. Apps that need additional D-Bus services may still require their own setup.

Expected startup failures include a bounded tail of the component log. Failed
headless display commands identify the session, display/socket directory, and
tool error. If running in an agent sandbox, both the runner and every session
command need permission to access the private sockets. A successful launch
outside the sandbox does not give later sandboxed calls access. Use your execution
environment's normal permission process when needed. A connection failure can
also mean the app or display exited; inspect the diagnostic before deciding.

## Development

Enter `nix develop` from a checkout. Nix supplies runtime and development
dependencies. On first use, the shell creates a separate `.venv` for the
checkout and installs only the local project in editable mode, without resolving
or downloading Python packages. Then run:

```sh
python -m pytest
python -m mypy .
pyright
```

Tests run a real compositor, VNC server, and GTK app. They check input through
the demo app's output, compare screenshot regions, decode clips, and verify
managed-process cleanup.

Declare Python dependencies in `pyproject.toml` and the corresponding Nix
packages in `default.nix` (runtime) or `flake.nix` (development tools). Exit and
re-enter `nix develop` after changing Nix dependencies. To refresh package
metadata or script entry points in an existing virtual environment, run
`python -m pip install --no-deps --no-build-isolation -e .` inside that shell.

Nix is optional. For manual setup, install the native dependencies listed above,
GStreamer 1.0 and its introspection data, and Just. Building PyGObject with pip
also needs the Python, Cairo, and GObject Introspection development packages.
If pip builds PyWayland from source, install `pkg-config`, the Wayland
development files and `wayland-protocols` with the image capture extensions.
Then create and activate a virtual environment:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
just lint
```

The dev extra includes the Python pyright wrapper, which provides the `pyright`
command and may download Node and pyright on first use. `just format` skips Nix
formatting when Nix is absent and shell formatting when shfmt is absent.

Tests of input device discovery need umockdev with its introspection data.

`just test` and `just check` also run the GUI integration suite. For that suite,
install libadwaita with its introspection data, D-Bus, dconf, AT-SPI, GTK 4's
`gtk4-demo` and its compiled GSettings schemas, a Qt 6 QML runner, `vkcube`, the Mesa demos, and the DejaVu and
Noto fonts used by the Nix package. Configure these paths for your installation:

| Environment variable | Value |
| --- | --- |
| `FRAMEWISP_TEST_GTK_APP` | Absolute path to `gtk4-demo`. |
| `FRAMEWISP_TEST_GTK_SCHEMAS` | Directory containing `gtk4-demo`'s compiled GSettings schemas. |
| `FRAMEWISP_TEST_DCONF_SERVICE` | Absolute path to `ca.desrt.dconf.service`. |
| `FRAMEWISP_TEST_DCONF_MODULES` | GIO module directory containing the dconf backend. |
| `FRAMEWISP_FONTCONFIG_FILE` | Fontconfig file for apps, captions and console panels. Required by every `run`. |
| `FRAMEWISP_SOFTWARE_DRIVERS` | Directory of [software drivers](#limits). Required by every `run` without `--real-env`. |
| `FRAMEWISP_ATSPI_REGISTRY` | Path to `at-spi2-registryd`, if it is absent from PATH. |
| `FRAMEWISP_PORTAL` | Path to `xdg-desktop-portal`, if it is absent from PATH. Required by every `run`. |
| `FRAMEWISP_PORTAL_GTK` | Path to `xdg-desktop-portal-gtk`, if it is absent from PATH. Required by every `run`. |

The font file must load the installed fonts without depending on user settings. GStreamer needs its base, good, and PipeWire plugins. Qt must find its
QML modules and platform plugins; set `QML_IMPORT_PATH` and `QT_PLUGIN_PATH` if
your installation requires them. The Nix shell sets these paths automatically.

Run `nix flake check` to test the installed package in an empty environment,
including real input, screenshots, and recording. This checks that it works
without the development shell.

`nix flake check` also runs the full library suite, which building or
installing the package skips. CI splits the library suite and the
installed-package GUI suite across shards. The
development-shell pytest pass checks basic input and screenshots on Wayland and
X11, plus X11 connection diagnostics.
The GUI passes report the 25 slowest test phases with `--durations=25`.

See [GitHub issues](https://github.com/krscott/framewisp/issues) for deferred work.

## License

Framewisp is licensed under the GNU General Public License, version 3 only
(`GPL-3.0-only`). See [LICENSE](LICENSE) for the full text.

## Inspect accessible controls

Headless GTK, Qt, and Chromium apps can expose text and state without a screenshot:

```sh
framewisp demo inspect --json --role button --name 'Apply text'
framewisp demo inspect --json --role 'text box'
framewisp demo inspect --json --role label --text 'Applied:'
```

Private headless sessions default `ACCESSIBILITY_ENABLED` to `1` so Chromium can
connect to the private AT-SPI bus on headless hosts. Caller-provided values are
preserved, including `ACCESSIBILITY_ENABLED=0` to disable this bridge. Set it
before invoking framewisp, or pass `env ACCESSIBILITY_ENABLED=0` before the app
command.

Keep Chromium's `--force-renderer-accessibility` flag when launching it:

```sh
framewisp browser run -- chromium \
  --ozone-platform=wayland --force-renderer-accessibility \
  --user-data-dir="$(mktemp -d /tmp/framewisp-chromium.XXXXXX)" \
  --no-first-run --no-default-browser-check http://127.0.0.1:3000
framewisp browser inspect --json --role button --max-depth 24 --max-nodes 1024
```

Serve your test page on that address first. The environment variable alone has
not been verified without `--force-renderer-accessibility`.

This is a read-only prototype. It returns roles, names, text, state flags,
numeric values, and window-relative bounds where the app exposes
them. Filters combine with AND. Role names come from the toolkit; name/text
filters match substrings without regard to case. Add `--limit`, `--max-depth`,
`--max-nodes`, or `--timeout` to change the bounded defaults shown in `inspect --help`.

Check `status` in the JSON. Only `ok` exits zero; an empty complete result means
no match in the exposed tree. `partial`, `timeout`, `unsupported`, and `unavailable`
exit 1 and include reasons. No exposed control can mean an
unsupported app, an app still starting, or one with no open window. Duplicate matches remain separate.
IDs belong to one observation and cannot be reused as selectors. Bounds are
window-relative toolkit coordinates, not guaranteed screenshot pixels.

Keep screenshots for appearance, canvases, omitted controls, and pointer targeting.
Attached sessions do not support inspection. See the [support matrix and
measurements](docs/ui-inspection.md) before relying on a particular toolkit.
