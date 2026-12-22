# framewisp requirements

Each requirement captures valuable behaviour or an invariant users rely on,
including latent durability, privacy, compatibility, and recoverability
guarantees. `GLOSSARY.md` defines the terms.

## Format

Write one requirement per bullet, as `- **R-AREA-N** [tag] Statement.` State
observable behaviour, not implementation, in short sentences.

Follow new or substantively changed requirements with a brief, indented
`Rationale:` paragraph. Explain why the guarantee matters, not how to implement
it; name non-obvious constraints when useful. Backfill existing rationales only
when relevant to the task, without a project-wide sweep. If the reason is unknown,
investigate or ask; never invent a rationale.

- The ID is stable. Never renumber or reuse an ID. To drop a requirement, keep
  its bullet and change its tag to `[retired]`.
- `[test]`: a test that `python -m pytest` or `nix flake check` runs covers it.
  Each covering test carries the ID in a comment.
- `[manual: how]`: no automated test yet. The text says how an agent checks it.
- `[retired]`: no longer required. Kept so the ID stays taken.

## Session naming and directories (SESSION)

- **R-SESSION-1** [test] A bare session name resolves to the same session
  directory from every subdirectory and symlink alias of one Git worktree.
- **R-SESSION-2** [test] Separate Git worktrees resolve one bare name to
  separate session directories.
- **R-SESSION-3** [test] A bare name never resolves to `./NAME`.
- **R-SESSION-4** [test] Framewisp rejects a bare name that is empty, contains
  NUL, is `.` or `..`, or is longer than 255 bytes.
- **R-SESSION-5** [test] When `TMPDIR` names a writable directory, new runtime
  directories are under it.

  Rationale: Some sandboxes make `/tmp` read-only and point `TMPDIR` at a
  directory that can be written.

- **R-SESSION-6** [test] `run` refuses a session directory that the caller
  does not own or that group or others can write. It creates no file in that
  directory.
- **R-SESSION-7** [test] `TMPDIR` does not change which session directory a bare
  name resolves to.

  Rationale: Each `nix develop` sets its own `TMPDIR`, and a sandbox can too.
  Agents start a session in one shell and send its commands from others.

- **R-SESSION-8** [test] Git ignores the session directories of named sessions,
  without a change to the project's own files.

  Rationale: They are inside the project, where an agent could otherwise commit
  logs by accident.

## App environment (ENV)

- **R-ENV-1** [test] The app receives the caller's environment with the
  private session settings applied and, by default, the sanitized settings
  (R-ENV-4, R-ENV-6, R-ENV-9). Variables from framewisp's Nix wrapper do not reach the
  app.

  Rationale: Agents in different environments should produce the same screenshots
  and clips by default, so the caller's environment is sanitized first and
  calling agents inject changes as needed. Lookup paths and app-specific
  variables stay because apps need them to start and configure themselves.

- **R-ENV-2** [test] The caller's Python settings, such as `PYTHONPATH`,
  `PYTHONHOME`, and `sitecustomize`, do not change how the installed Nix package
  starts.
- **R-ENV-3** [test] The app receives the caller's `PYTHONPATH`
  unchanged.
- **R-ENV-4** [test] By default, two headless sessions of the same framewisp and
  native app builds, at the same display size and backend and with the same app
  state, show the same pixels when their callers differ in locale, time zone,
  fonts, toolkit theme, scale, desktop identity, or home directory.

  Rationale: Agents in different environments should produce the same screenshots and
  clips by default, without knowing about an option.

- **R-ENV-5** [test] A variable set or removed on the app command, as in
  `run -- env NAME=value app` or `run -- env -u NAME app`, takes effect in the
  app, even when framewisp sanitizes that variable.

  Rationale: Sanitizing is the default, and calling agents inject changes into
  the environment as needed, so that path must always work.

- **R-ENV-6** [test] By default, each headless session gives the app private home,
  XDG config, cache, data, and state directories and a private `TMPDIR`. They
  hold no caller data, app writes to them do not reach the caller's home, and
  they are removed with the session's runtime directory.

  Rationale: The caller's home holds settings and fonts that change app output,
  so fixing variables alone would not give matching output. A caller that needs
  real state injects it (R-ENV-5) or uses the real environment (R-ENV-8).

- **R-ENV-7** [test] `run` fails before it starts a session when
  `FRAMEWISP_FONTCONFIG_FILE` does not name a file. The error names the variable
  and how to set it.

  Rationale: Host fonts would silently break R-ENV-4, so a missing font file must
  be a clear result, not a surprise.

- **R-ENV-8** [test] `run --real-env` gives the app the caller's environment
  with only the private session settings applied. Its home, XDG directories,
  `TMPDIR`, fonts, toolkit settings, graphics driver settings, locale, time zone
  and desktop identity reach the app, and framewisp does not change or remove anything in them.

  Rationale: Debugging issues caused by the user's environment needs that
  environment, which the sanitized default hides. Restoring it one variable at a
  time with `env` is error-prone and may not cover host fonts.

- **R-ENV-9** [test] By default, a native app draws Vulkan and OpenGL on both
  backends with only the software drivers that framewisp supplies, whatever
  drivers the host has or the caller selected. The host's implicit Vulkan layers do
  not load when the app's Vulkan loader supports `VK_IMPLICIT_LAYER_PATH`. The app's own libraries must be able to load the software drivers.

  Rationale: The host's drivers often cannot load into an app built against other
  libraries, or select a GPU that cannot draw on the headless display. The app then
  fails to start without a clear cause. Using the host's drivers as a fallback
  would let them change the output.

