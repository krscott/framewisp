# Publish a sealed copy on the first request for a stream frame

Readers can keep pixels for as long as they like, including past session
shutdown (R-STREAM-2). Sharing the compositor's writable buffers would let
later frames overwrite those pixels. Waiting for readers to release a fixed
pool would let one slow reader stall everyone else (R-STREAM-1).

The runner alternates between two private capture buffers. It copies a frame
into a sealed memfd only when requested and shares that file across readers
of the same sequence. This costs one full copy per published frame. Readers
own the memory cost of retaining old frames. The runner keeps only the newest
one and needs no release messages or per-reader history.
