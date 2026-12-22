# framewisp

Use framewisp to smoke-test GUI interactions, investigate visual bugs, or record
a short demonstration using screenshots and mouse/keyboard input.

Discover unknown pointer targets with a screenshot. Once targets are known,
group inputs in one batch and verify an expected accessible result with a bounded
check. Use `interval: 0` for ordinary smoke checks. Keep screenshots for appearance,
layout, canvas content, and accessibility gaps; keep paced input for demonstrations
and timing-sensitive behavior. Accessibility coverage and query cost vary by app;
inspection is not always faster than a screenshot.

Prefer `framewisp` on PATH. Otherwise replace `framewisp` in the examples with
`nix run github:krscott/framewisp --`. No checkout or development shell is needed.
The package includes `framewisp-demo`; other apps must be installed separately.

Requires running outside of agent sandbox.

## Delegate repeated interactions

When a task needs repeated observation and input, consider giving the whole GUI
task to a small, fast subagent. The main agent decides whether delegation is
worthwhile, which available model can handle the task, and whether it should read
accessibility output, screenshots, or both. Some apps expose useful text and
state through `inspect --json`; others need a model that can interpret images.
Keep short tasks with the main agent when delegation would add overhead.

Give the subagent this guide, the objective and expected result, the absolute
session directory path printed at startup, and an artifact directory. Define when it should
stop and report a blocker, including a time or attempt limit. Delegate a sequence
of interactions rather than spawning a subagent per command. Only one agent
should send commands to a session at a time; keep its foreground runner alive through the
handoff and agree who will stop it.

The subagent should batch known actions, verify accessible outcomes with bounded
checks, and inspect screenshots for visual outcomes. It should return the observed
result and relevant check output or artifact paths. If it cannot verify the result
or encounters a state outside its instructions, it should report the blocker and
last observation to the main agent. The main agent decides what needs further
review.

If the host supports workflows, a classifier model can choose among predefined
app states and their corresponding action batches using accessibility output or
screenshots, according to its capabilities. Include an unknown outcome for
unrecognized states or incomplete observations and return control to the main
agent. Choose this approach when the states and actions are known in advance.
Subagents, model selection, and classifier workflows are host capabilities;
Framewisp supplies the session commands. Delegation is an option, not a measured
speed guarantee.

## Learn from a lesson

Ask the user to run `framewisp SESSION teach DIRECTORY --goal 'TASK'` in a
foreground desktop terminal. DIRECTORY must be new and its parent must exist.
The user reads the capture notice, types `TEACH`, and approves one monitor in
the screen-sharing dialog. Do not allocate a PTY or bypass interactive consent.
Teaching requests no keyboard or pointer access. A teaching session refuses every
command except `screenshot` and `teach-note`; normal control requires a separate
`attach` confirmation. Wait for `Teaching session ready:` before sending commands.

While the user performs the task, `framewisp SESSION teach-note 'EXPLANATION'` adds a
timestamped note. Explain shortcuts, decisions, variable inputs, and expected
outcomes that may not be evident visually. Notes must be nonblank and at most
8000 characters. The agent can issue notes from its own shell so the user can
keep focus on the app. Collect remaining clarifications after the teaching session
and include them in the procedure. The user stops with Ctrl+C or the sharing indicator, or
with the emergency stop described under Desktop share; applications stay running. Shared
display content and notes are unredacted. No audio, physical key events, or clipboard contents are recorded.

Read DIRECTORY/lesson.json for the goal and status, then timeline.jsonl for
`frame` entries (`time`, relative PNG `path`) and `note` entries (`time`, `text`).
Times are seconds on the capture timeline. Frames sample roughly once per second;
fast interactions may only appear in video.webm. Inspect selected frames
with your image tool. For a closer look, extract a video frame to a new path:

```sh
ffmpeg -copyts -i DIRECTORY/video.webm -ss 4.5 -frames:v 1 -n /tmp/lesson-detail.png
```

`-copyts` preserves the capture timeline, including a delay before the first
frame, so `-ss` accepts the times in timeline.jsonl. FFmpeg is on PATH in the
development shell; elsewhere install it separately if
needed. `complete` means capture finalized successfully, not that the procedure
has been learned or validated. `failed` names an error; `capturing` after the
runner exits means interrupted capture. Treat either as a partial lesson. Frames
and notes are available during capture, but do not assume the video is finished.

Derive a procedure describing starting state, variable inputs, control labels,
decisions, expected outcomes, and recovery or stop conditions. Prefer meaning and
visible landmarks over recorded coordinates. Distinguish observed actions from
inferences; ask about hidden shortcuts, missing steps, or ambiguous intent. A
single lesson establishes one example, not every branch of the task.
With the user's authorization for the app and data, test a fresh example
using the normal framewisp commands and verify its result. Save the reusable
procedure where the user requests only after identifying remaining uncertainty;
do not label the task learned merely because capture completed.

## Command reference

Use `framewisp SESSION COMMAND ...`, where SESSION is normally a bare name such
as `demo` or `browser`. Names resolve to `.framewisp/NAME` in the
Git worktree root, or in the current directory outside Git. Git ignores `.framewisp`,
but `git clean -dx` deletes it, so stop named sessions first. In a project you cannot
write, give a path such as `/tmp/browser` instead of a name. Subdirectories of
one worktree agree; separate worktrees differ. Symlinked project paths agree.
Git is required for names and included in the Nix package.