- **R-ENV-10** [test] `run` without `--real-env` fails before it starts a session
  when `FRAMEWISP_SOFTWARE_DRIVERS` does not name a directory with all the software
  drivers. The error names the variable and how to set it.

  Rationale: Falling back to the host's drivers would silently break R-ENV-9.

## Private portal (PORTAL)

- **R-PORTAL-1** [test] A file dialog that a native app opens through the portal
  appears on the headless session's display, on both backends and with
  `--real-env`. The app receives the path chosen in it.

  Rationale: Without a portal, such a dialog fails as if the user had cancelled
  it, so Open and Save are out of an agent's reach and the cause is hidden.

- **R-PORTAL-2** [test] A file dialog opens in the app's home unless the app
  names a folder, and it uses framewisp's GTK settings even with `--real-env`.

  Rationale: The directory framewisp was started from would make screenshots
  differ between callers. The caller's GTK settings can stop `inspect` from
  giving the dialog's controls `display_bounds`.

- **R-PORTAL-3** [test] The session bus can activate only the private portal and
  its file dialogs. The private portal does not offer opening URIs, screenshots,
  screen casts, or settings.

  Rationale: Other services can reach outside the session, show their own
  prompts, or change app output between hosts.

- **R-PORTAL-4** [test] `run` fails before it starts a session when a program the
  private portal needs is missing. The error names the variables that locate
  the programs.

  Rationale: The app would otherwise report a cancelled dialog, which hides the
  missing program.

## Display (DISPLAY)

- **R-DISPLAY-1** [manual: In `nix develop`, pin a shell to two CPUs with
  `taskset -c 0,1`. In it, start `stress-ng --cpu 8` from
  `nix shell nixpkgs#stress-ng`, then run 300
  `framewisp SESSION run --x11 -- python tests/input_probe.py` sessions, four at
  a time. After `app.log` shows `"event": "ready"`, set the shell variable
  `RUNTIME_DIR` to the `runtime_directory` value in that session's
  `session.json` and run
  `SWAYSOCK=$(ls "$RUNTIME_DIR"/sway-ipc.*.sock) swaymsg -t get_tree`. Every session
  must list a window named `Input probe` within 10 seconds.] An X11 app window
  always appears in Sway, even when the app never redraws after its first frame.

## Display streams (STREAM)

- **R-STREAM-1** [test] Subscribers to a headless or attached session share one live
  display stream. Capture starts on demand and ends with the last subscription.
  A waiting or stalled subscriber cannot hold up input, stop or another reader.

  Rationale: Readers need to see an action in progress. An abandoned reader
  must not interfere with the user ending the session.

- **R-STREAM-2** [test] Each stream frame exposes immutable display pixels at
  native resolution. Retained pixels stay readable after later frames, closing
  the subscription and stopping the session.

  Rationale: A reader may compare two frames or finish examining a frame
  after the app exits. Reusing its pixels would silently change the evidence.

- **R-STREAM-3** [test] A subscriber can read the latest frame or wait for a
  strictly later sequence or, when known, capture time. An idle display needs no repeated
  frames. Receipt time never substitutes for capture time.

  Rationale: A frame received after an action may have been presented before
  it. Readers need to distinguish these times when checking a result.

- **R-STREAM-4** [test] A wait can time out without ending the subscription.
  Closing interrupts waits. A subscription never follows a replacement session
  or accepts another subscription's frame as its reference.

  Rationale: A quiet display can stay unchanged indefinitely. Restarting in
  the same directory can produce an unrelated display and sequence.

- **R-STREAM-5** [test] Refusing a subscription or losing capture leaves an
  otherwise usable session running.

  Rationale: A reader's failure must not cost the user the app's unsaved work.

- **R-STREAM-6** [test] Stream frames report when the cursor may be present,
  including while recording.

  Rationale: A cursor can hide pixels that an agent checks. Stopping a
  recording does not guarantee those pixels have been repainted.

- **R-STREAM-7** [test] An attached subscription requires the current share
  token and a ready session. Only the runner opens the approved monitor's
  capture source. Teaching sessions refuse subscriptions. Ending or revoking
  the share ends delivery, including pending waits.

  Rationale: A subscription must stay within the user's approval even if the
  same directory or socket is reused.

- **R-STREAM-8** [test] Attached streams skip a leftover initial frame when
  a newer one arrives within 100 ms. Frames follow native size changes and
  use the same geometry generations as screenshots. While streaming, pointer
  input verifies geometry against the live source without starting another capture.

  Rationale: An agent acting on a frame needs current coordinates without the
  delay and stale initial samples of reopening the source.

- **R-STREAM-9** [test] The user can request lower PipeWire latency for
  display streams with `attach --low-latency`. The PipeWire request applies
  only while streaming (see R-ATTACH-10 for click timing). Ordinary shares
  and one-shot screenshots keep the default timing.

  Rationale: Faster capture can cost more CPU even on an idle desktop.
  The person sharing the monitor chooses for all readers.

## Input (INPUT)

- **R-INPUT-1** [test] The app's seat keeps one pointer and one keyboard
  between CLI commands.
- **R-INPUT-2** [test] `key` sends punctuation shortcuts, such as `Ctrl+,`,
  with exactly the requested modifiers.
- **R-INPUT-3** [test] The CLI and the runner reject invalid command arguments
  before they send any input.
- **R-INPUT-4** [test] A rejected input command does not affect later input.
- **R-INPUT-5** [test] A cancelled, disconnected, or stopped command releases
  its held keys and buttons.
