# framewisp

framewisp lets an agent drive a GUI app on a display of its own or, with the
user's consent, use the user's desktop. This glossary names the concepts that
the code, the CLI, the requirements, and the documentation share.

## Language

### Sessions

**Session**:
One continuous period in which framewisp holds a display, from when `run`,
`attach`, or `teach` starts it until it stops.
_Avoid_: run (as a noun), instance

**Session directory**:
The lasting directory a session works in. It keeps the logs of its most recent
session and is reused by later ones.
_Avoid_: session (for the directory, except the CLI's `SESSION` argument, which
takes a session name or the directory's path), session path

**Session name**:
The short name a caller gives in place of a session directory's path, scoped by
the project.

**Project**:
The Git worktree, or the working directory outside Git, that scopes session
names.

**Headless session**:
A session on a display that framewisp creates for it, running one app.
_Avoid_: `run` session

**Attached session**:
A session on the user's desktop that can take screenshots and send input.
_Avoid_: attachment, desktop attachment, attached desktop

**Teaching session**:
A session on the user's desktop that can only watch, and that produces a lesson.
_Avoid_: attached session (for teaching)

**App**:
The one program a headless session launches and drives.
_Avoid_: application, target app

**Demo app**:
The small GTK program bundled with framewisp for trying it out and for tests.
_Avoid_: demo (alone)

**Display**:
The area a session can see: a headless session's own, or the one monitor of the
desktop that the user shared.
_Avoid_: output, screen

**Backend**:
The display protocol the app speaks in a headless session: Wayland or X11.
_Avoid_: X11 mode; backend for the processes that provide the display, or for
the kind of session

**Private portal**:
A headless session's own service that opens file dialogs for the app on the
session's display.
_Avoid_: desktop portal (for a headless session's)

**Software driver**:
A graphics driver that draws an app's Vulkan or OpenGL content on the CPU. A
headless session supplies its own to the app.
_Avoid_: software renderer, GPU driver

**Session command**:
A CLI command that asks something of the live session in the session directory
it names, such as a click, a screenshot, or a stop.
_Avoid_: control request

### Desktop sharing

**Desktop**:
The user's own monitors and input devices, as opposed to a headless session's
display.
_Avoid_: host desktop, real desktop

**Desktop share**:
The user's grant of their desktop to one attached or teaching session. It ends
when that session stops.
_Avoid_: attachment, desktop access, desktop sharing (for the grant)

**Desktop lock**:
What limits a user to one desktop share at a time.
_Avoid_: desktop lease, desktop reservation

**Sharing indicator**:
The item in the desktop's tray that shows a desktop share is active and can
end it. For an **attached session**, it also shows the **action state** and
can suspend and resume actions.
_Avoid_: tray item, tray icon

**Physical input**:
Input from the user's own keyboard, pointer and touch devices, as opposed to
**actions**.
_Avoid_: user input, manual input

**Activity report**:
What an **attached session** learns of **physical input**: that some occurred
by a given time, and whether a key or button is held then.
_Avoid_: input event

**Activity service**:
An optional program that observes **physical input** at a seat and gives
**activity reports** to **attached sessions** that cannot observe it themselves.
_Avoid_: daemon, input server

**Login session**:
A user's login to the computer, such as a graphical login at a seat or a remote
shell.
_Avoid_: session (for a login session), user session

**Action state**:
Whether an **attached session** may send **actions** now: enabled, paused,
suspended or resuming. Viewing continues in every action state, and none ends the
**desktop share** as a stop does.

**Takeover**:
**Physical input** that reclaims the desktop while **actions** are enabled.
_Avoid_: interruption, override

**Pause**:
The **action state** after a **takeover**, which ends once **physical input**
stops for a while.

**Suspension**:
The **action state** that only the user's explicit resume ends.
_Avoid_: pause (for a suspension), stop

**Resumption**:
In an **attached session** that observes **physical input**, the **action
state** after the user approves the **desktop share** or resumes actions, until
physical input stops for a while.
_Avoid_: suspension (for a resumption)

**Blocked action**:
An **action** that an **attached session** refuses or cancels because actions
are not enabled, or were not at some point since it was requested.
_Avoid_: interrupted action

### Input and batches

**Action**:
One input sent to the display: a pointer move, click, drag, scroll, typed text,
or key.
_Avoid_: action (for a check, or for the name of a session command)

**Chord**:
One or more keys that a key action holds down together, with or without
modifiers.

**Modifier lead**:
The time a key or pointer action holds its modifiers before pressing anything
else, and after releasing everything else.

**Batch**:
An ordered list of steps that runs as one unit, with no other input in between.

**Step**:
One entry in a batch: an action or a check.
_Avoid_: action (for any batch entry), entry

**Control**:
One element of the app's interface, or of a file dialog the private portal
opened for it, that is exposed to accessibility tools, such as a button or a
text field.
_Avoid_: control (for a session command or the channel that carries it)

**Check**:
A step that verifies, or waits for, the state of one control.
_Avoid_: conditional check, conditional wait

**Condition**:
What a check requires of one control.

**Inspection**:
Querying the controls in a headless session. Each query yields one observation.

**Observation**:
The result of one inspection query: the controls that matched and a status.
An empty observation shows that no matching control is exposed only when that
status is `ok`.
_Avoid_: snapshot, response; observation for a check's limits or a lesson's
frames

**Input log**:
A session's record of the actions it sent.

**Private input**:
Typed text or a key that the caller marked so that it gets no caption and the
input log omits its value.

### Display streams

**Display stream**:
A live view of a session's display from which readers can request the latest
frame. Intermediate frames may be skipped.

**Subscription**:
One reader's connection to a display stream for the lifetime of one session
or until the reader disconnects.

**Stream frame**:
One still of the display with its dimensions, pixel layout, sequence and
timing. Its capture time, when known, describes when the display presented it. Its receipt
time describes when the runner received it.

**Geometry generation**:
An identifier for one mapping from display pixels to pointer coordinates.
It changes when the frame dimensions or the mapping change.

### Recording

**Screenshot**:
One PNG of the display at a moment.
_Avoid_: capture

**Recording**:
The activity of capturing a headless session's display as video.
_Avoid_: recording (for the resulting file)

**Clip**:
One video file of a headless session, from when recording starts to when it
stops.
_Avoid_: recording (for the file), video

**Clip destination**:
The path where the caller asked for a clip to appear.
_Avoid_: output path, requested path

**Finalization**:
Turning what was recorded into the finished clip at its destination.

**Overlay**:
Anything framewisp draws over the display area of a clip. The kinds are
caption, click ping, and hold disc.
_Avoid_: captions (for all overlays)

**Caption**:
An overlay of text that names an action.

**Click ping**:
An overlay ring that marks where a pointer button was pressed.
_Avoid_: ping (alone), ring

**Hold disc**:
An overlay disc that follows the pointer while a drag holds its button.
_Avoid_: disc

**Console panel**:
A strip beside the display area of a clip that shows the app's output. It is
not an overlay.
_Avoid_: console, panel

**Compaction**:
Trimming from a clip the idle time outside actions, checks, and batch
screenshots.

### Teaching

**Lesson**:
The directory a teaching session produces: a video of the user performing a
task, frames, the goal, and notes.
_Avoid_: demonstration, bundle, teaching recording, evidence

**Frame**:
One still of the display that a teaching session sampled and saved in a lesson.
Elsewhere, "frame" keeps its usual video meaning.
_Avoid_: observation, image

### Lifetime

**Runner**:
The foreground process whose lifetime is the session.
_Avoid_: owner, attach process, lifetime owner

**Managed process**:
A process that a headless session starts and is responsible for ending, such
as the app or a process that provides its display.

**Supervisor**:
A helper that ends one managed process and all its descendants, even when the
runner has died.
_Avoid_: subreaper (as its name), owner

**Runtime directory**:
A headless session's private temporary directory.
_Avoid_: runtime (alone)

**Session metadata**:
The description of a live session that a session command reads to reach it.
_Avoid_: state, session JSON

**Session lock**:
What shows that a session directory is in use, by a session or by supervisors
that outlived one.
_Avoid_: lease, ownership lock, metadata lock

**Recovery**:
Making a session directory usable again after its session's runner died.

**Recovery journal**:
The record a headless session keeps so that recovery can tell which runtime
directory was its own.
_Avoid_: ownership journal, ownership files