Explicit paths such as `/tmp/framewisp-demo`, `./browser`, and `sessions/browser`
resolve as ordinary paths. A bare name never resolves to `./NAME`. Empty
names and `.`/`..` are invalid; names must fit in 255 bytes. Agents in the same
project must choose distinct names. Keep launch and session commands in the same
project (the same working directory outside Git). `Session ready:`, `Attached:` and
`Teaching session ready:` print the resolved directory; use that explicit path from another project.
`TMPDIR` does not affect names, so they work across `nix develop` shells. A headless
session's runtime directory, which holds its sockets, is under `TMPDIR` when that is
writable, normally `/tmp` otherwise. If startup
reports the 108-byte socket path limit, set `TMPDIR` to a shorter writable directory.
Cleanup and recovery use the runtime directory path saved in the recovery journal
even if `TMPDIR` changes. If the journal is
unreadable, the manual steps recovery prints assume the current `TMPDIR`.
Project scoping does not change sandbox socket permissions.

In the syntax below, brackets mark optional arguments;
uppercase names are placeholders. Put all `run` options before `-- APP ...`.

| Command syntax | Behavior and defaults |
| --- | --- |
| `teach DIRECTORY --goal TEXT` | Capture a lesson of the user performing a task on one desktop monitor into a new directory, with silent video and sampled PNG frames. User starts it interactively; it only watches. |
| `teach-note TEXT` | Add an explanation to the active teaching session. |
| `run [--x11] [--real-env] [--width W] [--height H] [--record FILE] [--console] [--console-position POSITION] [--console-size PIXELS] [--console-cell-scale FACTOR] [--pointer-captions all\|modifiers] [--key-captions all\|non-text] [--compact] [--no-click-pings] -- APP [ARGS...]` | Start an app on a private display and stay in the foreground. Default display: Wayland, 1280x720. `--x11` uses private Xwayland. `--real-env` gives the app the caller's real environment (see below). Width and height must be positive integers. `--record` starts an MP4 before launching the app. `--console`, the caption flags, `--compact`, and `--no-click-pings` require `--record`; the `--console-*` options require `--console`. |
| `screenshot [--delay SECONDS] [--region X Y WIDTH HEIGHT] [--json] PATH` | Save a full-resolution PNG. Replaces an ordinary file, but rejects the active recording's clip destination. Crops require a headless session. JSON metadata is available in headless and attached sessions. Default delay: 0. |
| `inspect --json [--role ROLE] [--name TEXT] [--text TEXT] [--max-depth N] [--limit N] [--max-nodes N] [--timeout SECONDS]` | Read accessible controls in a headless session. Defaults/maxima: depth 8/64, results 20/100, nodes 256/4096, duration 5/10 seconds. All limits must be positive. |
| `batch --file FILE` | Execute a JSON list of steps in a headless session, optionally take a screenshot, and print ordered results and timing. |
| `move X Y [--move-duration SECONDS]` | Move without pressing a button; useful for hover tooltips. |
| `click X Y [--button BUTTON] [--count N] [--modifier MOD]... [--modifier-lead SECONDS]` | Move and click. BUTTON: `left` (default), `middle`, or `right`. N: `1` (default) or `2`, with 0.1 seconds between clicks. |
| `drag X1 Y1 X2 Y2 [--button BUTTON] [--duration SECONDS] [--modifier MOD]... [--modifier-lead SECONDS]` | Move to the start, then drag along a straight line. BUTTON: `left` (default), `middle`, or `right`. Default duration while holding the button: 0.4 seconds. |
| `scroll X Y DIRECTION [--ticks N]` | Send wheel ticks to the pane under X,Y. DIRECTION: `up`, `down`, `left`, or `right`. N is a positive integer, default 1; ticks are not pixels. |
| `type [--private] [--interval SECONDS] TEXT` | Type printable Unicode into the focused control. Default interval: 0.08 seconds between characters. Quote TEXT as one shell argument; use `type -- '-text'` for text starting with a hyphen. |
| `key [--private] [--hold SECONDS] [--modifier-lead SECONDS] CHORD` | Press, hold, and release a key or shortcut, such as `Return`, `Ctrl+a`, or `Ctrl+Shift+z`, or several keys together, such as `z+Right`. Default hold: 0.05 seconds; maximum: 300. Supported keys and modifiers are listed below. |
| `record-start [--console] [--console-position POSITION] [--console-size PIXELS] [--console-cell-scale FACTOR] [--pointer-captions all\|modifiers] [--key-captions all\|non-text] [--compact] [--no-click-pings] FILE` | Start one MP4 clip in an existing headless session; return when capture is ready. Use a new filename. |
| `record-stop` | Finalize the active clip, including one started with `run --record`, and leave the app running. Wait for this command to finish before using the MP4. |
| `status` | Query the live headless runner. Print JSON with backend, display dimensions, app PID/running state, and the active recording's `clip_destination`, PID and running state (or null). |
| `stop` | Stop a headless session, finalize any active clip, and wait for managed processes and the runtime directory to be cleaned up. Print JSON with stopped status and the last clip's summary as `clip`, if any. |
| `attach [--low-latency]` | User-only: share an existing Wayland or X11 desktop through its portal permission dialog. See the desktop share instructions below. |