- **R-INPUT-6** [test] Clipboard copy and paste in the app work across input
  commands.
- **R-INPUT-7** [test] A chord can name several keys besides its modifiers. `key`
  holds them all down together for the `--hold` time. It presses them in the
  order written and releases them in reverse.

  Rationale: Games and emulators need keys held, often several at once, to move.

- **R-INPUT-8** [test] By default, `key` holds its chord for 0.05 seconds, in
  headless and attached sessions.

  Rationale: Games and emulators read the keyboard once per frame and miss a tap
  that ends before they look. The default lasts longer than a frame at 30 fps, so
  a tap works without a flag.

- **R-INPUT-9** [test] By default, a modifier goes down at least 0.05 seconds
  before the keys or button it modifies and comes up at least 0.05 seconds
  after them, in headless and attached sessions. `--modifier-lead` changes that
  time, and 0 removes it.

  Rationale: Apps that poll input once per frame must see the modifier already
  held. Otherwise Dolphin reads Shift+F8 as both F8 (load state) and Shift+F8
  (save state).

- **R-INPUT-10** [test] `type` enters the text it accepts exactly, in headless
  Wayland and X11 sessions. Each character keeps its case, including uppercase
  letters and Shift punctuation beside non-ASCII text. A command an X11 session
  cannot map enters nothing.

  Rationale: Xwayland can ignore Shift sent through XTest, so X11 text needs
  keys whose character does not depend on Shift.

## Batches (BATCH)

- **R-BATCH-1** [test] A batch validates all its steps and its screenshot
  before it sends any input.
- **R-BATCH-2** [test] No other input runs during a batch, including during
  its final screenshot.

## Checks (CHECK)

- **R-CHECK-1** [test] A check passes only on a complete observation with
  exactly one readable match. A partial observation never passes a check.
- **R-CHECK-2** [test] A transition wait runs only after its baseline observed
  a nonmatching value.
- **R-CHECK-3** [test] Input completion and a screenshot alone never set a
  batch's `verified` to true.
- **R-CHECK-4** [test] With raised limits, checks verify controls
  deeper than 32 levels in the accessibility tree.

## Inspection (INSPECT)

- **R-INSPECT-1** [test] `inspect` uses only the session's private buses and
  Sway socket. It never uses the caller's desktop bus or `SWAYSOCK`.
- **R-INSPECT-2** [test] A pointer action at the centre of a control's
  `display_bounds` activates that control. This includes controls in offset
  windows and embedded dialogs.
- **R-INSPECT-3** [test] When the window mapping or geometry is uncertain,
  `display_bounds` is null and `display_bounds_reason` gives the cause.
- **R-INSPECT-4** [test] A vanished or defunct object makes an observation
  partial. It never yields a complete observation with no match.
- **R-INSPECT-5** [test] When a stalled app call uses most of the query budget,
  `inspect` reports `app-unresponsive`.
- **R-INSPECT-6** [test] An unresponsive app does not block runner `status` or
  `stop`.
- **R-INSPECT-7** [test] `inspect` reports `unsupported`, not a complete
  observation with no match, when neither the app nor a file dialog exposes a
  control.

  Rationale: An agent told that a control does not exist would not fall back to
  a screenshot.

## Input logs and overlays (LOG)

- **R-LOG-1** [test] `inputs.jsonl` always omits typed text and literal key
  characters. Captions show those values only in clips with `--key-captions all`.
- **R-LOG-2** [test] Captions appear only in clips, never in screenshots.
- **R-LOG-3** [test] Click pings appear only in clips, never in screenshots.
- **R-LOG-4** [test] Clips have no text captions by default.
  `--pointer-captions all` captions moves, clicks, drags, and scrolls.
  `--pointer-captions modifiers` captions only clicks and drags with a modifier.
  `--key-captions all` captions key and type actions.
  `--key-captions non-text` captions Ctrl/Alt shortcuts and chords of only named
  non-printing keys. The two options can be combined for a clip.
- **R-LOG-5** [test] Caption options do not change `inputs.jsonl`.
- **R-LOG-6** [retired] Framewisp rejects `--captions` combined with `--no-captions`
  before it starts a session or a clip.
- **R-LOG-7** [test] An incomplete last line in `inputs.jsonl`, as left by an
  interrupted write, does not fail finalization, including after later inputs
  are appended.

  Rationale: Clips remain usable when input logging resumes after an
  interrupted write.
- **R-LOG-8** [test] A newline-terminated line in `inputs.jsonl` that is not
  valid JSON fails any finalization that reads the log (R-REC-10).
- **R-LOG-9** [test] `key --private`, `type --private`, and a keyboard batch
  action with `"private": true` suppress the action's caption in every mode.
  The log keeps the action's timing and outcome and omits its key or text value.

## Recording (REC)

- **R-REC-1** [test] Recording rejects a clip destination that already exists.
  A clip or batch screenshot never replaces an existing file, including one
  created after the destination was checked.
- **R-REC-2** [test] Recording rejects an odd display width or height.
- **R-REC-3** [test] The clip of an active recording is finalized as a playable
  MP4 when the app exits, on SIGINT, on SIGTERM, and on `stop`.
- **R-REC-4** [test] Recorded colours match screenshot colours.
- **R-REC-5** [test] By default, a clip shows a click ping at each press of a
  `click` or `drag`. Each press of a double click has its own click ping. While
  a completed drag holds its button, a translucent hold disc follows the
  pointer, and it fades after the release. A drag that began holding before the
  clip shows its hold disc from the clip's first frame. `scroll` and `move` show
  neither.

  Rationale: Viewers can tell a click from a drag and see where the button was
  held and for how long.

