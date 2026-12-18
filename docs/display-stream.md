# Display stream protocol

A subscription uses one Unix stream socket for its whole lifetime. The first
subscriber starts capture and the last disconnect ends it. Up to eight
subscriptions share a source. The runner targets 60 Hz after startup.
Headless capture keeps its schedule across small delays and resets it
after missing a full interval.
A slow subscriber skips frames. There is no replay or automatic reconnection.

## Subscribe

Read `session.json` and require `command_protocol` equal to
`COMMAND_PROTOCOL` in `framewisp/connection.py`. Connect to
its `command_socket` and send one UTF-8 JSON line. For `kind: headless`, use
the resolved, absolute session directory.

```json
{"command":"stream","session_directory":"/tmp/example"}
```

For `kind: attached`, wait for the user to approve continuous viewing and
the runner to announce readiness. Copy the current `share_token` from the
metadata. Only the selected monitor is available. Teaching refuses streams.

```json
{"command":"stream","share_token":"example","parameters":{}}
```

Ending the share closes all subscriptions. Frames already delivered remain
readable. Never reconnect automatically or reuse credentials for another share.

Wait for the first capture to succeed before sending any more bytes.
Allow ten seconds for startup. The success reply is
`{"data":{"ready":true},"error":null}`. Every message ends with a newline.
An error string in `error`, a broken connection or a malformed reply ends the
subscription. Close the socket to cancel a wait or unsubscribe.

## Request a frame

Send one JSON object per line, at most 4096 bytes including the newline.
Finish reading each reply before making another request on that connection.

| Request | Returns the newest complete frame satisfying |
| --- | --- |
| `{}` | Any sequence, including one already read |
| `{"after":7}` | `sequence > 7` on this subscription |
| `{"captured_after_ns":123456789}` | `captured_ns > 123456789` (headless only) |

Add an optional `deadline_ns` to limit a wait. The runner checks the newest
frame first. If it does not qualify and the deadline has passed, it replies
`{"data":null,"error":null}` without a descriptor. Omit the deadline or use
`null` to wait indefinitely. Numbers are nonnegative signed 64-bit integers.
All times use Linux `CLOCK_MONOTONIC` in nanoseconds.

## Read a frame

```json
{"data":{"sequence":8,"width":1280,"height":720,"stride":5120,"format":"BGRx","geometry_generation":1,"cursor_may_be_embedded":false,"captured_ns":123457000,"received_ns":123457300},"error":null}
```

Use `recvmsg` with `MSG_CMSG_CLOEXEC` from the first byte of the reply.
A frame carries exactly one sealed memfd via `SOL_SOCKET/SCM_RIGHTS`. Collect
the descriptor even when the line is split across reads. Reject truncated
ancillary data, extra descriptors, unexpected geometry or missing seals
(`WRITE`, `GROW`, `SHRINK`, `SEAL`). Close all received descriptors on errors.

Check the file length equals `stride * height` and is at most 128 MiB.
Map it read-only from offset zero and close the descriptor. Unmap when done.
Python before 3.13 keeps an extra descriptor per live mapping.
Rows run top to bottom with four bytes per pixel in blue, green, red, unused
order. Stride is four times the width. Headless geometry matches the session
and has generation 1. A change to headless capture constraints ends the stream.

`sequence` starts at one for a new capture source. `captured_ns` is compositor
presentation time and `received_ns` is when the runner received the frame.
`cursor_may_be_embedded` is true if the frame may include the cursor.
The private compositor can leave cursor pixels behind after recording, so
uncertainty persists for the rest of that session.

Attached streams take the newest available sample after an initial 100 ms
settling period. `captured_ns` is null because the source clock is uncertain.
`received_ns` marks when the runner pulled the sample from GStreamer. Even a
sample pulled after an action may show the desktop before that action.
Use `after` and inspect the pixels. The portal includes the cursor, so
`cursor_may_be_embedded` is true. Native dimensions can change midstream.
Use the current frame's positive `geometry_generation` in the parameters of
pointer commands to guard against a changed mapping. A null generation means
the mapping was unavailable. A detected monitor layout change requires a
fresh share for pointer input even if the video keeps flowing.