Standalone commands take no SESSION: `framewisp --stop-sharing` is the user's
emergency stop for whichever session is sharing the desktop, leaving the user's
apps running. Do not run it yourself: it can end a session other than yours.
`framewisp --agent-skill` prints this guide. `framewisp --help` and `framewisp SESSION COMMAND --help`
(also `-h`) show the installed version's help.

Input coordinates are integer display pixels, with `(0, 0)` at the top left.
Use full screenshots for discovery or when surrounding context matters. When
the target region is known, use `screenshot --region 100 80 400 160 --json /tmp/crop.png`.
The region must fit inside the display and have positive dimensions. JSON reports
`path`, crop `x`, `y`, `width`, `height`, `display_width`, `display_height`, and
`screenshot_seconds` (excluding delay and CLI startup). Add the crop origin to local
image coordinates before sending input: local `(20, 30)` in this crop means
`click 120 110`. Cropping does not resize pixels or change input coordinates.
Inspect the screenshot to choose targets. Keyboard input goes to the focused
control; click it first when needed. Commands release their keys and buttons
before returning, so modifiers do not carry over to the next command.

Headless `move`, `click`, `scroll`, and positioning at a drag's start accept
`--move-duration SECONDS` (default 0.3, maximum 300; finite and nonnegative).
They follow an eased straight path from the last position Framewisp sent,
including when recording is off. The worker tracks every move across commands
and batches, including drag movement and cancelled movement. The first pointer
action positions immediately because its start is unknown. Use `0` for
immediate positioning. An unchanged tracked position adds no movement delay.
Coordinates beyond the display clamp to its edge.
Apps or other clients can move the cursor without updating this tracking; the
next animation may jump to the tracked position. No compositor patch or cursor
query is required. Drag's `--duration` controls the separate button-held movement.
Attached sessions position immediately and reject `--move-duration`.
Batch pointer actions use `move_duration`, default 0.3.

For `click` and `drag`, MOD is `ctrl`, `shift`, or `alt`, case-insensitive.
Repeat `--modifier` for combinations, for example `--modifier ctrl --modifier shift`;
each modifier may appear once. For `key`, join modifiers, then one or more different keys, with `+`.
Supported keys are `a` through `z`, `0` through `9`, `Space`, `Return`, `Tab`,
`BackSpace`, `Escape`, `Delete`, `Left`, `Right`, `Up`, `Down`, `Home`, `End`,
`Page_Up`, `Page_Down`, and `F1` through `F12`. ASCII punctuation accepts literals
or X keysym names: `comma`, `period`, `slash`, `minus`, `equal`, `semicolon`,
`apostrophe`, `bracketleft`, `bracketright`, `backslash`, `grave`, `exclam`,
`quotedbl`, `numbersign`, `dollar`, `percent`, `ampersand`, `parenleft`,
`parenright`, `asterisk`, `plus`, `colon`, `less`, `greater`, `question`, `at`,
`asciicircum`, `underscore`, `braceleft`, `bar`, `braceright`, `asciitilde`.
For Preferences, use `key Ctrl+comma` or `key 'Ctrl+,'`. Use `Ctrl+plus` or
`'Ctrl++'` for Ctrl with `+`; `Ctrl+` is incomplete. Quote shell metacharacters.
Shift selects US-layout shifted punctuation, so `Ctrl+Shift+comma` and
`Ctrl+less` both send Ctrl+`<`. Shifted punctuation implies Shift.
Names are case-insensitive; `A` does not imply Shift. Use `Shift+a` for that chord.

The default hold is long enough for a game or emulator that reads the keyboard once
per frame at 30 fps or more. Hold keys longer for movement or a charged action:
`key --hold 2 z+Right` holds both keys for 2 seconds. In a batch, use
`{"action": "key", "chord": "z+Right", "hold": 2}`. Keys go down in the order
written and come up in reverse. Long holds can repeat keys, so keep the default in
text fields and menus. For a shortcut that quits the app, use `--hold 0`, or
`"hold": 0` in a batch, plus `--modifier-lead 0` or `"modifier_lead": 0` if it has
modifiers; an app that exits during the hold can make the command or
step fail. Without the lead, an app that polls once per frame can miss the
modifier. One key cannot be tapped while another stays held.

`key`, `click`, and `drag` hold modifiers for 0.05 seconds before the rest of
the input and after it, so apps that poll once per frame, such as emulators,
see the modifier held first. Change it with `--modifier-lead SECONDS`, or
`"modifier_lead"` in a batch step; 0 sends everything together.

`type` rejects newlines, tabs, and other nonprintable characters; send `key Return`
or `key Tab` separately. X11 sessions support 128 distinct mapped characters
across text commands: non-ASCII characters, plus uppercase letters and Shift
punctuation in text that also contains non-ASCII. Pure ASCII text never counts.
Start a fresh session if that limit is reached.

Timing values are finite seconds, including fractions. Input/screenshot delays may
be zero; inspection requires a positive timeout. Input completion does not verify
the app's response. Prefer a bounded `wait` for a known accessible result. Use
`screenshot --delay 0.5 PATH` when intentionally allowing time for visual changes
that a check cannot observe.