- **R-REC-6** [test] A click ping is centred on the pointer position of its
  event. It starts within 0.05 seconds of that event. A hold disc is centred on
  the pointer position while its drag holds the button. It starts to fade within
  0.05 seconds of the release.
- **R-REC-7** [test] `--no-click-pings` removes click pings and hold discs from
  that clip only.
- **R-REC-8** [test] In a compacted clip, a click ping stays at the retained
  position of its event. A hold disc follows the pointer as it was at each
  retained frame. Each keeps its full duration unless the clip ends first.
- **R-REC-9** [test] With `--console`, click pings and hold discs keep their GUI
  positions. They never draw on the console panel.
- **R-REC-10** [test] When the recorder writes a readable clip and finalization
  fails before publishing it, the raw clip remains at the clip destination, or
  under R-REC-18 at another path. The error names where.
- **R-REC-11** [test] Caption options do not change click pings or hold discs.
- **R-REC-12** [test] `--console-position` places the console panel on the left,
  right, top, or bottom edge of the clip. The default is right.
- **R-REC-13** [test] `--console-size` sets the console panel width for `left`
  and `right`, and its height for `top` and `bottom`. The default is 640
  pixels.
- **R-REC-14** [test] A console panel does not scale or crop the GUI in the
  clip. It does not change input coordinates or screenshots.
- **R-REC-15** [test] With `--console`, a caption stays centred on the GUI. It
  never draws on the console panel.
- **R-REC-16** [test] Framewisp rejects a console panel that it cannot encode or
  that cannot show readable text, before it starts a clip.
- **R-REC-17** [test] A rejected console panel leaves the app running.
- **R-REC-18** [test] When framewisp cannot publish a clip at its clip
  destination, such as when a file takes it first or its directory is no longer
  writable, framewisp leaves any file there intact. The clip remains at another
  path with whatever finalization completed, raw if finalization failed before
  publishing (R-REC-10), and the error names that path.
- **R-REC-19** [test] Framewisp rejects a clip destination on a filesystem
  without hard links before it starts the clip, and the error names that limit.
- **R-REC-20** [test] After the runner is killed during a clip, `recover` reports
  the path of the interrupted clip. That clip does not block later clips.
- **R-REC-21** [test] `screenshot` and a batch screenshot reject their own session's
  active recording's clip destination, directly or through a symlink. The
  recording continues, and `record-stop` publishes the clip at that
  destination.
- **R-REC-22** [test] A finished clip with no measurable duration does not end
  the session or fail shutdown. `record-stop` reports `duration_seconds` as `null`.
- **R-REC-23** [test] Captions and console panels render with the configured
  font file. The caller's home directory and user font configuration do not
  change them.

  Rationale: Agents in different environments should produce the same clips by
  default, including the text framewisp draws on them.

- **R-REC-24** [test] Printable ASCII text in a console panel stays inside the
  console panel at every accepted position and size. A line longer than the
  console panel wraps instead of running past its edge.

  Rationale: Agents read the console panel to see app output. Text cut off at the edge
  hides that output without any sign.

- **R-REC-25** [test] `--console-cell-scale` makes framewisp assume each console
  text cell is that many times the console font's cell, in both directions. Rows
  and columns shrink to fit, so text that draws larger than the console font,
  such as Thai or Devanagari, can stay inside the console panel. The default is
  1.

  Rationale: Agents can make room for scripts that draw larger without
  framewisp measuring every font.

- **R-REC-26** [test] When the recorder writes an unreadable clip, framewisp
  does not publish it at the clip destination. The file remains at another path
  and the error names that path.

  Rationale: `wf-recorder` can exit 0 after failing to write an MP4 trailer,
  leaving a truncated file. Refusing to publish it keeps an unplayable file from
  looking like a finished clip while preserving it for inspection.

## Lifetime and recovery (LIFE)

- **R-LIFE-1** [test] Stopping a session ends every app descendant, including
  detached and double-forked descendants.
- **R-LIFE-2** [test] After a normal stop, or when the app fails to start, no
  session process, private socket, or runtime directory remains.

  Rationale: Agents often launch apps that fail, and leftovers from repeated
  failed starts would build up as stray processes and X displays.

- **R-LIFE-3** [test] After the app exits, later session commands report its
  exit code and the `app.log` path.
- **R-LIFE-4** [test] After the runner is killed, `recover` makes the session
  directory usable again.
- **R-LIFE-5** [test] Recovery refuses a damaged or symlinked session lock,
  recovery journal, or runtime directory. It also refuses a recovery journal
  whose recorded identities do not match: one copied into a different session
  directory, or one whose recorded session lock or runtime directory identity
  differs from the one present, as when either was copied or replaced. A
  same-user program that deliberately rewrites them so they verify is out of
  scope.

  Rationale: Copies, damage and accidental replacement are honest mistakes, and
  they must not delete a live session. A same-user program can already remove
  these files directly, so framewisp cannot stop it.

- **R-LIFE-6** [test] The runner of a headless session rejects a request on
  its command socket that names a session directory other than its own. A
  session command that uses the command socket sends such a request when it is
  run from a copy of that session's metadata in another directory.
- **R-LIFE-7** [test] When recovery cannot verify the session lock, the recovery
  journal, or the runtime directory, or holds the session lock but still cannot
  confirm that every supervisor finished cleanup, it removes nothing and its
  error gives manual cleanup steps.
