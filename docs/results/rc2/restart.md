# Restarting the MSVC development linker

Only the prepared Windows driver with `SKYFORGE_DEVELOPMENT=slots` can use
this experiment. It still runs rustc and Microsoft LINK. On every dirty
build rustc checks its own incremental state, and LINK decides whether
to update the image or link it again.

An idle host originally lost all the paths that LINK had seen. On the
[first edit after a restart](slots-restart.jsonl) rustc retained 14
objects while LINK saw 16 new modules and performed a full link.
Naming every object by its current content also failed. A single new
object path was enough to trigger a full link on the first edit.

With `SKYFORGE_RESUME_LINK=1`, a clean worker can pass the last complete
record to its successor. It records hashes of input names and contents,
which names have changed, the timestamp bound and an output-specific
namespace. The [worker](../../../patches/rustc/journal.rs) verifies the
live record again on exit. A checksum binds it to both complete LINK
outputs, their filesystem identities, sizes and timestamps. A new host
reconstructs the output paths from rustc, verifies the checksum and
consumes the saved record before using the old names. An interrupted
publication cannot authorize a partial payload.

The ledger never lets a mutable name revert to an older timestamp.
Ordinary builds use a separate temporary file and a private directory
of guarded hard links. An occupied directory or busy file can force a
new namespace. The first link can then be full. The experiment assumes
trusted local builds. It cannot protect against a local user able to
replace compiler inputs and forge matching records.

A worker retains only the previous record's digest, target information
and output identities between calls. It keeps no open executable or ILK
handle while idle. The output scan is limited to 16 MiB per target.
Two fixed positions per bucket bound the user store to 128 records of
at most 266,336 bytes each. Wait for idle shutdown before removing any
`links-XX.sfl` records under `%LOCALAPPDATA%/.skyforge/sessions-v2`.
Deleting them costs a cold link. The rustc cache stays intact.

## Scoped check

Use a short temporary path on local NTFS. Build the
[prepared compiler](../../driver.md#isolated-compiler-experiments)
with the `--bitcode` option. Run the probes separately. Each command
uses one Cargo job at a time. The timing command alternates the order of
two project copies. Replace logical CPUs 6 and 12 with an available pair
if necessary.

```sh
python tools/check_persistent_link.py --cpus 6 12 --preset slots --share --resume --assert-switch --recover --restart --foreground --rounds 2
python tools/check_link_targets.py --cpus 6 12 --share --resume
python tools/check_persistent_link.py --cpus 6 12 --preset slots --share --resume --stamps --rounds 4
python tools/check_persistent_link.py --cpus 6 12 --preset slots --share --resume --timing --restart --reverse --rounds 4
```

The diagnostic run uses English LINK messages and independent runtime
checks after every command. The timing run has no compiler tracing.
Separate Windows Jobs measure the full process tree for each copy. The
observer verifies each executable outside the build timer. The eleven
seconds for real idle expiry are also outside the wall timer. The Job
continues accounting for CPU and I/O during that interval. The CPU
breakdown for individual processes has limited resolution and may
miss a short-lived subprocess. Read counts measure transfers, including
cached reads. Memory figures are sampled peaks.

The [first draft](resume-link-job.jsonl) read both complete LINK outputs
twice on every edit, raising read traffic from 3.43 to 4.74 MiB. Deferring the scan to the
host transition brought the warm read count back to 3.43 MiB. Opening
both files with data-read access still had a cost. In the [initial
comparison](handoff-link-job.jsonl) median warm time rose from 105.5 to
122 ms. With [reversed setup order](handoff-reverse.jsonl) it rose
from 105 to 117 ms. The control is the same development mode with a
temporary-only history.

### Restart and reset checks

For the [16-object test](handoff-link-recover.jsonl) a new host consumed
one 1,136-byte record. The compiler reported 15 retained objects. LINK
confirmed zero new modules and two changed out of 46. Replacing either
file with an identical copy at the same mtime, disrupting the checksum
or leaving it unfinished, and modifying an executable byte while keeping
the same file ID, length and timestamp all caused misses. The latter
byte edit was after clean shutdown. Restoring an older output pair and
substituting an occupied temporary directory also forced fresh names.
A missing ILK was a miss without a conclusive LINK message.

The [two-target test](handoff-link-pair.jsonl) checked both binaries on
each step. After idle shutdown, both received their own input histories
and LINK updated both images incrementally. Removing just the records
after the next shutdown forced fresh links. The following edit again
produced two incremental links. The tests exercise correctness through
runtime oracles independent of the compiled source.

### Opening only the attributes during a warm build

The [paired diagnostic](stamp-link-read.jsonl) used four warm edits
per arm in the same build. At the start of each edit opening the pair
took a median 75 µs with data-read access and 85 µs with attribute access.
Immediately after linking, those medians were **15,930 µs and 141 µs**.
The link callback including that check took 57.5 and 41.2 ms. This
isolates the expensive open. The test did not identify which OS
component incurred that delay.

The worker now requests only [file attributes](https://learn.microsoft.com/en-us/windows/win32/fileio/file-access-rights-constants)
when it needs an identity, size or timestamp. It obtains an ordinary
read handle for the complete byte check during shutdown and restart.

[Four paired edits and four real restarts](stamp-link-job.jsonl), one
logical CPU pair on a Windows 11 i9-12900K, prepared Rust 1.100.1.
Both builds used `share`, the same codegen budget and the same MSVC
development options. The temporary-only policy is the control.

| Median | Temporary only | With restart support |
| --- | ---: | ---: |
| Warm command ms | 101.5 | 97.5 |
| Warm Job CPU ms | 109.4 | 117.2 |
| Warm reads MiB | 3.43 | 3.43 |
| Warm peak private working set MiB | 24.6 | 24.7 |
| Restart command ms | 401.5 | 382.0 |
| Restart Job CPU ms | 312.5 | 289.1 |
| Restart LINK CPU ms, sampled | 46.9 | 15.6 |
| Restart reads MiB | 9.45 | 4.12 |
| Restart peak private working set MiB | 30.9 | 23.9 |
| Preceding idle and shutdown CPU ms | 39.1 | 15.6 |
| Preceding idle and shutdown reads MiB | 0.00 | 0.68 |

The first command after each pause was consistently slower than the
second, even when the order reversed. This makes a small difference
in median restart time hard to interpret. The incremental link and
reduced read traffic were reproducible. Warm CPU was higher in this
short sample. The option stays off by default.

A [six-edit repeat](stamp-link-warm.jsonl) started the temporary-only
policy first. Both arms measured 110.5 ms wall, 117.2 ms Job CPU and
3.43 MiB of reads at the median. Sampled peak private working set was
24.9 vs 25.7 MiB. This short test found no consistent warm advantage
or repeat of the original penalty.

```sh
python tools/check_persistent_link.py --cpus 6 12 --preset slots --share --resume --timing --rounds 6
```