## Example workflow

Apps started with `run` run as the invoking user, with the file and account access
allowed by the surrounding environment. The private display does not restrict
that access.

By default, `run` sanitizes the app's environment so screenshots and clips match
across agents.
The app gets a disposable `HOME`, XDG directories and `TMPDIR`, which are deleted
when the session stops, plus fixed fonts, theme, scale, `C.UTF-8` locale and
`TZ=UTC`. Save anything worth keeping to the working directory or another explicit
path. `PATH`, lookup paths and app-specific variables stay.

Vulkan and OpenGL apps draw on the CPU with framewisp's own Mesa drivers, so they need
no setup or GPU but run slowly. If a native app still finds no Vulkan device or cannot
initialize EGL or GLX, its glibc is probably older than those drivers need. Use a Mesa
built for the app's libraries, such as the one from its nixpkgs. With `MESA` set to its
output path, set these with `env` on the app command:

- Vulkan: `VK_ICD_FILENAMES="$MESA/share/vulkan/icd.d/lvp_icd.x86_64.json"`
- EGL: `LIBGL_DRIVERS_PATH="$MESA/lib/dri"` and
  `__EGL_VENDOR_LIBRARY_FILENAMES="$MESA/share/glvnd/egl_vendor.d/50_mesa.json"`
- GLX: `LIBGL_DRIVERS_PATH="$MESA/lib/dri"` and `LD_LIBRARY_PATH="$MESA/lib"`, plus any
  library paths the app needs

Chromium has no WebGL by default; pass it `--use-angle=swiftshader`.

To change a setting, put `env` on the app command; it always wins. Only do this
when the task needs it, because the output may then differ between hosts:

```sh
framewisp app run -- env GTK_THEME=Adwaita:dark your-app
framewisp app run -- env -u TZ your-app
framewisp app run -- env HOME="$HOME" XDG_CONFIG_HOME="$HOME/.config" your-app
```

The last form restores the user's home and config, such as a logged-in profile.
Prefer an app's own option when it has one, such as Chromium's
`--user-data-dir=PATH`. Tools that keep state under `HOME`, such as `cargo`, `uv`
and `nix`, may fail or start cold under `run`, so build first and `run` the built
program, or use a virtual environment. Without Nix,
`run` fails until `FRAMEWISP_FONTCONFIG_FILE` names a Fontconfig file,
`FRAMEWISP_SOFTWARE_DRIVERS` names a directory of Mesa software drivers, and
`FRAMEWISP_PORTAL` and `FRAMEWISP_PORTAL_GTK` name the `xdg-desktop-portal` and
`xdg-desktop-portal-gtk` programs.

File dialogs that a native app opens through the XDG desktop portal work like any other
window: use `inspect`, `click`, `type` and `key`. Their controls are deeply nested,
so pass `inspect` `--max-depth 20 --max-nodes 1000`. They open in the app's private
`HOME` unless the app names a folder, so type an absolute path to reach other
files. Only file dialogs are supported; opening URIs, settings and other desktop
portals are not. `env` on the app command does not change the dialog, and an app
started under its own `dbus-run-session` cannot open one. In a Flatpak app the
dialog opens, but the app receives no file. GTK 4 warnings in `app.log` about the
Settings and Inhibit portal versions are harmless.

When a problem may come from the user's own setup, such as their fonts, theme,
locale, time zone or app profile, add `--real-env` to `run`. The app then gets
the environment framewisp was started with, as if the user had launched it,
apart from the private display and buses. It uses the user's real profile, so
its writes and any settings or data you change there remain after the session;
ask before changing them. If the user already has the app open, that copy may
take over the launch or the app may refuse to start; ask the user to close it,
or point the app at a separate profile. Use it only for that kind of debugging,
because its screenshots and clips can differ between hosts, and Vulkan or OpenGL apps
may not start with the host's drivers. To show a difference,
compare it with a default session of the same app.

Start the demo app on a private display in a terminal or background tool session.
Use a distinct session name and a fresh working directory, wait for
`Session ready:`, and keep the runner alive. The app may still be drawing its
first frame:

```sh
check_dir=$(mktemp -d /tmp/framewisp-check.XXXXXX)
cd "$check_dir"
framewisp demo run -- framewisp-demo
```

From another command session, change to the working directory chosen above and
create the batch file there.
These coordinates target the bundled demo app's text field at the default display
size. The first wait checks that the fresh demo app's empty entry is accessible before
sending input; the last checks its resulting label:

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

Read the JSON: `status: "completed"` and `verified: true` mean the requested
accessible conditions passed at their observation times. No success PNG is
captured or needs image inspection. Input-only batches have `verified: null`;
successful input alone does not verify app state or appearance.

To exercise failure, repeat with a fresh demo app session and working directory,
changing only the last `equals` to `"Entered: Wrong"`. The batch exits 1 with
`verified: false`, `status: "failed"`, `failed_phase: "check"`, and `failed_index: 4`.
Read `error` and `results[4].observation` (including its `status`, matches, reasons,
hints, and errors). Inspect the failure PNG at the absolute path in `artifacts`;
if that screenshot failed, read `failure_screenshot_error`. The fresh working directory
keeps the optional screenshot filename unused. Do not blindly replay completed input.