- **R-LIFE-8** [test] After the runner of an attached or teaching session is
  killed, `run` starts in its session directory without manual cleanup, and
  `recover` removes its session metadata. Such metadata never authorises
  removing a headless session's runtime directory.

  Rationale: Such a session leaves nothing else in its session directory that
  needs cleanup, so a refusal would only hand the user a file to delete.

## Desktop shares (ATTACH)

- **R-ATTACH-1** [test] `attach` starts only from a foreground interactive
  terminal after the user types `ATTACH` exactly.
- **R-ATTACH-2** [test] `attach` refuses to start when `XDG_RUNTIME_DIR`
  (`/run/user/UID` when it is unset), or framewisp's directory in it, is not
  private or not owned by the user.
- **R-ATTACH-3** [test] While a desktop share is active, framewisp offers a
  compatible tray host a sharing indicator that says a desktop share is active.

  Rationale: The sharing indicator tells the user that an agent has their desktop, even
  when the terminal is hidden.

- **R-ATTACH-4** [test] The sharing indicator's stop action ends the desktop
  share.

  Rationale: The user may have no visible terminal when they need to take back
  the desktop.

- **R-ATTACH-5** [test] Before the user confirms, `attach` explains continuous
  viewing and names `framewisp --stop-sharing` and Ctrl+C as ways to stop. On
  GNOME on Xorg and COSMIC on Wayland, it also explains that framewisp watches
  for physical input (R-TAKEOVER-14) and that this does not replace the ways to
  stop.

  Rationale: The user needs to know how to end the desktop share before
  granting it, whether or not a sharing indicator appears, and must consent to
  being watched.

- **R-ATTACH-6** [manual: On each supported desktop, allow the sharing
  indicator if the desktop requires it, then run `attach`. Check that the
  indicator is visible and that its stop action ends the desktop share.] A
  compatible desktop shows the sharing indicator to the user while a desktop
  share is active.

  Rationale: The host decides what appears on screen, so only a check on that
  desktop proves that the user can see the sharing indicator.
- **R-ATTACH-7** [test] A screenshot in an attached or teaching session skips a
  leftover first frame when the desktop sends a newer frame within 100 ms.

  Rationale: Agents act on screenshots. A stale frame makes input that already
  finished look ignored. GNOME can deliver a frame from an earlier capture
  first, with no timestamp to detect it.

- **R-ATTACH-8** [test] Attached moves, clicks, scrolls and drags use native
  screenshot pixels. Check all targets against the frame before sending any
  input and map them to the shared monitor's portal coordinates. Refuse
  pointer commands when the mapping is unknown or a display change has
  invalidated it. Keep screenshots and keyboard input available.

  Rationale: The compositor can use a different scale from the video stream.
  Guessing the scale could send a click to the wrong control.

- **R-ATTACH-9** [test] An attached screenshot reports its geometry generation
  when pointer mapping is available. A pointer command that specifies a
  generation must match the current one before any input is sent.

  Rationale: An old target can still fall inside a resized display.

- **R-ATTACH-10** [test] After moving the pointer, an attached `click` waits
  50 ms before the first button press, or 5 ms with `attach --low-latency`.
  This choice applies throughout the share, including between subscriptions.
  Timing stays the same for modifiers, drags, scrolling and the interval
  between clicks in a double-click.

  Rationale: The portal can acknowledge motion before the desktop applies it.
  Even a low-latency click needs time for the pointer to reach its target.

- **R-ATTACH-11** [test] In an attached session, Enter in the attach terminal
  suspends actions that are enabled, paused or resuming (R-TAKEOVER-12). A lone
  empty line resumes suspended actions once no other line or Ctrl+D has been
  typed in the terminal for 2 seconds since they became suspended; either
  restarts that delay. Input typed before `Attached:` is discarded. The sharing
  indicator offers "Suspend actions" while actions are not suspended and
  "Resume actions" while they are.

  Rationale: The user can hold the agent off from either place. A repeated
  keypress, or input still arriving from a cancelled action, must not undo a
  suspension.

- **R-ATTACH-12** [test] The attach terminal announces each change of action
  state, and the sharing indicator shows the current action state with its own
  icon and label.

  Rationale: The user must know whether the agent can act without inferring it
  from the agent's behaviour.

- **R-ATTACH-13** [test] A desktop share stops, as a user stop does, when the
  login session whose desktop it shares is asked to lock, is reported locked,
  stops being the active one on its seat or ends, or when the computer prepares
  to sleep. It does not start while that login session is reported locked,
  inactive or ended, and stops once framewisp can no longer check it.
  Framewisp places the share's runner as it places processes for activity
  reports (R-ACTIVITY-1), except that the runner's own login session counts
  unless it has neither a seat nor a graphical desktop, as for an ssh login.
  When logind runs but cannot place the runner, the share still starts, the
  terminal says that locking will not stop it, and preparing to sleep still
  stops it, as does losing the system bus. When the system bus or logind is
  unavailable, the share still starts and the terminal says that neither
  locking nor sleeping will stop it. A login session also counts as locked while COSMIC's locker has
  its lock file in the runtime directory.

  Rationale: The user expects locking, switching users, logging out or sleeping
  to hand nothing to an agent; returning needs fresh consent. Only the user's
  own login session counts, so another user's lock does not end the share.
  Sleep affects every login session, so it needs no placement.
  Desktops started from a text login run in a login session that is not
  graphical. Some desktops, such as COSMIC, do not report every lock to logind,
  and framewisp cannot see those locks except through COSMIC's lock file, whose
  absence does not show that the desktop is unlocked.

## Takeovers (TAKEOVER)

- **R-TAKEOVER-1** [test] Physical input while actions are enabled is a
  takeover, which pauses the attached session's actions or, under
  R-TAKEOVER-3, suspends them.

  Rationale: The user must be able to take back their desktop at once, without
  first finding the terminal or the sharing indicator.

- **R-TAKEOVER-2** [test] A pause ends after 5 seconds without physical input.
  Holding a key or button counts as physical input.

  Rationale: Actions must not resume during short gaps in the user's own work,
  or in the middle of a drag or a held key.

- **R-TAKEOVER-3** [test] Actions are suspended when physical input continues
  for 15 seconds after a takeover without the pause ending, or at the third
  takeover within 60 seconds. Input during a pause is not a new takeover.

  Rationale: Long or repeated takeovers show that the user wants the desktop
  back. Resuming between them would make the agent fight the user.

- **R-TAKEOVER-4** [test] The user can suspend actions at any time, whether or
  not framewisp observes physical input. Only the user's explicit resume ends a
  suspension. A resume forgets earlier takeovers.

  Rationale: The user needs a way to hold the agent off without ending the
  desktop share, including on desktops where takeovers cannot be detected.

- **R-TAKEOVER-5** [test] When actions are paused or suspended, an attached
  session cancels the action in progress and releases its held keys and
  buttons. It refuses every action it received before then, even after actions
  are enabled again, and never replays one.

  Rationale: The user's takeover must win at once, and input already waiting in
  the session must not reach the desktop after the user changed it.

- **R-TAKEOVER-6** [test] While actions are paused, suspended or resuming, an
  attached session refuses a new action without sending any input. Each blocked
  action's reply names the action state, says when to retry if known or that it
  depends on the user, and asks the agent to look at the desktop again before
  acting. While actions are resuming, it says that the user already resumed them.

  Rationale: An agent must tell a blocked action from a failure and know when
  to retry, without repeating input chosen for a desktop that has changed.

- **R-TAKEOVER-7** [test] Screenshots, streams and stopping the desktop share
  work in every action state.

  Rationale: Blocking actions must not hide the desktop from the agent or keep
  the user from ending the share.

- **R-TAKEOVER-8** [test] An attached session learns of physical input only
  through activity reports. Input at least 1 second after the latest report,
  with no key or button held since then, is reported at once. Other input is
  reported within 250 ms, at most once per 250 ms, at a time that does not
  depend on when within that period it occurred. Reports never say which key,
  button or device produced input, or where the pointer is, and no log of input
  is kept.

  Rationale: The takeover rules need no more, and the timing of individual
  keystrokes can reveal what the user types; replies to blocked actions
  (R-TAKEOVER-6) then reveal no more than the reports. Reporting input after a
  quiet second at once keeps a takeover immediate. Reports never end a pause
  early, but their delay can make a pause last up to 250 ms longer, and input
  in that time continues the pause instead of counting as another takeover.
  Reports can therefore suspend actions (R-TAKEOVER-3) earlier, later, or in
  different cases than exact timing would; the agent still waits for 5 seconds
  without input.

- **R-TAKEOVER-9** [test] On an Xorg desktop, physical input is input from any
  keyboard, pointer or touch device other than XTEST devices, which carry the
  portal's actions. Any key, button, touch or scroll event counts, and a held
  touch counts as a held button. A key or button held when framewisp starts
  observing physical input counts as held; a touch held then counts as held
  only once it moves, until it ends. Pointer motion counts once a device moves
  5 pixels within 250 ms.

  Rationale: Taking over must not depend on how quickly the agent acts, so
  injected input is told apart by its device, not by timing. A nudged desk or a
  jittery sensor is not the user taking back the desktop.

- **R-TAKEOVER-10** [test] When framewisp cannot observe physical input,
  including on Xwayland, after losing its connection to the X server or the
  activity service, or when reading from either takes over 1 second, it reports
  physical input as unavailable, never as idle. The same holds when the activity
  service gives an invalid answer, or no current one within that second. Only its
  first answer may take up to 10 seconds, and no action runs until a current one
  follows.

  Rationale: Xwayland sees only input sent to its own clients. Treating a
  blind spot as idle would let actions run over the user. Waiting longer for a
  stalled server would also hold up the user's controls. The activity service may
  first have to start, and the user can still stop the share meanwhile.

- **R-TAKEOVER-11** [test] Observing physical input on an Xorg desktop passes on
  only whether input occurred and whether a key, button or touch is held. It
  never exposes or logs which keys or buttons are used, where the pointer is,
  or past input.

  Rationale: Activity reports (R-TAKEOVER-8) need no more, and anything more
  would make framewisp a keylogger.

- **R-TAKEOVER-12** [test] When the user approves an attached session that
  observes physical input, or resumes its actions, actions are resuming. They
  become enabled only once 1 second has passed both since then and since the
  latest activity report, with no key or button held and no input waiting to be
  reported. Physical input while actions are resuming is not a takeover. The
  next physical input pauses actions before any later action is sent. Without
  observing physical input, a resume enables actions at once.

  Rationale: The resume gesture, such as Enter or a click on the sharing
  indicator, input still arriving from before it, and input while approving the
  share must not take over. After a quiet second, the next input is reported at
  once (R-TAKEOVER-8), so no action runs while a delayed report is pending.