For an unfamiliar app, use `inspect` to find a control. When `display_bounds` is
present, its center can be passed directly to `click` or other pointer commands:
`x + width // 2`, `y + height // 2`. These bounds include the window's display
offset and exclude server-side borders and title bars. Query again after moving
or resizing a window. Inspection is not atomic, and the app can change after it.

If `display_bounds` is null, read `display_bounds_reason` and capture a screenshot
to choose the pointer target. Reasons include missing or ambiguous windows,
window changes during inspection, and unsupported geometry or display transforms.
The original `bounds` field remains window-relative and cannot be used directly
as display coordinates. A visual fallback is also useful when checks cannot
expose the result; choose a delay for the app's visual timing:

```sh
framewisp demo screenshot --delay 0.3 "$check_dir/visual.png"
```

When finished, stop the session:

```sh
framewisp demo stop
```

The successful primary path uses three CLI invocations: run, batch, stop, with
zero images inspected. The optional visual fallback adds one screenshot and image
inspection. Use `status` if session health is uncertain. Ctrl+C or SIGTERM to the
runner also stops it. `status` and `stop` require a connected headless session; the user ends an
attached or teaching session with Ctrl+C in its terminal.

## Accessible text and state

For supported headless apps, use a bounded query to discover controls or read
state without interpreting an image:

```sh
framewisp demo inspect --json --role button --name 'Apply text'
framewisp demo inspect --json --role 'text box'
framewisp demo inspect --json --role label --text 'Applied:'
```

Role is a case-insensitive exact toolkit name. Name/text are case-insensitive
substrings; filters combine with AND. Demo app roles include `button`, `text box`,
`checkbox`, and `slider`. Qt may use different names.

Read JSON even when the command exits 1. Only `status: "ok"` exits zero. A complete
empty result means no match in the exposed tree. `partial` reports traversal or
text limits and failed objects; `timeout` reports an exhausted budget;
`unsupported` means no app currently exposes a control; `unavailable` means the bus or
registry could not be reached. Startup can temporarily appear unsupported.
Do not treat incomplete results as proof of absence. Read `reasons`, `hints`,
`longest_call_ms`, and `errors` before retrying:

- `app-unresponsive`: a failed app call used at least 80% of the entire query
  budget. Wait and retry, or take a screenshot. Raising limits may only prolong
  the wait. This is a timing heuristic, not proof the app has hung.
- `timeout` without `app-unresponsive`: raise `--timeout` up to 10 seconds.
  Check `longest_call_ms`; an app that blocked late in traversal may also time out
  without the unresponsive reason.
- `max-depth` or `max-nodes`: raise the named flag up to 64 or 4096 respectively.
  Filters do not prune the tree, so narrower filters cannot fix these limits.
- `limit`: narrow role/name/text filters, or raise `--limit` up to 100.
- `unavailable-object` or `stale-object`: retry once after the UI settles. Failed
  calls in `errors` identify the bus name, object path, method, and duration.
  Persistent failures need a screenshot; raising limits does not repair objects.
- `text-limit`: a fixed cap of 1024 characters per object. There is no flag to
  raise it. Use screenshots for omitted visual content.

Use a screenshot when accessibility is missing.
Deep accessibility traversals can crash some Qt apps. Raising `--max-nodes` can
increase that risk; keep the default 256-node budget unless more is needed.
If the app exits, the runner and later commands report its exit code or signal
and the path to `app.log`. Start a new headless session with `run` to retry.

Check all matches. A button and its child label can share a name; add a role
filter instead of choosing the first. IDs are scoped to that observation and cannot
be reused. Re-query after input. Reads are fresh but not atomic. State flags
are what the app advertises, not proof that an action will succeed.
GTK may expose `sensitive` without `enabled` for an enabled control.

Bounds use window-relative toolkit coordinates. Use a screenshot for pointer
targets unless the window-to-screenshot transform is known. Demo app
controls work on Wayland and Xwayland. Qt Quick buttons work, but the tested
separate popup menu does not appear in its accessible tree. KolourPaint Flatpak
menus expose names/state, but its canvas still needs screenshots. Keep images
for appearance, layout, custom drawing, and omitted controls. Inspection is
unavailable in attached sessions and does not supply semantic clicks.

## Batch known actions

The primary example batches inputs and accessible checks. For a visual-only
outcome, batch the known inputs and an optional final screenshot instead.
Save this JSON to `visual-check.json`, then run
`framewisp demo batch --file visual-check.json`:

```json
{
  "steps": [
    {"action": "click", "x": 120, "y": 100},
    {"action": "type", "text": "HelloGUI", "interval": 0},
    {"action": "key", "chord": "Return"}
  ],
  "screenshot": {"path": "/tmp/result.png", "delay": 0.1}
}
```

Each step is an action, named by `"action"` (`move`, `click`, `drag`, `scroll`,
`type`, or `key`), or a check, named by `"check"` and described below. Batches run on headless
Wayland and Xwayland. Parameters use the CLI names without `--`; `modifier` is
an array of lowercase names, such as `["ctrl", "shift"]`. Defaults match the
individual commands. Set `interval: 0` for unpaced typing; omit it for the usual
0.08 seconds between characters. Explicit pacing and screenshot delay stay in effect.