- **R-TAKEOVER-13** [test] An attached session that observes physical input
  ends the desktop share once it can no longer observe it.

  Rationale: Without observation, the user's input would no longer pause
  actions (R-TAKEOVER-10), and the user may not notice. The activity service also
  ends its connection when the login session may no longer receive activity
  reports, so connecting again needs fresh approval.

- **R-TAKEOVER-14** [test] An attached session observes physical input only on
  GNOME on Xorg and COSMIC on Wayland, only if the login session whose desktop it
  shares (R-ATTACH-13) is one of the user's that may receive activity reports
  (R-ACTIVITY-1), and only from when the user approves the share until it ends.
  On Xorg, it observes only the local X server on that login session's virtual
  terminal. On COSMIC, it uses the activity service, if installed. It sends the
  service nothing unless the socket belongs to root, only root can replace it, and
  root listens on it, and no setting names another socket. When it cannot observe
  physical input, the share still starts: before `Attached:`, the terminal says
  that physical input will not pause actions, why, and how to suspend them.
  Teaching sessions never observe physical input.

  Rationale: `DISPLAY` can name another X server, such as a nested or forwarded
  one. Watching it would reveal input the user did not agree to share, and
  would miss input on the desktop that actions reach. A false activity service
  could report that the user is idle. An administrator who installs the service
  has opted in, so attaching needs no further choice. A user who cannot rely on
  pauses must learn it before an agent can act.

## Activity reports (ACTIVITY)

- **R-ACTIVITY-1** [test] Only a local process may receive activity reports,
  and only while it runs as the user of a login session that is a local,
  graphical login at a seat, is the active one there and is not reported
  locked. The process must run in that login session, or in its user's service
  manager while that is the user's only graphical login session, apart from
  ended ones. A process framewisp cannot place this way is refused.

  Rationale: Activity reports reveal when someone uses the seat. Other users
  must not learn it, and no one may while the user's seat is switched away or
  locked. Desktops start terminals through the service manager, outside any
  login session, so those are refused only when the user's desktop would be
  unknown. A process in another login session serves no desktop, so it is
  refused, but any process of the user can start one in the service manager, so
  the user's own processes, even from a remote login, are not a boundary. The
  service does not check that the user agreed to a desktop share; its client is
  responsible for that. A seat counts as locked only when its desktop reports that
  to logind, which some desktops, such as COSMIC, do not. While such a desktop is
  locked, any process of the user, inside or outside an attached session, can
  still learn when there is input and whether a key or button is held, but never
  which one (R-ACTIVITY-4).

- **R-ACTIVITY-2** [test] On a seat's Linux input devices, physical input is any
  key or button press or release, turning a wheel, or pointer motion of 5 units
  from one device within 250 ms. A unit is one count of relative motion, or
  1/1920 of a device's width or 1/1080 of its height for absolute motion.
  Touching a touchscreen or touchpad, or a tablet with a pen, counts as holding
  a button. Keys and buttons already held when framewisp starts observing a
  device count as held, until they are released or the device is removed. While a
  device holds any, framewisp checks at each read which ones it still holds, and
  any change counts as physical input.

  Rationale: As on Xorg (R-TAKEOVER-9), a nudged desk or a jittery sensor is not
  the user taking back the desktop, but a deliberate touch is. A program that
  grabs a device, such as a key remapper, can hide a release, which would
  otherwise block actions until the device is removed.

- **R-ACTIVITY-3** [test] When framewisp fails to read a Linux input device it
  observes, has none to read, or takes over 1 second to follow which devices the
  seat has and read them all, it reports physical input as unavailable from then
  on, never as idle. Input the kernel dropped counts as physical input, and
  framewisp then reads again which keys and buttons are held.

  Rationale: As on Xorg (R-TAKEOVER-10), treating a blind spot as idle would let
  actions run over the user, and a missed release would block actions forever.
  Waiting longer, such as for a device that never stops sending events, would
  hold up the user's controls.

- **R-ACTIVITY-4** [test] Observing Linux input devices passes on only whether
  input occurred and whether a key or button is held, or that physical input is
  unavailable and why. It never exposes or logs which device, keys or buttons
  are used, where the pointer is, or past input.

  Rationale: Activity reports need no more, and anything more would make
  framewisp a keylogger for the whole seat.

- **R-ACTIVITY-5** [test] The Linux input devices framewisp finds for a seat are
  the keyboards, mice, touchpads, touchscreens, tablets and other devices with
  keys that udev assigns to it, as they are plugged in, unplugged or assigned to
  another seat. They include virtual devices, such as a key remapper's. Sensors
  do not count, nor do game controllers, which have at least 2 controller buttons
  and fewer than 10 keyboard keys. When framewisp cannot follow or inspect a
  seat's devices, or the seat has a touch device or pen tablet that does not
  report when it is touched, physical input is unavailable from then on, never
  idle.

  Rationale: Devices at another seat belong to someone else. A key remapper hides
  the real keyboard's input, so only its virtual device shows typing. Playing
  with a game controller is not taking back the desktop, and desktops that use
  libinput ignore the same devices. A missed device or a still finger would
  otherwise look idle (R-ACTIVITY-3).

- **R-ACTIVITY-6** [test] framewisp reads input from a Linux input device only
  after opening it and then checking that it is still the device found and still
  at the seat. It stops reading a device once udev announces that it left the
  seat. Unplugging a device it reads, or that device leaving the seat, does not
  make physical input unavailable while the seat has others.

  Rationale: Another device, perhaps at someone else's seat, can take over an
  unplugged device's name before framewisp opens it. Keyboards and mice come and
  go in normal use, which must not end observation.