The whole request is validated before input. Unknown fields are errors. Limits
per batch are 256 steps, 16,384 typed characters, 10,000 scroll ticks, and 300
seconds of requested pointer/typing/key-hold/modifier-lead/drag/screenshot pacing and check deadlines. The file and serialized request
must each fit in 1 MiB. At least one step is required. The screenshot is optional;
its delay defaults to zero. Relative screenshot paths use the CLI's working directory.
Use a new PNG filename in an existing directory; session files and existing files
are rejected. Recording, lifecycle commands, and loops cannot go inside a batch. Attached sessions do not support batches.

The runner serializes the whole batch, including the screenshot, with other input jobs.
JSON on stdout includes `status`, `results` (zero-based index, `action` or `check`,
status, error, duration), `completed_steps`, `failed_index`, `failed_phase`,
`duration_seconds`, `screenshot_seconds`, `artifacts` (absolute PNG paths), and `error`.
Per-step durations use the key `duration_seconds`. Times exclude queue wait;
screenshot time includes its requested delay. Exit code is 0 for completion, 1 for
runtime/session failure, or 2 for invalid CLI/file input. Rejection before execution
may report only an error on stderr, without result JSON.

Execution stops at the first runtime failure. Inspect completed results and
`failed_index`; the failed step may itself have sent some input. A failed final
`screenshot` has `failed_phase: "screenshot"` and a null failed index. A failed
`failure_screenshot` keeps the original failure's phase and index and adds
`failure_screenshot_error`. No step is rolled back or
retried. If the connection dies before a reply, the outcome may be partial: inspect
the app and `inputs.jsonl` before deciding what to do next. Disconnecting cancels
queued work or the remaining running batch and releases held keys/buttons. Session
stop does the same. The completed inputs remain in the app.

A successful screenshot is an artifact, not proof that the app finished processing.
Inspect it or check an app-specific acknowledgement before claiming success.
Each input retains its own log records and any caption its clip selects.

Before an X11 batch sends input, the worker checks all its mapped characters
against the session's 128-character mapping limit, including mappings allocated
by earlier queued jobs. A capacity failure returns no step results, zero completed
steps, `failed_phase: "validation"`, and the index that exceeds the limit.

## Verify known outcomes

When the expected accessible result is known, include a `wait` after input instead
of choosing a fixed sleep and interpreting a screenshot. Use `assert` for a single
observation. Both require an explicit timeout greater than 0 and at most 10 seconds:

```json
{
  "steps": [
    {"action": "type", "text": "HelloGUI", "interval": 0},
    {"action": "key", "chord": "Return"},
    {"check": "wait", "timeout": 5, "condition": {"role": "label", "name": "Entered:", "field": "text", "equals": "Entered: HelloGUI"}}
  ],
  "failure_screenshot": {"path": "/tmp/failed.png"}
}
```

Conditions select by role and/or name using inspection's matching rules. Exactly
one match in a complete observation is required. Duplicate matches fail; narrow
the selector rather than selecting the first. Text/name equality is exact and
case-sensitive. `value` compares a finite number. `checked` compares a boolean on
a checkable control; indeterminate is unknown. `enabled` compares a boolean using
either AT-SPI sensitive or enabled. This rule covers the demonstrated GTK/Qt
controls, not every toolkit. Missing or stale objects, unsupported apps, partial
observations, and timeouts cannot satisfy a check. There is no absence assertion.
Wait queries again after an incomplete observation or a missing match until its deadline; assert does not.
By default, queries use depth 8, 256 nodes, two matches, and at most two seconds per query.
For larger/deeper trees, add
`"limits": {"max_nodes": 1024, "max_depth": 16, "timeout": 5}` to each
needed `baseline`, `wait`, or `assert` step. Node/depth limits must be integers
in 1..4096 and 1..64 respectively; `limits.timeout` must be greater than 0
and at most 10 seconds. Omitted fields keep their defaults. Each query gets the
smaller of `limits.timeout` and the remaining step deadline. Increase
both time budgets when needed. Structural cap errors name `limits.max_nodes`
or `limits.max_depth`; a longer wait alone cannot fix those caps. Partial
observations still fail. At hard maxima or for unresponsive apps, use screenshots.

A state check may pass immediately on an existing value. To require a transition,
put `{"check": "baseline", "timeout": 2, "condition": ...}` before the input,
then add `"after": INDEX` to the wait, referencing that baseline's zero-based index.
Use the identical condition in both. The baseline must read a unique nonmatching
value. Limits may differ between baseline and wait. A failed or
incomplete baseline stops the steps after it. The wait resolves the selector afresh,
allowing a replacement control. Observation IDs are diagnostic, not reusable handles.
This proves observed nonmatching then matching state, not input causation.

Read `verified` as well as `status`. True means all requested checks passed; null
means no wait/assert verified app state. Failure stops the batch and sets verified
to false. Each check returns its condition, last observation, observation count,
configured `limits`, and duration. `failed_phase: "check"` identifies failed checks. Optional
`failure_screenshot` uses `screenshot`'s path/delay schema, runs only on failure, and is
skipped on cancellation. Its errors appear separately in `failure_screenshot_error`.
Checks retain per-input results and do not create captions. Keep screenshots for
visual-only state and accessibility gaps.

## Recording