- **R-ACTIVITY-7** [test] The activity service has at most one client per seat,
  an attached session's runner. It refuses another while the first is connected,
  and stops observing the seat as soon as its client disconnects. The client
  gets every activity report that comes due while it is connected, once. If it
  has more than 64 unread reports, the service ends the connection when the
  client next asks for them, and not before. Whenever the service starts
  observing a seat, that counts as an activity report under R-TAKEOVER-8, so
  input in the next second is not reported at once.

  Rationale: A user shares their desktop with one session at a time, so one
  client is enough. Connecting again and again must not reveal the timing of
  individual keystrokes, nor may cutting off a client as input arrives. A client
  that missed reports could take the user for idle.

- **R-ACTIVITY-8** [test] The activity service ends the connection of a client
  that has not asked for activity reports for 30 seconds, whether or not there
  was input and however many reports are unread (R-ACTIVITY-7).

  Rationale: A stuck runner must not keep a seat from the next one, but a runner
  that pauses briefly must not lose its desktop share. Ending the connection
  earlier or later because of input would show when it occurred.

- **R-ACTIVITY-9** [test] The activity service handles up to 16 connections at
  once, counting those whose access it is still checking, and none delays the
  others. It closes any further connection at once.

  Rationale: Checking one client can take seconds, during which an attached
  session must still notice physical input. Any local user may be able to
  connect, so a burst of connections must not exhaust the service.

- **R-ACTIVITY-10** [test] The activity service ends a client's connection when
  its login session is asked to lock, is reported locked, stops being the active
  one on its seat or ends, and when the client otherwise may no longer receive
  activity reports (R-ACTIVITY-1). This leaves clients on other seats connected.
  A lock request alone does not refuse later connections: each is checked anew.
  The service refuses a login session unless it can tell that the login session
  began after logind last started, so when logind restarts the user must log in
  again.
  When the computer prepares to sleep, the service ends every connection and
  refuses new ones until the computer has woken up. It accepts clients only once
  it can follow logind. When it loses logind or the system bus, it ends every
  connection and refuses new ones until it is restarted. Waiting for logind to
  answer does not delay activity reports.

  Rationale: A client's access can end long after it connected, and the service
  must not reveal when the next person uses the seat. Some desktops ignore lock
  requests or, like COSMIC, never report locking or unlocking, so waiting for an
  unlock could refuse their users until they log in again. A process of the same
  user can therefore connect again while such a desktop is locked (R-ACTIVITY-1).
  An attached session must itself stop on a lock (R-ATTACH-13), and must stop
  rather than reconnect once it loses the service (R-TAKEOVER-13).
  When logind restarts, it forgets which login sessions are locked. Without
  logind, the service cannot tell when access ends. A slow logind must not end an
  attached session by holding up its reports.

- **R-ACTIVITY-11** [test] The activity service starts only if systemd passes it
  exactly one socket, a listening local one that keeps messages apart
  (`SOCK_SEQPACKET`). Otherwise it fails without opening an input device. It
  opens a seat's devices only for a client that may receive activity reports
  (R-ACTIVITY-1). When told to terminate, it ends every connection, closes all
  input devices and exits successfully; before it accepts clients, the signal
  simply ends it. When it cannot follow logind, at the start or later
  (R-ACTIVITY-10), it closes all input devices and exits with a failure.

  Rationale: systemd controls who may connect to the socket and keeps it open
  while the service restarts. The failure tells systemd to restart the service,
  which is the only way to recover from losing logind (R-ACTIVITY-10).

- **R-ACTIVITY-12** [test] The activity service runs only when an administrator
  installs it. It then runs as a user of its own that can read input devices but
  not write to them. Installing it gives no other user access to them.

  Rationale: A user who can read input devices lets every program they run record
  all keys typed. So framewisp never asks for that access, and an installation
  that the user's own programs could change, such as one by Home Manager, must not
  have it either.

## Teaching and lessons (TEACH)

- **R-TEACH-1** [test] Teaching requests screen sharing without requesting
  keyboard or pointer control. A teaching session accepts only the
  `screenshot` and `teach-note` session commands.

  Rationale: The user performs the task; agent input would interfere with the
  lesson and require access that teaching does not need.

- **R-TEACH-2** [test] Teaching refuses a lesson directory that already exists
  without changing its contents.

  Rationale: A lesson may be the only record of a procedure.

- **R-TEACH-3** [test] A completed lesson contains a playable video,
  timestamped PNG frames, the stated goal, and timestamped notes.

  Rationale: Agents need both what the shared display showed and explanations of intent
  to derive a reusable procedure.

- **R-TEACH-4** [test] A capture failure marks the lesson as failed and
  preserves frames and notes already saved.

  Rationale: A partial lesson can still help, but must not look complete.

- **R-TEACH-5** [test] Teaching starts only from a foreground interactive
  terminal after the user types `TEACH` exactly.

  Rationale: A word that differs from attach's keeps a user who is used to
  starting one kind of desktop share from granting the other out of habit.

## Session requests (CONTROL)

- **R-CONTROL-1** [test] A malformed request on the command socket gets an
  error reply.
- **R-CONTROL-2** [test] A malformed request on the command socket leaves the
  session and its app running.
- **R-CONTROL-3** [test] A session command refuses a session whose metadata
  does not publish the command protocol version of the framewisp that runs the
  command, and sends that session nothing.

  Rationale: A runner from another version can accept a request and ignore the
  part it does not know.