To record just a demonstration, start recording after setup, perform the inputs,
then stop recording. Use a new clip destination:

```sh
framewisp demo record-start /tmp/demo.mp4
# Perform the interactions to demonstrate.
framewisp demo record-stop
```

Recording works only in headless sessions, so clips come only from them. It
requires even display dimensions and produces a silent MP4 clip. Only one clip may be active. Normal runner
shutdown also finalizes it. The clip does not appear at its destination until it
is finalized, so don't poll for it during recording. Framewisp records to a hidden
`.framewisp-clip-*` directory beside it, so the clip destination's
directory must be writable and support hard links. After a killed runner, `recover` prints the interrupted clip's path as
`interrupted_clip`. Text captions are off by default. For a clip that needs
them, use `--pointer-captions modifiers` for shortcuts such as Ctrl+Click or
`--pointer-captions all` for every pointer action. Use `--key-captions non-text`
for Ctrl/Alt shortcuts and named keys such as Return and arrows. Use
`--key-captions all` when the clip should show literal keystrokes, chords that
include one, such as `z+Right`, and typed text.
The two flags can be combined.

Use `type --private` or `key --private` on individual inputs whose values should
be omitted from captions and input logs. For a batch, set `"private": true` on
the keyboard step. Logs always omit literal input, including Unicode text and
Shift-only printable keystrokes. Private actions also omit otherwise logged
shortcuts and named keys. Review artifacts before sharing because apps can
display or log the original input.

A click ping (a red ring) marks each click and drag press, and a translucent hold
disc follows each completed drag while its button is held. `--no-click-pings`
disables both for the clip. They appear only in clips. Wait about 0.5 seconds after a final
click before `record-stop` to preserve the full click ping animation.
Finalization adds time to stopping. If the recorder writes an unreadable file,
framewisp does not publish it; the file stays in a hidden directory and the error
names its path. If finalization fails on a readable clip, the raw clip remains
at the clip destination and the error names its path and cause (including
`finalization.log` when FFmpeg failed). If framewisp cannot publish the clip
there, it leaves any file there intact and the error names where the clip is.
Any of these failures stops the session.
On success, `record-stop` prints a JSON summary with `path`, `duration_seconds`,
`width`, `height`, and `size_bytes`, measured from the finished MP4.
`duration_seconds` is `null` for a clip with no measurable duration, and `width`
and `height` are `null` for a clip with no video stream. A null duration means the
clip has nothing to show, so record it again.

Use `run --record FILE --compact` or `record-start --compact FILE` to trim gaps
between commands during finalization. Each input keeps its full duration plus
1 second before and 2 seconds after; overlapping sections merge. The opening
1 second and closing 2 seconds also remain. Batch checks and screenshot delays remain in full, including failed/cancelled steps.
External sleeps can be cut. Delayed app responses, animations, and output in
removed gaps can be omitted; use a batch wait or leave compaction off when those
matter. Captions, click pings, and console output stay aligned with retained GUI
frames; console timestamps keep original clip time. Compaction is per clip, works with captions and `--console`, and leaves logs unchanged.
Timestamp-only check and screenshot spans live in `SESSION/activity.jsonl` without
conditions or error text. The summary reports the compacted clip's duration.

Use `run --record FILE --console` or `record-start --console FILE` to add a
console panel, a scrolling strip of the launched app's combined stdout/stderr, on the right and
640 pixels wide by default. `--console-position left|right|top|bottom` picks the
clip edge. `--console-size PIXELS` sets the console panel's width for left or right and its
height for top or bottom; the other dimension follows the GUI. The size must be even,
and the console panel needs at least 312 pixels of width and 118 of height, including the
dimension that follows the GUI. If the app prints scripts that draw larger than
ASCII, such as Thai, Devanagari or Vietnamese (taller rows) or Tamil (wider
letters), and the console panel's last row or line ends look cut off, add
`--console-cell-scale 1.1` (Tamil: 1.5, or 3.5 for text with many ஔ). It trades
rows and columns for room, and raises the minimum console panel size by the same factor. Each clip dimension is limited to 16384 pixels, and FFmpeg's frame size limit is about 16128x16384.
A rejected `record-start` leaves the app running.
The GUI and screenshots keep their original dimensions. Console panel lines show seconds
relative to the clip; negative timestamps identify earlier output kept for context.
ANSI formatting is stripped and carriage returns replace progress lines. No
terminal emulation or app buffering changes occur. Times describe when Framewisp
receives output, so buffered output can appear late. Output from separately
activated services is not captured. Every headless session keeps original bytes
in `app.log` and received UTF-8 text/timestamps in `console.jsonl`. Invalid UTF-8
uses replacement characters in the console panel. Console text follows the app-log policy,
so the input-content policy does not redact it. Finalization draws the console panel when the clip stops.

## Share evidence on GitHub

Review screenshots and finished clips before publishing. Follow the user's
repository and posting permissions; an upload publishes the file immediately.
Wait for `record-stop` or normal session shutdown to finish before using an MP4.

Use GitHub CLI 2.99.0 or newer with `--attach` (check `gh pr comment --help`).
Save the comment text in `/tmp/review.md`, following any required attribution,
then replace the PR number and repository in this example:

```sh
gh pr comment 123 --repo OWNER/REPO --body-file /tmp/review.md \
  --attach '/tmp/after.png#The verified result' --attach /tmp/demo.mp4
```

Use `gh issue comment` for issues. Repeat `--attach` for each file; images and
inline video players are appended unless the body references the same local path.
Image alt text follows `#`; videos have no alt text. Uploads require write access
and supported authentication, such as OAuth or a classic/fine-grained PAT, on
GitHub.com or GitHub Enterprise Cloud. If the flag, host, or access is unsupported,
ask the user to upload in the browser's comment editor.
Keep each PNG under 10 MB and MP4 under 10 MB for free plans (paid plans allow
up to 100 MB with the required access). Public-repository attachments are public.
Prefer direct attachments to a media branch that must be retained for its links.
See [GitHub's CLI attachment guide](https://docs.github.com/en/github-cli/github-cli/attaching-files-with-github-cli).

## Desktop share

For an existing desktop, ask the user to run `framewisp SESSION attach` in their
own foreground terminal and follow its instructions. Never start a desktop share
yourself or allocate a terminal to bypass its user confirmation. The user must
configure stop shortcuts, type `ATTACH`, approve the desktop dialog, and keep
the terminal open. Wait for `Attached:` before sending commands.

Other processes with access to the attached session's metadata and command
socket can issue commands. Portal approval grants the desktop share to the
attached session; it does not authenticate a particular agent.

When sharing is active, the user can open the framewisp sharing indicator's menu
and choose "Stop sharing". Its label is "framewisp desktop share is active".
KDE Plasma and COSMIC's status area support the tray protocol; GNOME needs an
enabled StatusNotifierItem/AppIndicator extension. The desktop controls placement,
overflow, panel auto-hide, and visibility, so registration does not guarantee a
visible indicator. If no compatible host is available, the attach terminal reports
that the indicator is unavailable and explains the shortcut and Ctrl+C stop methods.
The indicator disappears when the session ends, and framewisp registers a new one
for the next attached or teaching session, which needs fresh portal approval. Keep
emergency shortcuts configured. The indicator's menu needs a responsive runner, while
`--stop-sharing` can stop a suspended runner.

The emergency stop command is `framewisp --stop-sharing`, independent of SESSION. The documented
COSMIC bindings are Ctrl+Alt+Escape and Ctrl+Alt+Shift+Escape, so the shortcut also
works during a Shift gesture. An attached session shares the real pointer and keyboard;
input can reach any focused app, including one outside the captured monitor.
Screenshots cover the selected monitor. Attached sessions cannot record.

The user can suspend your actions without ending the share, with Enter in the
attach terminal or the sharing indicator's menu. Only the user resumes them:
never send input to the attach terminal or call the indicator's menu yourself.
A blocked action fails with "This ACTION action was not sent" or "was cancelled;
part of it may have reached the desktop". In Python, `SessionError.blocked`
gives `action_state` and `retry_after` (`None` when it depends on the user).
Screenshots and streams keep working. Do not retry blindly: the user may have
changed the desktop, so take a new screenshot before choosing the next action,
and check the effect of earlier actions before repeating any. While actions are
suspended, tell the user what you were about to do and wait for them to say they
resumed; do not probe by repeating actions. When `action_state` is
`resuming`, the user already resumed them: wait a few seconds and take a new
screenshot before acting, without asking the user to resume again. On GNOME on
Xorg, and on COSMIC on Wayland if the activity service is installed, the user's
own keyboard, mouse or touch input pauses your actions. When `action_state` is
`paused`, wait `retry_after` seconds, or a few seconds if it is `None`, then take
a new screenshot before acting.

If a click lands at the previous pointer position, stop sending input and
ask whether the user started the share with `--low-latency`. This shortens
the wait after pointer movement from 50 ms to 5 ms for clicks. Ask the user
to restart the share without the flag if it was enabled.

With the user's approval, `Client.stream()` can continuously view the selected
monitor and cursor. Readers can keep delivered frames after sharing ends.
Use `stream.after(frame, timeout=...)` and verify the pixels. Attached capture
time is unknown. Pass `frame.geometry_generation` to `client.click()` for
targets chosen from that frame. Teaching refuses subscriptions.

Use native PNG pixels at every scale. In an attached session, `screenshot --json PATH`
reports `path`, `width`, `height` and `geometry_generation`. Pass the generation to
`move`, `click`, `drag` or `scroll` with `--geometry-generation NUMBER`. If stale,
take a fresh screenshot and locate the target again. If null, pointer input
is unavailable. After a display layout change the user needs to reattach.

## Problems

Inspect the session's `dbus.log`, `accessibility.log`, `app.log`, `sway.log`, and
`wayvnc.log` for headless launch failures, or `recorder.log` and `finalization.log`
for recording failures.
The runner and every session command need access to the
private display sockets. Launching outside a sandbox does not grant later
sandboxed commands access. If the environment denies socket access, use its
normal permission process for both launch and session commands. Connection
errors can also mean the session exited; check the error and logs first.
If a command reports that the session was started by another version of
framewisp, `stop` is refused too. End the session as the message says, then
start it again with the version you are running.
If something goes wrong, ask the user for permission before filing an issue at
https://github.com/krscott/framewisp/issues. Agree on the report and any logs or
screenshots to include before submitting it.
