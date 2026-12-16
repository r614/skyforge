# Where a warm build spends time

These are short, exploratory measurements on the same Windows machine and
[Cargo fixture](scaling.md) as the three-way comparison. Each setting uses
three edited waves unless indicated. Most comparisons vary one or two
choices inside Skyforge. Only rows paired with an unrestricted Cargo
control measure a speedup against it.
The [raw measurements](results/windows/tuning) include the individual waves,
settings and tool hashes. Timing and profiling runs are separate.

## Why reusing nearly every object still takes seconds

On the second edit in a [one-worktree self-profile](results/windows/tuning/profile-clean.jsonl),
the build took 3.92 s. Expanding the crate took 849 ms, including 233 ms
for 289 procedural macro calls. Rustc also lowered 26,376 owners to HIR.
Macros can read files or their environment even when the input tokens
look identical.

### Checking for measurement overhead

The [first trace](results/windows/tuning/profile-one.jsonl) combined the
compiler's self-profiler and verbose pass timing. Its [event summary](results/windows/tuning/profile-events.json)
appeared to show about 300 ms dropping syntax trees. Rustc
[times each owner](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_ast_lowering/src/lib.rs#L778)
and the [verbose timer](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_data_structures/src/profiling.rs#L825-L858)
samples resident memory twice and prints a record for each timed scope.

We retested with identical binaries and two edits per setting. The table
reports milliseconds summed over events per build. Lowering includes
the nested drop intervals. Never add those columns together.

| Trace | Wall, s | Drop 25,738 owners, ms | Lower to HIR, ms | Expand crate, ms |
| --- | ---: | ---: | ---: | ---: |
| [Self-profile only](results/windows/tuning/profile-clean-events.json) | 4.08, 3.92 | 29, 30 | 367, 370 | 881, 849 |
| [Both](results/windows/tuning/profile-both-events.json) | 4.33, 4.52 | 287, 292 | 652, 689 | 829, 920 |

The apparent 10× difference in drop time is instrumentation overhead.
The compiler still dropped all the same owners. Neither series measures
a product speedup. The [combined run](results/windows/tuning/profile-both.jsonl)
recorded 66 distinct pass names on each edit. Repeated pass names in
the JSONL pass map keep the final value only. The event summaries above
use `summarize summarize --json` from measureme on the two edited traces
per setting, excluding the opening builds. Use `--count 1 --modes session
--rounds 2 --cpu-profile --diagnose` with `--self-profile --first-edit 6970`
or `--self-profile both --first-edit 7060`.

In the first trace rustc also recorded 4,630 ms of intervals copying 254
work products. The fresh self-profile recorded 276 and 357 ms for the
same count. These events overlap across backend threads, include waits
and vary with scheduling. Their sum can exceed the wall time of a build.
They cannot be treated as CPU time saved by object reuse.

The pinned compiler [materializes work products](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/back/write.rs)
under temporary output names and publishes a separate incremental directory.
Rustc removes temporary objects after linking. Passing it paths into a
completed cache could destroy the next build's inputs. Skyforge leaves this
lifecycle to rustc.

On this test target one completed incremental directory contained a 101 MiB
dependency graph, a 35 MiB query cache, 13 MiB of pre-LTO bitcode and 10 MiB
of objects. The graph is encoded during compilation. The
[save-hook experiment](scaling.md#does-writing-fewer-queries-help) still
wrote that graph.

### CPU inside the compiler

The [driver](../driver/src/cpu.rs) recorded cumulative process CPU at
seven boundaries. Each cell is a median over two edited waves, in CPU
seconds summed across the compilers. These diagnostic runs use a prototype
that allows up to five compilations to overlap with up to five links.

| Worktrees | Through expansion | Analysis | Submit | Until join | Until link | Link and finish | Total |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [3](results/windows/tuning/pipe-probe3.jsonl) | 4.89 | 3.91 | 1.27 | 3.30 | 0.32 | 0.39 | 14.09 |
| [10](results/windows/tuning/pipe-probe10.jsonl) | 24.75 | 18.99 | 5.71 | 17.41 | 1.63 | 2.77 | 71.26 |

The first two intervals accounted for about 61% of the ten-worktree
compiler CPU. Some backend work overlaps the main thread. The last
interval excludes the external linker process. All 26 changed compilations
preserved the file identities of 254 out of 256 objects.

Could a persistent reader skip much of this? In a
[separate trace](results/windows/tuning/batch-probe3.jsonl) the median
compiler made 668 source existence checks in 25 ms, 223 source and binary
reads in 31 ms and 770 metadata loader calls in 41 ms. Median time through
expansion was 1,632 ms. The loader measurements cover calls throughout
compilation. They omit deferred page faults and decoding. Caching open
files alone has little prospect of eliminating most of the frontend work.

### Separating the calling thread from backend work

The isolated Windows compiler supports `--phase-profile` in
`tools/scaling.py run`. It records 14 snapshots per test build without
changing the tracked compiler options. [Process CPU](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-getprocesstimes)
includes background threads. [Calling thread CPU](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-getthreadtimes)
is available when both markers ran on the same thread. Kernel CPU and
caller CPU are overlapping subsets of process CPU. The external linker
is accounted for separately in the process tree.

Selected intervals from [six waves of ten edits](results/windows/tuning/phase256-local10.jsonl)
with checkpoints, fused copies, digest staging and incremental MSVC links
follow. Wall time and end-of-interval private commitment are medians
across individual compilers. CPU times are median sums across each wave.
The markers exclude startup through parsing the root and final process
teardown. Short CPU intervals have coarse timer resolution.

| Interval | Wall s | CPU s | Kernel s | Caller s | Private MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Parsed root to expansion callback | 2.436 | 23.50 | 4.84 | 23.38 | 800 |
| Through analysis callback | 1.355 | 13.55 | 1.09 | 13.30 | 968 |
| Submit code generation | 0.907 | 9.45 | 2.93 | 8.33 | 1,001 |
| Release compiler context | 0.105 | 2.02 | 1.01 | 0.99 | 461 |
| Join code generation | 0.940 | 13.39 | 8.71 | 0.05 | 299 |
| Finalize incremental state | 0.117 | 0.88 | 0.79 | 0.88 | 119 |
| Wait for link slot | 0.179 | 0.02 | 0.02 | 0.01 | 117 |
| Prepare link inputs | 0.047 | 0.42 | 0.38 | 0.42 | 117 |
| Invoke linker and clean up | 0.498 | 1.88 | 1.69 | 1.80 | 85 |

The main thread spends little CPU joining the backend. Work continues
on other threads. Skipping destruction of the compiler context would
save little time and leave substantial memory live. At expansion there
were 1.38 million page faults across ten compilers, including soft faults.
That count alone says nothing about physical reads. Checkpoint scheduling
also matters. The four deferred waves spent a median 0.16 CPU seconds
finishing the compiler context. The two full saves spent 10.86.

Recompute the intervals with
`python tools/phase_costs.py docs/results/windows/tuning/phase256-local10.jsonl`.
The other traces cover [three worktrees](results/windows/tuning/phase256-local3.jsonl),
[every graph write with tag staging](results/windows/tuning/phase256-tag10.jsonl),
[journal staging](results/windows/tuning/phase256-journal10.jsonl) and
[five compiler slots for ten requests](results/windows/tuning/phase256-jobs10.jsonl).
Each header records the first edit and session options. These profiling
runs measure Skyforge alone.

### How much do object copies cost?

The [worker timers](../patches/rustc/batch.rs) record thread CPU for
ThinLTO selection, LLVM optimization and preparing objects. Each span
runs from the first start to the last finish of that task per compiler,
including waits. CPU sums only the measured calls across all workers
in a wave. Both are medians in seconds. These events overlap each other
and the compiler phases above. Short CPU samples have coarse resolution.

| Worktrees and strategy | Waves | Wall | Object span | Object CPU | Of which kernel | LLVM optimization CPU | Job CPU |
|---|---:|---:|---:|---:|---:|---:|---:|
| [3 hard links](results/windows/tuning/tasks256-work3.jsonl) | 3 | 4.16 | 0.22 | 1.05 | 0.48 | 0.61 | 13.55 |
| [3 private copies](results/windows/tuning/tasks256-scratch3.jsonl) | 3 | 4.38 | 0.28 | 0.89 | 0.47 | 0.62 | 13.62 |
| [10 private copies](results/windows/tuning/tasks256-scratch10.jsonl) | 6 | 9.23 | 1.02 | 4.39 | 3.52 | 3.41 | 79.26 |
| [10 hard links](results/windows/tuning/tasks256-work10.jsonl) | 6 | 7.83 | 0.70 | 8.67 | 7.30 | 3.41 | 75.28 |
| [10 hard links, five backend slots](results/windows/tuning/tasks256-backend10.jsonl) | 3 | 7.75 | 0.33 | 5.06 | 2.86 | 2.06 | 64.44 |

Every edit optimized two units and prepared 254 reused objects per
compiler. An ordinary preparation hashes the input and tries to hard-link
it under a temporary name for LINK. Every third edit also publishes a
complete incremental directory. At ten worktrees the ordinary preparation
took 8.50 CPU-seconds on deferred edits and 15.23 on publication edits.
ThinLTO selection took 1.49 CPU-seconds across the wave.

Scratch writes a new file with the [Windows temporary attribute](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew)
and preserves the original timestamp. It reduced CPU inside preparation
but raised median job writes from 1,084 to 1,218 MiB at ten worktrees.
These are logical bytes. They do not tell us how much reached the device.
The six edits consumed 476.11 CPU-seconds versus 468.98 with hard links.
Private copies lost on wall time at both widths. We discarded one interrupted
attempt, rebuilt damaged development link outputs in the disposable targets
and ran the whole ten-worktree trial again. The first command of each
trial is recorded separately and excluded here.

Run these in sequence after preparing incremental links. The first two
use three worktrees. The traces include the fourteen phase markers.

```powershell
$base = 'tools/scaling.py','run','--root','target/sf-scale','--modes','session',
        '--timeline','--cpu-profile','--graph-writes','checkpoint','--incremental-link',
        '--metadata-view','read','--stage-objects','digest','--phase-profile'
python @base --count 3 --rounds 3 --first-edit 7932 --object-batch fused > tasks256-work3.jsonl
python @base --count 3 --rounds 3 --first-edit 7936 --object-batch scratch > tasks256-scratch3.jsonl
python @base --count 10 --rounds 6 --first-edit 7958 --object-batch scratch > tasks256-scratch10.jsonl
python @base --count 10 --rounds 6 --first-edit 7965 --object-batch fused > tasks256-work10.jsonl
python @base --count 10 --rounds 3 --first-edit 7972 --object-batch fused --phase-limit backend > tasks256-backend10.jsonl
python tools/phase_costs.py tasks256-work10.jsonl --backend
```

### Counting object copies

Add `--input-io` to a `tools/scaling.py run` command with
`--phase-profile` and an active `--object-batch` setting. This needs
a build of the isolated Windows driver with the [object counters](../patches/rustc/phases.rs).
Read the resulting file with `python tools/input_costs.py run.jsonl`.
For the [three-mode runner](scaling.md#retained-objects-and-stable-linker-filenames)
use `--study retained --input-io` or `--study slots --input-io`.
Select a wave in the interactive report to see copy counts, hardlinks
and CPU time relative to the selected speed target. The report leaves
copy counts out on runs that predate these measurements.

Each output row groups one wave by checkpoint status. Separate rows
show the compilers saving a full snapshot and those deferring it.
Each compiler reports completed content hashes and bytes read for
them, private object copies and bytes copied, ordinary hardlinks,
and links made for retained or journaled names. Reopening an existing
name adds no link. A file checked twice contributes two hashes.
The checks include aggregate consistency against the compiler's
retained and byte-compared counts.

The counters cover the native object adapter, including refreshes
and its work to publish the next checkpoint. They exclude writes
by LLVM, LINK and Cargo, bitcode, filesystem metadata and other
rustc paths. Bytes here describe operations at the application
level. They cannot establish physical disk traffic or CPU savings.

#### Direct counts on the Cargo fixture

On Windows x64 we changed one function in each of three warm worktrees
six times, through the final link. We tested four ways of supplying
the same compiler-selected native objects to LINK. All runs used
the same build of the isolated compiler, incremental release settings,
256 codegen units, the six-edit checkpoint interval and direct bitcode
reads during deferrals. Each row comes from a separate session with
an opening build outside the six edits. Every edit passed its value
check and every final executable passed 187 tests.

| Input policy | Opening s | Median edit s | Six edits s | Job CPU s | rustc CPU s | Median private WS GiB | Object span ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Private copies](results/windows/tuning/inputs256-scratch3.jsonl) | 8.28 | 3.98 | 24.34 | 79.22 | 68.78 | 1.62 | 383 |
| [Temporary hardlinks](results/windows/tuning/inputs256-fused3.jsonl) | 5.88 | 3.89 | 25.79 | 76.44 | 65.84 | 1.66 | 218 |
| [Retained by content](results/windows/tuning/inputs256-retained3.jsonl) | 6.11 | 3.65 | 22.27 | 72.19 | 61.48 | 1.66 | 51 |
| [Session filenames](results/windows/tuning/inputs256-linked3.jsonl) | 6.05 | 3.61 | 22.19 | 70.70 | 60.95 | 1.65 | 28 |

Job and rustc CPU are totals for the six edits. Private WS measures
the peak resident pages private to each process, summed at each sample.
Object span is the median per-compiler time between the first and last
batched object materialization events. It overlaps other work. The
temporary hardlink run had a 6.10 s fifth edit. The two fastest
medians differ by 40 ms, too little to choose between them here.

Across the timed edits the adapter recorded the following operations.
Object links include the additional names for full checkpoint writes.
Alias links refer to the bounded content directory or private session
slots. The retained baseline directory was already populated.

| Worktrees | Change | Input policy | Copies | MiB copied | MiB hashed | Object links | Alias links |
| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: |
| 3 | Function | Private copies | 4,572 | 172.63 | 172.63 | 762 | 0 |
| 3 | Function | Temporary hardlinks | 0 | 0 | 172.63 | 5,334 | 0 |
| 3 | Function | Retained by content | 0 | 0 | 344.15 | 780 | 0 |
| 3 | Function | Session filenames | 18 | 1.11 | 173.45 | 762 | 54 |
| 10 | Function | [Retained by content](results/windows/tuning/inputs256-retained10.jsonl) | 0 | 0 | 837.96 | 2,600 | 0 |
| 10 | Function | [Session filenames](results/windows/tuning/inputs256-linked10.jsonl) | 60 | 3.71 | 578.15 | 2,540 | 510 |
| 10 | Module | [Session filenames with groups](results/windows/tuning/inputs256-module10.jsonl) | 90 | 4.30 | 579.49 | 2,490 | 517 |

At ten worktrees, retained names avoided all private object copies and
all new aliases. Validation still hashed 837.96 MiB. A content match
under a different file identity requires hashing both guarded files.
Session filenames used fewer hashes but required fresh private inputs
when an earlier use of a name could have presented different bytes
to LINK. Never retimestamp an immutable hardlink to avoid such a copy.

On the ten-way function edits, the two policies took 7.27 and 6.41 s
per median wave respectively. Job CPU across six waves was nearly
identical at 385.64 and 386.45 s. Including the opening build gives
57.83 and 61.45 s. The median object spans were 91 and 56 ms.
These comparisons include run-to-run variation.

With the same operations counted for the module edit, limiting concurrency
reduced CPU and peak resident memory at a cost in wall time.

| Ten worktrees | Median edit s | Six edits s | Job CPU s | rustc CPU s | Median private WS GiB | Job peak GiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Session defaults](results/windows/tuning/inputs256-module10.jsonl) | 8.23 | 47.32 | 496.59 | 437.30 | 5.54 | 7.57 |
| [Five compiler slots](results/windows/tuning/inputs256-budget10.jsonl) | 11.31 | 64.70 | 385.16 | 334.72 | 3.05 | 4.17 |
| [Limit the backend](results/windows/tuning/inputs256-backend10.jsonl) | 8.95 | 50.98 | 445.48 | 389.09 | 5.35 | 7.19 |

Job peak includes opening and unchanged commands. Use the
[paired measurements](scaling.md) for comparisons to unrestricted
Cargo and sccache. The setup and the `--bitcode` driver are
[the same as in those runs](scaling.md#retained-objects-and-stable-linker-filenames).
These are the individual commands in run order. The example omits
output redirection. Save stdout as JSONL for `tools/input_costs.py`.

```powershell
$inputs = 'tools/scaling.py','run','--root','target/sf-scale','--rounds','6',
          '--modes','session','--cpu-profile','--timeline','--input-io',
          '--graph-writes','checkpoint','--checkpoint-interval','6',
          '--incremental-link','--metadata-view','read','--phase-profile',
          '--compact-resolver','--release-graph','--borrow-bitcode'
$slots = '--object-batch','slots','--stage-objects','journal'
$module = '--cgu-groups','pool','--edit-pattern','module'
python @inputs @slots @module --count 10 --first-edit 8500
python @inputs @slots @module --count 10 --first-edit 8507 --jobs 5
python @inputs @slots @module --count 10 --first-edit 8514 --phase-limit backend
python @inputs @slots --count 10 --first-edit 8521
python @inputs --stage-objects digest --object-batch retain --count 10 --first-edit 8528
python @inputs --stage-objects digest --object-batch scratch --count 3 --first-edit 8535
python @inputs --stage-objects digest --object-batch fused --count 3 --first-edit 8542
python @inputs --stage-objects digest --object-batch retain --count 3 --first-edit 8549
python @inputs @slots --count 3 --first-edit 8556
```

#### Locating long pauses inside a file operation

Add `--input-waits` to the `--phase-profile --input-io` experiment to
time individual native object staging operations and pre-LTO bitcode
opens. The diagnostic records only spans of at least 50 ms. A span
includes time off CPU. An outer `object` can enclose an open, a hash
or a link, so durations must not be summed. Ordinary compilation leaves
this tracing off. Run `python tools/input_costs.py FILE.jsonl` to see
the compiler number, operation, elapsed microseconds, thread ID and
start and end on that compiler's phase clock. The trace records no
object paths.

This probe covers calls made by the staged adapter. File operations
inside LLVM, uninstrumented cleanup, process launch and external LINK
are outside this boundary. A gap without a recorded file span remains
unexplained.

In [six ten-way edits](results/windows/tuning/handles256-base10.jsonl)
one hardlink operation took 63 ms during the full checkpoint. Its
enclosing object operation took 65 ms. No other instrumented operation
crossed 50 ms during the edits. Median latency was 6.43 s. Build the
isolated `--bitcode` driver, then use the `$bench` arguments from
[the parser experiment](#removing-copies-inside-rustcs-front-end) with
`--count 10 --rounds 6 --first-edit 8930 --input-waits`.

#### Reusing metadata on an open object

The staged compiler reads a native object's size, attributes, modification
time and file ID from its guarded handle once. It keeps the digest next
to that observation, lets BLAKE3 read in its preferred chunks and still
checks the byte count. Any retained name with a different file ID must
match the guarded bytes. The last open before LINK still checks the name's
identity while excluding writes, deletion and rename. There is no
cross-build cache of unchecked file metadata.

Ten checkouts ran six edits per block in control, change, change, control
order. Each row pools 12 edited waves. Each arm hashed 42,360 objects
(1,675.9 MiB), made 5,200 links and copied zero native objects. Spans are
medians per compiler. Staging CPU is the median per wave summed over
materialization threads. The last three columns are totals in seconds.

| Staging | Span ms | Staging CPU s | Wave s | Peak private resident GiB | Wall s | Job CPU s | Compiler CPU s |
|---|---:|---:|---:|---:|---:|---:|---:|
| [Old](results/windows/tuning/handles256-base10.jsonl) and [repeat](results/windows/tuning/handles256-close10.jsonl) | 91.86 | 1.50 | 6.42 | 5.40 | 79.50 | 777.83 | 673.36 |
| [One read](results/windows/tuning/handles256-meta10.jsonl) and [repeat](results/windows/tuning/handles256-repeat10.jsonl) | 80.19 | 1.27 | 6.34 | 5.43 | 83.53 | 768.36 | 668.92 |

The smaller staging cost is useful in the isolated driver. End-to-end
totals regressed. The third edit in the second changed block took 10.98 s,
including a 3.94 s [low-activity interval](#long-pauses) with five
external linkers present. All ten compilers had already joined their
backends. No instrumented file operation exceeded 50 ms during that edit.
This does not identify the cause of the pause. Median Job peak commit
was 7.51 and 7.46 GiB respectively. These small memory differences give
little evidence of a change in either direction.

Use the command above on `5d18378` for edits 8930 and 8951 and on the
updated isolated driver for 8937 and 8944. Each edit number starts its
own six-round run. `tools/check_experiment.py --bitcode` checks partial
staging, aliases, failed links, output restoration, concurrent publishers
and agreement with stock rustc.

### Keeping linker inputs across commands

Creating and removing thousands of hard links took appreciable kernel
CPU, even though the files already shared their storage. In a second
experiment the [driver](../patches/rustc/kept.rs) kept one link per
content name under `.sf-objects-v1` in the output directory. It used the
same optimization level, checkpoint schedule, codegen count and metadata
policy for all of these measurements. Only Skyforge ran in these trials.

| Strategy | Wall s | p95 s | Job CPU s | rustc CPU s | Kernel CPU s | Private resident GiB | Six waves s | Total CPU s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| [Temporary names](results/windows/tuning/retained256-regular10.jsonl) | 7.72 | 8.44 | 73.46 | 64.84 | 27.95 | 5.76 | 47.09 | 457.08 |
| [Retained names](results/windows/tuning/retained256-hold10.jsonl) | 6.88 | 8.01 | 66.60 | 57.70 | 20.66 | 5.75 | 42.87 | 421.94 |
| [Retained names, five backend slots](results/windows/tuning/retained256-limited10.jsonl) | 7.00 | 7.91 | 59.70 | 51.17 | 17.62 | 5.60 | 43.47 | 376.09 |

Medians cover six waves of ten edits. The p95 covers individual requests.
Retaining the inputs reduced total wall time by 9.0% and total CPU by
7.7%. Limiting concurrent backend work too brought the CPU reduction to
17.7%. Between the temporary and retained runs, the median per-compiler
span of object preparation dropped from 678 to 88 ms on deferred edits
and from 1,432 to 814 ms on full checkpoints. Publication still needs
its own work products. These spans exclude the final identity check at
link time, which is included in wall time.

Each compiler still selected its own 254 reusable units. The first
temporary supplies the path for rustc's native helper inputs. LINK could
read the other 253 through existing names. Of the 2,530 inputs per
wave, 1,771 were direct file identity matches. Three targets had
recreated their incremental histories after a diagnostic run. Their
759 mappings needed a second content hash each time. This raised median
logical reads from 416 to 444 MiB. The [three-worktree check](results/windows/tuning/retained256-compare3.jsonl)
exercised this case on its own. No new aliases were created during
these timed edits. The opening commands took 13.69, 11.92 and 13.48 s
respectively. Switching from temporary to retained filenames can make
LINK perform a full link.

The experiment is restricted to trusted targets on local NTFS. It takes
the existing exclusive output reservation and checks each compiler-selected
object through a write-denying file handle. If file IDs differ, both
objects must have the same length and BLAKE3 digest scoped to the unit.
An unexpected file is left untouched. The final guard rechecks identity
after rustc's directory cleanup and prevents replacement while LINK runs.
Rustc only receives disposable names as outputs. To retain the original
order the driver emits all local objects as verbatim linker arguments
before local libraries. The build checks hashes of the pinned argument
and allocator implementations. Fresh temporary objects are removed by
verified handle on both success and failure.

The directory will accept at most 512 links totaling at most 64 MiB,
charging each file at full length. A full directory can still supply
existing inputs. New misses use ordinary temporary staging. No directory
entry is replaced or evicted, so old objects can stay pinned until Cargo
cleans the target. The [compiler checks](../tools/check_experiment.py)
exercise both limits, wrong bytes under a matching name, equal copies,
an unrecognized directory, reversions, a failed link and stock rustc.

To repeat on the prepared fixture, run one opening wave and edit with
`--object-batch retain` to populate each directory first. Use a separate
three-way `--diagnose` run and return to normal options to exercise
regenerated object IDs. The exact counts depend on previous publications.

```powershell
$base = 'tools/scaling.py','run','--root','target/sf-scale','--modes','session',
        '--timeline','--cpu-profile','--graph-writes','checkpoint','--incremental-link',
        '--metadata-view','read','--stage-objects','digest','--phase-profile'
python @base --count 3 --rounds 3 --first-edit 7995 --object-batch retain > retained256-compare3.jsonl
python @base --count 10 --rounds 6 --first-edit 7999 --object-batch retain > retained256-hold10.jsonl
python @base --count 10 --rounds 6 --first-edit 8006 --object-batch fused > retained256-regular10.jsonl
python @base --count 10 --rounds 6 --first-edit 8013 --object-batch retain --phase-limit backend > retained256-limited10.jsonl
```

### Using the original ThinLTO bitcode

Rustc does two different file operations for a reused unit. The
[pre-LTO submitter](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/back/write.rs#L2255-L2283)
first hard-links or copies bitcode into the new session for LLVM. Later,
ThinLTO chooses which native objects need regeneration. During a
[deferred save](#saving-a-complete-session-less-often) the new directory
will be discarded. The first set of links is unnecessary if LLVM can
use the previous session's locked files directly.

The optional [build host](../patches/rustc/bitcode_host.rs) customizes
one function when compiling the experimental driver. It checks the
compiler version, input, output, target, function shape, signature and
backend specialization. It changes one call operand in the generic
submitter instantiated for Skyforge's batch backend. The host stays
in the disposable build directory. Project compilations run without
this query override. The [builder](../tools/build_experiment.py) pins
the submitter, file helper, mapping and LLVM consumers to their source
hashes.

The [driver](../patches/rustc/bitcode.rs) uses this path only when
rustc has already chosen the old product and Skyforge has committed
to discarding the new session. A bounded table tracks the exact
old and new paths. A write-denying file handle protects each input
through the backend join. The coordinator checks the matching green
input and consumes it once. Full saves and unsupported cases use rustc's
usual path. The driver checks the local NTFS directory and holds it
against rename. That last check was added after the four runs below.
The [tests](../tools/check_experiment.py) also check the absence of
temporary bitcode, contents and identities across failures and reversions,
both local and explicit ThinLTO, compact links, and stock compiler
interchange.

The [three-worktree trial](results/windows/tuning/thin256-check3.jsonl)
borrowed 255 bitcode inputs per compiler in the first two edits, then
zero on the full save. The ten-worktree runs below used the same driver
with retained native inputs, read-only metadata, early graph release
and compact resolver. Each arm has six edited waves, including two
full saves. Peak and area refer to sampled private resident memory.
All times are seconds.

| Bitcode | Wall | Job CPU | rustc CPU | Peak GiB | Area GiB·s | Total wall | Total CPU |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Original](results/windows/tuning/thin256-normal10.jsonl) | 6.95 | 67.62 | 58.88 | 5.42 | 20.97 | 42.96 | 427.53 |
| [Borrow](results/windows/tuning/thin256-borrow10.jsonl) | 6.55 | 63.34 | 54.62 | 5.39 | 19.07 | 41.28 | 408.42 |
| [Borrow with backend limit](results/windows/tuning/thin256-paced10.jsonl) | 7.62 | 57.75 | 48.64 | 5.35 | 22.21 | 51.34 | 368.36 |

Each borrowing run skipped 10,200 bitcode names. Every arm reused
15,180 existing native object links. In the four eligible waves,
median per-compiler time from the end of analysis to codegen submission
fell from 865 to 385 ms. Median job CPU fell from 67.16 to 62.67 s.
The control and borrowing arms reported the same 1,084 MiB of logical
writes during these waves. Windows counts transfers to the null device
used by the graph encoder too. A skipped hard link does not mean the
file's contents would have been copied. The limited run includes a
15.02 s pause. Opening times were 11.77, 11.94 and 12.27 s respectively.

```powershell
python tools/build_experiment.py --bitcode
python tools/check_experiment.py --bitcode
$base = 'tools/scaling.py','run','--root','target/sf-scale','--modes','session',
        '--cpu-profile','--timeline','--phase-profile','--graph-writes','checkpoint',
        '--incremental-link','--metadata-view','read','--compact-resolver','--release-graph',
        '--object-batch','retain','--stage-objects','digest'
python @base --count 3 --rounds 3 --first-edit 8118 --borrow-bitcode
$ten = '--count','10','--rounds','6'
python @base @ten --first-edit 8122
python @base @ten --first-edit 8129 --borrow-bitcode
python @base @ten --first-edit 8136 --borrow-bitcode --phase-limit backend
```

### Retained objects across module changes

An immutable name is useful while the same codegen unit keeps the same
bytes. Module addition and removal can change both. Even a perfect cache
hit on the new input can change the *set of names* in the LINK command.
In this test the fastest setting kept ordinary [journal names](#remembering-link-inputs-in-a-session)
for the entire partition.

Here are the three-worktree edit waves with a helper alternating between
inline code and a new private module. Each row uses the learned grouping,
read-only metadata, early graph release and the compact resolver. Times
are medians in seconds. Counts are totals across all edited compilations.
Nested LINK processes are a warning sign for fallback. Only verbose LINK
diagnostics can confirm the decision.

| Object handling | Edits | Retained inputs | Nested LINK | Wall | Job CPU | Link CPU |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Digest and retain](results/windows/tuning/keptmod256-digest3.jsonl) | 12 | 3,004 | 12 | 5.63 | 16.92 | 2.45 |
| [Journal and overlap](results/windows/tuning/keptmod256-journal3.jsonl) | 12 | 0 | 0 | 4.74 | 15.77 | 0.67 |
| [Journal and retain](results/windows/tuning/keptmod256-bound3.jsonl) | 18 | 4,404 | 8 | 5.16 | 17.55 | 1.59 |
| [Track recent changes](results/windows/tuning/keptmod256-learn3.jsonl) | 18 | 4,404 | 8 | 5.11 | 17.09 | 1.43 |
| [Repeat with history](results/windows/tuning/keptmod256-repeat3.jsonl) | 18 | 4,394 | 6 | 5.09 | 17.56 | 1.34 |

The first arm created 19 new links and had a 15.22 s final edit.
All retained journal arms reused existing links. Journal staging preserves
names already in the receipt. If a cached unit has lost its original
name, the batch prepares a private temporary so the validated layout
can restore the original spelling. Reversions requiring a content name
hash the entire proposed leaf, including the journal namespace. This
keeps the fallback within the MSVC path limit in the deep test directory.

The [optional patch](../patches/rustc/evaluated/active.patch) remembered
up to 64 changed unit hashes for four full publications. It only affected
whether to stage the object normally. It missed changes on deferred waves
and did not improve on ordinary journal staging, so the driver omits it.

Run each command separately in a [prepared checkout](scaling.md#repeating-the-compiler-experiments).
Use a disposable Skyforge checkout for the last two commands. Apply
`git apply patches/rustc/evaluated/active.patch` there and rebuild with
`python tools/build_experiment.py` immediately before them.

```powershell
$base = 'tools/scaling.py','run','--root','target/sf-scale','--count','3','--modes','session',
        '--cpu-profile','--timeline','--phase-profile','--graph-writes','checkpoint',
        '--incremental-link','--metadata-view','read','--compact-resolver','--release-graph',
        '--cgu-groups','pool','--edit-pattern','module'
python @base --rounds 4 --first-edit 8080 --object-batch retain --stage-objects digest
python @base --rounds 4 --first-edit 8085 --object-batch overlap --stage-objects journal
$both = '--rounds','6','--object-batch','retain','--stage-objects','journal'
python @base @both --first-edit 8097
# Rebuild with active.patch here.
python @base @both --first-edit 8104
python @base @both --first-edit 8111
```

### Keeping a linker filename when the object changes

The [journal and retain experiment](#retained-objects-across-module-changes)
used two different filenames when a codegen unit went from unchanged
to freshly generated. With three worktrees and six module edits,
[verbose LINK diagnostics](results/windows/tuning/slots256-retain3.jsonl)
identified nine full links in 18 edited builds. In each case LINK
reported an added object file. The whole list changed by just one to
three names. The other nine edits updated the executable incrementally.

`--object-batch slots` uses the journal *after* the compiler has
returned the complete partition, including the layout for renamed
units. The compiler hashes each cached input through a guarded handle.
A matching, immutable object can stay hardlinked under the same private
filename. If its contents ever change, the next link needs fresh bytes
at that name. This applies even when a later edit restores an older
object from a checkpoint. Refreshes use fresh compiler output or a
private copy. Skyforge never writes through the link or changes an
incremental object's timestamp.

The journal records retained hits too. Each filename incorporates
the active journal namespace. A new launcher, invalid receipt or failed
link cannot reuse an old mapping. The temporary directory is pinned by
file identity and limited to 512 names and 64 MiB on local NTFS. The
launcher removes the aliases on normal exit. A forcibly terminated
launcher can leave its directory behind in the user's temporary folder.
A missing reservation, a different volume or an unsupported file can
lose reuse. Every compiler still performs its own checks and LINK can
always start over.

With [session slots](results/windows/tuning/slots256-diag3.jsonl),
LINK reported 18 incremental updates in 18 edited builds. Both
diagnostic runs needed a full link in all three opening commands. The
[tests](../tools/check_experiment.py) restore an older EXE and ILK pair,
exercise A → B → A, alter the directory identity and interrupt linking.
They check the binary with an external expected answer and verify the
compiler's cached object IDs, hashes and timestamps.

For timing we removed the diagnostics and compared slots with the faster
previous option, ordinary journal staging with overlapping hardlinks.
Each arm used the same pinned compiler with six edited waves, including
one full checkpoint. CPU columns sum the six waves. Peak is the median
sampled private resident working set in GiB. Both rows at each width
use the learned partition and the compiler's default number of units.

| Worktrees | Staging | Median s | p95 s | Edits s | Entry s | Job CPU s | rustc CPU s | Peak |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | [Overlap](results/windows/tuning/slots256-overlap3.jsonl) | 4.69 | 4.89 | 26.87 | 6.38 | 93.70 | 83.38 | 1.73 |
| 3 | [Slots](results/windows/tuning/slots256-slots3.jsonl) | 4.58 | 13.58 | 35.08 | 6.36 | 85.94 | 76.17 | 1.74 |
| 10 | [Overlap](results/windows/tuning/slots256-overlap10.jsonl) | 8.56 | 9.71 | 50.56 | 15.59 | 546.80 | 488.03 | 5.50 |
| 10 | [Slots](results/windows/tuning/slots256-slots10.jsonl) | 8.22 | 8.52 | 47.20 | 19.64 | 492.95 | 436.70 | 5.52 |

In the ten-way run 14,927 objects reached LINK through a verified
slot. Of these, 271 needed a new name and 14,656 reused an existing
one. The compiler still read and checked the inputs. It refreshed
90 private files compared with 30 in the overlap arm. Total job CPU
fell 9.8% and edit time fell 6.6%. Entry plus edits took 66.84 s with
slots versus 66.15 s with overlap. Seven worktrees were switching
from a different edit pattern on entry to the slots run. Their
opening builds retained only 220 objects each.

The third three-way slot edit took 13.58 s with 14.69 s of job CPU.
Two LINK processes spanned about 4.7 s each and used about a quarter
of a CPU second each. The samples do not explain the wait. Including
it, slots used less CPU and took longer overall. Neither width
establishes a reduction in resident memory.

The driver uses `python tools/build_experiment.py --bitcode`. Run
`python tools/check_experiment.py --bitcode` and use a
[prepared root](scaling.md#reproduce). The extra command at edit 8281
warms the non-diagnostic compiler again.

```powershell
$base = 'tools/scaling.py','run','--root','target/sf-scale','--modes','session',
        '--cpu-profile','--timeline','--phase-profile','--graph-writes','checkpoint',
        '--incremental-link','--metadata-view','read','--compact-resolver','--release-graph',
        '--stage-objects','journal','--borrow-bitcode','--checkpoint-interval','6',
        '--cgu-groups','pool','--edit-pattern','module'
$three = '--count','3','--rounds','6'
$ten = '--count','10','--rounds','6'
python @base @three --object-batch slots --first-edit 8267 --diagnose
python @base @three --object-batch retain --first-edit 8274 --diagnose
python @base --count 3 --rounds 1 --object-batch slots --first-edit 8281
python @base @three --object-batch overlap --first-edit 8283
python @base @three --object-batch slots --first-edit 8290
python @base @ten --object-batch slots --first-edit 8297
python @base @ten --object-batch overlap --first-edit 8304
```

### Keeping the first cached object in place

Two Windows linker helpers used the first regular object as a
filename template. The symbol list needs the crate stem. The import
library needs the output directory. Previously the driver kept an
ordinary temporary for that input, even if it could pin every other
object. With a session journal it made a private copy on every use.

The [isolated driver](../patches/rustc/kept.patch) now asks rustc for
the filename and checks its parent against the active reservation.
It never puts a placeholder or a persistent path in the list of
compiler outputs to remove. The import helper can get the directory
directly. The [copy workers](../patches/rustc/batch.rs) handle the
first input like any other. LINK still receives the same ordered
objects with write protection and file identity checks.

A stable filename can change contents or revert to an older
version. The final codegen layout and [journal](../patches/rustc/journal.rs)
still determine which inputs need a fresh private copy. Changing
the time on a hard link would change the compiler's saved object
too. The [driver check](../tools/check_experiment.py) requires all
eligible cached objects to be retained on the first clean pass.
It also restores old EXE and ILK files, changes file attributes,
reverts code, forces a failed link and checks each successful
executable independently.

All rows below are warm Cargo `--lib --no-run` sessions. Each record
covers six waves, including a full save on the sixth. Tests ran after
timing. The module trial adds and removes modules in private worktrees.
Wall and resident memory are medians. CPU seconds and copy counts are
totals. Memory is the sampled peak across all worktrees in GiB. The
native counters cover the adapter's own file operations.

| Trees | Compiler | Wall s | Six edits s | Job CPU s | Compiler CPU s | Private resident | Private commit | Copies | Bytes copied |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | [Previous](results/windows/tuning/slotio-base3.jsonl) | 4.686 | 27.023 | 89.13 | 78.38 | 1.750 | 2.267 | 27 | 1,351,179 |
| 3 | [Guarded reads](results/windows/tuning/slotio-guard3.jsonl) | 4.557 | 26.227 | 88.08 | 77.17 | 1.718 | 1.886 | 27 | 1,351,179 |
| 3 | [All eligible objects](results/windows/tuning/slotio-new3.jsonl) | 4.662 | 26.914 | 90.02 | 79.28 | 1.748 | 1.911 | 9 | 182,799 |
| 10 | [Previous](results/windows/tuning/slotio-base10.jsonl) | 8.406 | 47.890 | 505.91 | 439.23 | 5.527 | 7.265 | 90 | 4,503,930 |
| 10 | [Guarded reads](results/windows/tuning/slotio-guard10.jsonl) | 8.191 | 47.612 | 504.08 | 440.44 | 5.545 | 6.096 | 90 | 4,503,930 |
| 10 | [All eligible objects](results/windows/tuning/slotio-new10.jsonl) | 8.277 | 48.048 | 503.42 | 442.27 | 5.532 | 6.087 | 30 | 609,330 |
| 10 | [Guarded reads, repeat](results/windows/tuning/slotio-check10.jsonl) | 8.631 | 55.342 | 509.59 | 447.94 | 5.567 | 6.112 | 90 | 4,503,930 |
| 10 | [All eligible objects, repeat](results/windows/tuning/slotio-repeat10.jsonl) | 8.338 | 48.290 | 509.97 | 447.59 | 5.504 | 6.055 | 30 | 609,330 |

Adding read-only views of the graph, query cache and sysroot metadata
together with batched, streamed driver validation reduced peak private
commit by **1.17 GiB** at ten worktrees. Resident memory changed little.
The `slots` preset in the `--development` build now includes these
settings. Its previous `--bitcode` build still works.

Compared with those same read settings, keeping the first input
saved one copy per compiler. The two new ten-way series pinned
**29,974 of 30,034** cached objects. The remaining 60 copies came
from the journal's refresh path. Combined copy volume fell from
9,007,860 to 1,218,660 bytes, **86.5% less**. The compiler still
hashed 1.13 GiB of native inputs across those twelve waves.

The pooled median fell from 8.474 to 8.289 s. Job CPU hardly moved
(1,013.67 to 1,013.39 s). Total elapsed time fell from 102.95 to
96.34 s, but the second control included a 13.33 s edit with
[4.69 s of low activity](#long-pauses) and no measurable Job CPU in
that interval. LINK had yet to start. None of the instrumented file
operations spanned the gap. The first pair took 47.61 and 48.05 s.
There is no clear wall-time win from removing these copies.

The [backend report](../tools/phase_costs.py) now sums CPU time on
the threads preparing cached objects. That includes hashing, opening
files and creating links inside the workers. It excludes later journal
processing. This broader task took 24.88 and 25.45 CPU seconds across
the twelve waves per version, about 2.5% of Job CPU. Worker intervals
overlap. Task CPU cannot be subtracted from elapsed time.

For the function edit, both compilers used the `retained` preset
with checkpoint rotation. A switch from module edits leaves a different
previous checkpoint than a second set of function edits. Both orders
are included. Each row uses ten worktrees over six waves.

| Driver and preceding workload | Wall median s | Total s | Job CPU s | Compiler CPU s | Retained / batched | Object hardlinks | Alias hardlinks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Current after module](results/windows/tuning/slotio-fnnew10.jsonl) | 6.530 | 40.699 | 393.50 | 331.13 | 15,240 / 15,240 | 330 | 20 |
| [Previous after function](results/windows/tuning/slotio-fnbefore10.jsonl) | 6.594 | 40.048 | 387.30 | 333.08 | 15,180 / 15,240 | 60 | 0 |
| [Previous after module](results/windows/tuning/slotio-fnreverse10.jsonl) | 6.573 | 41.121 | 397.02 | 333.75 | 15,180 / 15,240 | 390 | 0 |
| [Current after function](results/windows/tuning/slotio-fnrepeat10.jsonl) | 6.534 | 39.576 | 383.53 | 330.94 | 15,240 / 15,240 | 0 | 0 |

Both versions copied **zero** private object bytes. Both needed 330
additional object hardlinks when the last full checkpoint had a different
partition. The current compiler avoided 60 ordinary temporary links in
each series. In the final run the adapter made no object or alias links
during the entire six-edit window, including the last full checkpoint.
It still hashed 705 MiB of native inputs. Other compiler and linker
work continues to read and write files.

Pooling the orders gave 6.59 vs 6.53 s median wall, 784.31 vs 777.03
Job CPU seconds and 5.31 vs 5.32 GiB median peak private working set
(previous vs current). The differences are small. This comparison
isolates an implementation change within Skyforge. Use the [three-way
benchmark](scaling.md#keeping-checkpoint-files-in-place-on-function-edits)
for results against Cargo and sccache.

For each of the two current ten-way function runs, sum `total_cpu_s`
for the first two intervals in `phase_costs.py`. Together they span
the time from parsing the crate root through expansion and analysis.
Across twelve waves that interval used **467.72 of 777.03 Job CPU
seconds** (60.2%). Preparing cached objects used 16.00 CPU seconds.
On the current ten-way module runs, the same front-end interval used
495.80 of 1,013.39 CPU seconds (48.9%). Backend tasks can overlap
compiler intervals. These measurements cannot be added as independent
wall times.

Across all twelve records, the harness checked the edited behavior
594 times and ran 187 tests on each of 99 final executables.

Using the [prepared fixture](scaling.md#reproduce), build and run
the old cases at commit `00aae34` before switching to the new
compiler. For the original measurement order, keep both sets of
driver and launcher binaries and switch them together. Leave targets
warm. Each measurement still opens a separate session and includes
that cost in its own row.

```powershell
python tools/build_experiment.py --development
python tools/check_experiment.py --development
$run = 'tools/scaling.py','run','--root','target/sf-scale','--modes','session',
       '--cpu-profile','--timeline','--graph-writes','checkpoint','--incremental-link',
       '--metadata-view','read','--phase-profile','--compact-resolver','--release-graph',
       '--borrow-bitcode','--checkpoint-interval','6','--input-io','--input-waits',
       '--disk-profile','--rounds','6'
$modules = '--object-batch','slots','--stage-objects','journal','--cgu-groups','pool',
           '--edit-pattern','module'
$read = '--stream-driver','--batch-driver','--graph-read','read','--query-view','read',
        '--sysroot-view','read'
$body = '--object-batch','retain','--stage-objects','digest','--recycle-inputs'
# Previous
python @run @modules --count 3 --first-edit 9389
python @run @modules @read --count 3 --first-edit 9396
python @run @modules --count 10 --first-edit 9403
python @run @modules @read --count 10 --first-edit 9410
# Current
python @run @modules @read --count 3 --first-edit 9417
python @run @modules @read --count 10 --first-edit 9424
python @run @body @read --count 10 --first-edit 9431
# Previous
python @run @body @read --count 10 --first-edit 9438
python @run @modules @read --count 10 --first-edit 9445
# Current
python @run @modules @read --count 10 --first-edit 9452
# Previous
python @run @body @read --count 10 --first-edit 9459
# Current
python @run @body @read --count 10 --first-edit 9466
python tools/phase_costs.py docs/results/windows/tuning/slotio-fnnew10.jsonl
python tools/phase_costs.py docs/results/windows/tuning/slotio-fnrepeat10.jsonl
python tools/phase_costs.py --backend docs/results/windows/tuning/slotio-repeat10.jsonl
python tools/input_costs.py docs/results/windows/tuning/slotio-repeat10.jsonl
```

### Reserving less memory for dependency metadata

At ten worktrees the compiler's median private commitment at the end
of expansion fell from **800 to 520 MiB**. At codegen submission it
fell from 1,003 to 722 MiB. The difference vanished when rustc released
its context. The resident working set and elapsed time changed little.

The pinned [metadata loader](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/back/metadata.rs)
maps an entire rlib and returns a slice of it. Rustc's
[mapping helper](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_data_structures/src/memmap.rs)
uses copy-on-write views. [Windows charges commitment](https://learn.microsoft.com/en-us/windows/win32/api/memoryapi/nf-memoryapi-mapviewoffile)
for potential writes to the whole view. The distinction matters on
a machine approaching its commit limit.

The [experimental reader](../patches/rustc/views.rs) only handles a
regular local NTFS archive for the x64 MSVC LLVM test target. It
[denies writes and deletion](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew)
through an open read handle, checks the resolved volume and retains the
handle in the owner of the read-only view until after unmapping. A writer,
redirection at the file, missing section, unsupported format or failed
check sends the request to rustc. Dynamic libraries and standalone
metadata files use rustc's usual paths. The experimental build pins the
original loader source. There is no lookup of saved metadata by pathname.
Keep this opt-in for private targets since a concurrent writer can be
denied access while the compiler lives.

The [verification run](results/windows/tuning/views256-verify3.jsonl)
compared 4,404 returned sections byte for byte with the stock loader
over six changed compilations. Each compiler mapped 734 archives totaling
1,690 MB and selected 501 MB of metadata, counting repeated loads. These
are logical view sizes. The [tests](../tools/check_experiment.py) also
replace a dependency at the same path, exercise a conflicting writer and
a hard link, retain a clone after dropping the first slice, and check
the diagnostic from a malformed library.

Both arms below use the same isolated driver with phase counters.
Each pair ran in the order shown, three edits at three worktrees and
six at ten. Times are seconds. Private and resident memory are sampled
peaks in GiB. The job peak is Windows' high-water commitment over
the whole arm, including entry.

| Worktrees | Loader | Wall | Job CPU | rustc CPU | Private | Resident | Job peak | Total wall | Total CPU |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | [Original](results/windows/tuning/views256-base3.jsonl) | 3.95 | 13.12 | 11.09 | 3.08 | 2.21 | 3.27 | 11.98 | 40.80 |
| 3 | [Read-only](results/windows/tuning/views256-read3.jsonl) | 4.01 | 13.41 | 11.12 | 2.27 | 2.20 | 2.45 | 12.18 | 41.20 |
| 10 | [Read-only](results/windows/tuning/views256-read10.jsonl) | 8.09 | 77.34 | 67.90 | 7.43 | 7.18 | 7.80 | 49.87 | 487.56 |
| 10 | [Original](results/windows/tuning/views256-base10.jsonl) | 8.02 | 76.90 | 66.80 | 10.18 | 7.18 | 10.55 | 49.90 | 484.83 |

The change reduced job peak commitment by 2.75 GiB at ten. Total CPU
rose 0.6%. To repeat on [prepared targets](scaling.md#repeating-the-compiler-experiments),
run the following in PowerShell. Use separate output files for each command.

```powershell
$base = 'tools/scaling.py','run','--root','target/sf-scale','--modes','session',
        '--cpu-profile','--timeline','--phase-profile','--graph-writes','checkpoint',
        '--incremental-link','--object-batch','fused','--stage-objects','digest'
python @base --count 3 --rounds 2 --first-edit 7830 --metadata-view verify
python @base --count 3 --rounds 3 --first-edit 7833
python @base --count 3 --rounds 3 --first-edit 7837 --metadata-view read
python @base --count 10 --rounds 6 --first-edit 7841 --metadata-view read
python @base --count 10 --rounds 6 --first-edit 7848
```

### Reusing live mappings and releasing compiler state earlier

The [read-only loader](../patches/rustc/views.rs) can also look up a
mapping the current compilation still holds. It opens and checks the
requested file first. A local NTFS device, volume serial number and
file index identify the stream, with alternate streams excluded. A weak
reference must still upgrade and the length must match. A busy index or
a miss takes the ordinary mapping path. The index holds at most 1,024
weak references and never extends a mapping's lifetime.

In [six changed compilations](results/windows/tuning/views256-check3.jsonl)
the verification mode checked all 4,404 slices against rustc. Each compiler
found 238 live mappings among 734 requests. Their logical archive lengths
sum to 341,685,706 bytes per compiler. Those lengths do not measure reads
or memory saved.

Separately, [early graph release](../patches/rustc/release.patch) drops
the linker's reference to the dependency graph when the type context ends.
The work product index writer still runs and asserts that no type context
is active. The pinned compiler only needed this reference to check that no
dependency task was running. Compiler validation, codegen and publication
rules are unchanged.

Each row covers six ten-worktree edits using retained inputs and digest
staging. Time is in seconds. The release column gives median private MiB
per compiler just after the type context exits. The next column gives
the median sampled peak of private resident GiB over the whole job.

| Loader and graph lifetime | Wall | Job CPU | At release | Peak | Total wall | Total CPU |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Read, early](results/windows/tuning/views256-early10.jsonl) | 6.91 | 67.05 | 228.6 | 5.74 | 42.84 | 421.98 |
| [Reuse, early](results/windows/tuning/views256-both10.jsonl) | 6.78 | 65.82 | 227.6 | 5.77 | 42.46 | 418.00 |
| [Reuse, ordinary](results/windows/tuning/views256-reuse10.jsonl) | 6.94 | 67.84 | 462.4 | 5.74 | 42.54 | 423.06 |
| [Read, ordinary](results/windows/tuning/views256-normal10.jsonl) | 6.87 | 66.98 | 463.5 | 5.77 | 42.41 | 417.25 |

Releasing the graph freed about 235 MiB per compiler after the peak.
Neither change produced a convincing speedup.

### Detaching empty syntax index entries

A [trace after analysis](results/windows/tuning/lower256-scan3.jsonl)
found 4,121 of 29,859 entries still holding the resolver. All were
`AstOwner::NonOwner` slots, which fall back to an ancestor. Together
they pinned one shared table with 415,835 partial resolutions and 15,874
owners. The [lowering patch](../patches/rustc/resolver.patch) gives all
13,985 non-owner slots an empty shared table at indexing time. Every
real owner keeps the original. In [nine more compilations](results/windows/tuning/lower256-detach3.jsonl)
the same 4,121 slots remained after analysis, now holding zero resolutions
and owners. The integration tests cover generated items, traits, nested definitions and recovery
from a type error.

Median private commitment at codegen submission fell from 721 to 686 MiB
per compiler. The table compares six ten-worktree edits per arm. Peak and
area are sampled private **resident** memory in GiB and GiB·s respectively.
The third run also uses early release and the backend concurrency limit.
It measures the combination, including time waiting for slots.

| Settings | Wall | Job CPU | Peak | Area | Total wall | Total CPU |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Compact](results/windows/tuning/lower256-memory10.jsonl) | 7.23 | 68.65 | 5.47 | 22.28 | 43.36 | 421.59 |
| [Original](results/windows/tuning/lower256-full10.jsonl) | 6.80 | 66.48 | 5.76 | 21.93 | 42.25 | 417.73 |
| [Compact, early, backend limit](results/windows/tuning/lower256-left10.jsonl) | 7.07 | 61.10 | 5.36 | 21.11 | 43.81 | 383.78 |

The smaller resolver lowered peak memory. Its longer runtime offset the
benefit in the memory integral. Entry took 43.70 s in the first arm
after a change of diagnostic flags, versus 11.73 and 11.95 s. Entry is
separate in all three records.

Repeat on [prepared targets](scaling.md#repeating-the-compiler-experiments)
with the pinned experimental driver. Write each command to a separate
JSONL file. The two diagnostic runs also change compiler flags on entry.

```powershell
$base = 'tools/scaling.py','run','--root','target/sf-scale','--modes','session',
        '--cpu-profile','--timeline','--phase-profile','--graph-writes','checkpoint',
        '--incremental-link','--object-batch','retain','--stage-objects','digest'
$ten = '--count','10','--rounds','6'
python @base --count 3 --rounds 2 --first-edit 8020 --metadata-view check-reuse --release-graph
python @base @ten --first-edit 8023 --metadata-view read --release-graph
python @base @ten --first-edit 8030 --metadata-view reuse --release-graph
python @base @ten --first-edit 8037 --metadata-view reuse
python @base @ten --first-edit 8044 --metadata-view read
$trace = '--count','3','--rounds','3','--metadata-view','check-reuse','--release-graph','--diagnose'
python @base @trace --first-edit 8051
python @base @trace --first-edit 8055 --compact-resolver
python @base @ten --first-edit 8059 --metadata-view read --compact-resolver
python @base @ten --first-edit 8066 --metadata-view read
python @base @ten --first-edit 8073 --metadata-view read --compact-resolver --release-graph --phase-limit backend
```

### Can rustc reuse the traits in scope?

The optional [resolver patch](../patches/rustc/candidates.patch) tries
two ways to reduce repeated work during late name resolution. Both
start after import resolution. Neither keeps syntax or compiler arena
references across crates or builds.

* `reuse` remembers the ordered candidates for the current module,
  enclosing trait and hygienic name in the value namespace. It clears
  the table at 1,024 entries. The first visit records the same set
  insertions for linting and glob imports as the ordinary walk.
* `index` maps a method name to a bit mask of visible traits in the
  external prelude. It preserves declaration order, retains trait
  aliases and still walks transitive imports. Mixed, local or large
  tables use the normal walk.
* `verify` checks each bit against rustc's own predicate and repeats
  each memoized lookup, including definition IDs, import lists and
  ambiguity flags. [Nine edited builds](results/windows/tuning/traits256-check3.jsonl)
  checked 199,215 hits, of which 47,205 were nonempty. More tests
  exercise distinct block scopes, glob imports, macros, missing and
  ambiguous methods and unused import diagnostics with stock rustc.

Each row used the same experimental compiler for six waves of ten
localized edits, with a full checkpoint on the sixth. Expansion is
median elapsed time from the parsed root to the expansion callback,
per compiler. Remaining time columns are in seconds. CPU totals
cover all six edited waves. Peak is median private resident GiB.

| Lookup | Expansion ms | Median wall | Total wall | Job CPU | rustc CPU | Peak |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Both](results/windows/tuning/traits256-both10.jsonl) | 2,505 | 6.47 | 40.05 | 387.55 | 336.84 | 5.38 |
| [Control](results/windows/tuning/traits256-control10.jsonl) | 2,500 | 6.45 | 39.82 | 392.12 | 339.92 | 5.39 |
| [Index](results/windows/tuning/traits256-index10.jsonl) | 2,484 | 6.39 | 39.64 | 386.00 | 334.12 | 5.41 |
| [Reuse](results/windows/tuning/traits256-reuse10.jsonl) | 2,514 | 6.37 | 39.64 | 385.28 | 334.78 | 5.39 |

Each compiler found 22,135 hits in 50,536 lookups with memoization.
Even so, both individual changes finished only 0.18 s sooner over
all six waves, and the combination took longer. These differences are
too small to recommend switching the resolver. Neither the regular
driver nor the default experiment replaces it.

```powershell
python tools/build_experiment.py --bitcode --candidates
python tools/check_experiment.py --bitcode --candidates
$base = 'tools/scaling.py','run','--root','target/sf-scale','--modes','session',
        '--cpu-profile','--timeline','--phase-profile','--graph-writes','checkpoint',
        '--incremental-link','--metadata-view','read','--compact-resolver','--release-graph',
        '--object-batch','retain','--stage-objects','digest','--borrow-bitcode','--checkpoint-interval','6'
python @base --count 3 --rounds 3 --first-edit 8221 --trait-candidates verify
$ten = '--count','10','--rounds','6'
python @base @ten --first-edit 8225 --trait-candidates both
python @base @ten --first-edit 8232
python @base @ten --first-edit 8239 --trait-candidates index
python @base @ten --first-edit 8246 --trait-candidates reuse
```

### Reusing the location of an item's definition

While hashing HIR nodes, rustc often needs the source span and definition
fingerprint of the item being hashed. The [experiment](../patches/rustc/owner.rs)
looks up that pair once per owner. It uses the
[pinned compiler's relative encoding](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_middle/src/ich.rs#L109-L132)
only for non-dummy spans inside that exact parent. It retains hygiene and parent identity. All other spans use the
ordinary implementation. No owner data survives the call.

The [verification run](results/windows/tuning/owners256-check3.jsonl)
compared both the body hash and the attribute hash with rustc for all
142,866 owners in nine edited compilations. Each compiler handled
1,115,183 spans directly and delegated 438,231. A separate test changes
line offsets, included source and environment variables, triggers a
type error and exchanges one incremental directory with stock rustc.

We then repeated the timing comparison in reverse order. Each row covers
six synchronized waves of ten worktrees. Analysis is the median interval
in seconds between the expansion and analysis callbacks. Peak is the
median sampled private working set in GiB. CPU columns total all six waves.

| Hashing | Median s | Analysis s | Total s | Job CPU s | rustc CPU s | Peak |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Reuse](results/windows/tuning/owners256-reuse10.jsonl) | 6.57 | 1.451 | 41.98 | 398.59 | 340.55 | 5.34 |
| [Control](results/windows/tuning/owners256-control10.jsonl) | 6.50 | 1.414 | 40.93 | 389.11 | 338.89 | 5.38 |
| [Control](results/windows/tuning/owners256-repeat10.jsonl) | 6.40 | 1.401 | 39.88 | 390.03 | 338.16 | 5.45 |
| [Reuse](results/windows/tuning/owners256-final10.jsonl) | 6.31 | 1.372 | 39.42 | 386.70 | 334.86 | 5.48 |

The direction changed with run order. Across twelve waves, elapsed time
was 81.40 s with reuse and 80.81 s without it. The standard experimental
driver omits the patch. These commands use the same driver for all four
timings and a [prepared root](scaling.md#reproduce).

```powershell
python tools/build_experiment.py --bitcode --owners
python tools/check_experiment.py --bitcode --owners
$base = 'tools/scaling.py','run','--root','target/sf-scale','--modes','session',
        '--cpu-profile','--timeline','--phase-profile','--graph-writes','checkpoint',
        '--incremental-link','--metadata-view','read','--compact-resolver','--release-graph',
        '--stage-objects','digest','--borrow-bitcode','--checkpoint-interval','6',
        '--object-batch','retain'
python @base --count 3 --rounds 3 --first-edit 8311 --owner-hash verify
$ten = '--count','10','--rounds','6'
python @base @ten --first-edit 8315 --owner-hash reuse
python @base @ten --first-edit 8322
python @base @ten --first-edit 8329
python @base @ten --first-edit 8336 --owner-hash reuse
```

### Removing copies inside rustc's front end

The Windows `--frontend` build stages the parser, expansion, procedural
macro server and metadata decoder from the pinned rustc source. Four
independent switches test whether avoiding small copies can save CPU.

- `--parser cursor` omits redundant token cursor snapshots around attributes.
- `--expansion both` skips empty expansion walks and avoids rebuilding a
  token stream when it can be used unchanged.
- `--bridge both` uses a bounded contiguous span prefix and a few recent
  token stream handles. The procedural macros still run.
- `--decoded both` avoids duplicate root and filename decoding and takes
  offsets from an imported source file without cloning its handle.

In the [verification run](results/windows/tuning/front256-verify3.jsonl),
a typical compiler checked 93,788 parser snapshots, 14,546 expansion
leaves, 452,236 procedural macro handle lookups and 196,774 metadata
operations. All 289 procedural macro invocations ran. The token-stream
shortcut never fired in the Cargo workload. Separate compiler tests
compare successful builds, diagnostic source locations, side effects,
macro panics, recovery and changes to dependencies with stock rustc.
The counters describe internal operations. They do not establish how
many CPU seconds or bytes were saved.

Each comparison uses the same binary, source edit shape, job limits and
retained linker inputs. The driver was 20.6 MiB compared with 6.8 MiB for
the smaller experimental compiler. Both arms streamed validation. Opening
and median edited times are seconds. Totals cover the edited waves only.
Memory is the median peak of the aggregate private working set in GiB.

| Trees | Waves | Switches | Opening | Edit | Wall total | Job CPU total | rustc CPU total | Peak |
| ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | 3 | [Off](results/windows/tuning/front256-control3.jsonl) | 5.55 | 3.70 | 11.11 | 35.73 | 30.05 | 1.69 |
| 3 | 3 | [On](results/windows/tuning/front256-all3.jsonl) | 5.57 | 3.68 | 11.02 | 34.75 | 29.48 | 1.68 |
| 10 | 6 | [Off](results/windows/tuning/front256-control10.jsonl) | 11.95 | 6.59 | 41.23 | 403.52 | 348.25 | 5.28 |
| 10 | 6 | [On](results/windows/tuning/front256-all10.jsonl) | 12.06 | 6.64 | 41.12 | 404.67 | 350.27 | 5.31 |
| 10 | 6 | [On](results/windows/tuning/front256-all-b10.jsonl) | 12.19 | 6.59 | 40.92 | 397.03 | 344.98 | 5.31 |
| 10 | 6 | [Off](results/windows/tuning/front256-control-b10.jsonl) | 12.11 | 6.56 | 40.96 | 401.36 | 345.92 | 5.33 |

Across twelve ten-way edits the enabled arms took 82.04 s and used
695.25 compiler CPU seconds, versus 82.20 s and 694.17 compiler CPU
seconds in the controls. This gives no compelling reason to enable the
changes. They are omitted from the ordinary build.

```powershell
python tools/build_experiment.py --bitcode --frontend
python tools/check_experiment.py --bitcode --frontend
$bench = 'tools/scaling.py','run','--root','target/sf-scale','--modes','session','--cpu-profile',
         '--timeline','--graph-writes','checkpoint','--incremental-link','--object-batch','retain',
         '--stage-objects','digest','--metadata-view','read','--phase-profile','--compact-resolver',
         '--release-graph','--borrow-bitcode','--checkpoint-interval','6','--input-io','--stream-driver'
$all = '--parser','cursor','--expansion','both','--bridge','both','--decoded','both'
python @bench --count 3 --rounds 2 --first-edit 8781 --parser verify --expansion verify --bridge verify --decoded verify
python @bench --count 3 --rounds 3 --first-edit 8784
python @bench --count 3 --rounds 3 --first-edit 8788 @all
$ten = '--count','10','--rounds','6'
python @bench @ten --first-edit 8792
python @bench @ten --first-edit 8799 @all
python @bench @ten --first-edit 8806 @all
python @bench @ten --first-edit 8813
```

#### Waiting to clone a parser cursor

The [deferred cursor pilot](../patches/rustc/lazy_cursor.rs) uses the
outer token position while the parser decides whether to capture a
nested token stream. A capture within 128 advances can replay from that
position. Other paths keep their own cursor. The
[verification arm](results/windows/tuning/lazy256-verify3.jsonl) checked
52,446 positions over six edited compilations against eager snapshots.
Each compiler typically avoided 8,689 clones, replayed 52 cursors and
advanced 2,028 extra tokens. No data survives the enclosing capture.

Both timing arms already skip the 93,788 redundant snapshots described
above. Using the same driver and `$bench` arguments, we repeated the
ten-way comparison in reverse order. CPU columns cover the whole series
of edited waves. Peak is the median private resident working set in GiB.

| Trees | Edits | Parser | Median s | Total s | Job CPU s | Compiler CPU s | Peak |
| ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 3 | 3 | [Cursor](results/windows/tuning/lazy256-base3.jsonl) | 3.77 | 11.40 | 36.72 | 30.55 | 1.70 |
| 3 | 3 | [Deferred](results/windows/tuning/lazy256-lazy3.jsonl) | 3.71 | 11.12 | 35.27 | 29.62 | 1.69 |
| 10 | 6 | [Cursor](results/windows/tuning/lazy256-base10.jsonl) | 6.71 | 41.67 | 405.98 | 351.44 | 5.30 |
| 10 | 6 | [Deferred](results/windows/tuning/lazy256-lazy10.jsonl) | 6.72 | 41.47 | 405.42 | 351.86 | 5.30 |
| 10 | 6 | [Deferred](results/windows/tuning/lazy256-repeat10.jsonl) | 6.56 | 41.23 | 400.33 | 348.05 | 5.31 |
| 10 | 6 | [Cursor](results/windows/tuning/lazy256-control10.jsonl) | 6.65 | 41.28 | 401.38 | 348.28 | 5.30 |

The deferred arms avoided another 1,042,680 cursor clones in total. The
elapsed difference across twelve waves was 82.95 versus 82.70 s.
Compiler CPU rose from 699.72 to 699.91 s. This provides little reason
to add the replay logic to a normal build.

```powershell
python tools/build_experiment.py --bitcode --frontend --lazy-cursor
python tools/check_experiment.py --bitcode --frontend --lazy-cursor
python @bench --count 3 --rounds 2 --first-edit 8830 --parser lazy-verify
python @bench --count 3 --rounds 3 --first-edit 8833 --parser cursor
python @bench --count 3 --rounds 3 --first-edit 8837 --parser lazy
python @bench @ten --first-edit 8841 --parser cursor
python @bench @ten --first-edit 8848 --parser lazy
python @bench @ten --first-edit 8855 --parser lazy
python @bench @ten --first-edit 8862 --parser cursor
```

#### Reserving space for name resolution

An isolated `--frontend` build can pre-size four empty lookup tables as
rustc begins collecting definitions for the crate root. It uses the
number of syntax identifiers already assigned. It never traverses the
source to estimate a count, replaces a nonempty table, skips a resolution
or changes how many entries are inserted. The default makes no reservation.

On Cargo, 303,619 identifiers had been assigned by this point. The count
reached 808,489 after expansion. The [small pilot](results/windows/tuning/reserve256-measure1.jsonl)
tested an initial estimate of one partial resolution per four identifiers,
[first on its own](results/windows/tuning/reserve256-partial1.jsonl) and
[then with smaller tables](results/windows/tuning/reserve256-all1.jsonl).
Neither reduced total page faults in two one-checkout edits. The larger
trial requested 262,144 partial resolutions, 16,384 owners, 32,768
pattern spans and 4,096 blocks, with a cap on each estimate. Each of
the 240 measured compilers finished with exactly 415,835, 15,874,
31,876 and 4,203 entries respectively. Map capacity can exceed a hint.

In two blocks per variant, ten checkouts ran six edits each. The table
pools twelve waves per row. Fault counts are Windows Job or summed
compiler process observations, including soft faults. CPU and total
wall time are sums over the edited waves. All other figures are medians.

| Allocation | Faults through expansion | Whole Job faults | Wave s | Peak private resident GiB | Total wall s | Job CPU s | Compiler CPU s |
|---|---:|---:|---:|---:|---:|---:|---:|
| [Control](results/windows/tuning/reserve256-base10.jsonl) and [repeat](results/windows/tuning/reserve256-close10.jsonl) | 1,381,134 | 2,739,876 | 6.71 | 5.28 | 94.75 | 805.03 | 698.48 |
| [Large hints](results/windows/tuning/reserve256-large10.jsonl) and [repeat](results/windows/tuning/reserve256-repeat10.jsonl) | 1,347,800 | 2,727,977 | 6.58 | 5.32 | 82.22 | 801.69 | 695.56 |

The expansion interval starts after root parsing. Part of the drop
moved to analysis, where faults rose from 585,789 to 598,130. The final
control's third edit took 18.57 s. Its first five external linkers all
finished at 18.01 s after about 11.62 s each, and its next five finished
within 0.27 s of starting. This long pause accounts for much of the
difference in wall totals. The small CPU change and higher observed peak
do not justify enabling this experiment by default.

Use the `$bench` arguments and isolated `--frontend` driver above.
`tools/check_experiment.py --bitcode --frontend` also checks changing
source, generated code, missing-name diagnostics and stock interchange.

```powershell
$pilot = '--count','1','--rounds','2','--batch-driver','--input-waits'
python @bench @pilot --first-edit 8993 --capacity measure
python @bench @pilot --first-edit 8996 --capacity partial
python @bench @pilot --first-edit 8999 --capacity all
$wide = '--count','10','--rounds','6','--batch-driver','--input-waits'
python @bench @wide --first-edit 9003 --capacity measure
python @bench @wide --first-edit 9010 --capacity large
python @bench @wide --first-edit 9017 --capacity large
python @bench @wide --first-edit 9024 --capacity measure
```

#### Optimizing the experimental compiler itself

Build the staged driver and its local compiler crates with
[rustc profile feedback](https://doc.rust-lang.org/rustc/profile-guided-optimization.html).
This leaves the installed toolchain, project options and test code alone.
Train on [four edits in a single checkout](results/windows/tuning/host-pgo-train1.jsonl).
Use a new empty directory, trusted training inputs and the matching
`llvm-profdata` from Rust 1.100.1's `llvm-tools-preview`. The local
19,109,040-byte merged profile contained 52,534 functions. It is a
build input and is not shipped.

| Driver | Median edit s | Total wall s | Job CPU s | Compiler CPU s | Peak private resident GiB | Peak private commit GiB |
|---|---:|---:|---:|---:|---:|---:|
| [Standard](results/windows/tuning/host-base10.jsonl) and [repeat](results/windows/tuning/host-close10.jsonl) | 6.56 | 81.68 | 797.06 | 690.84 | 5.30 | 7.00 |
| [Trained](results/windows/tuning/host-use10.jsonl) and [repeat](results/windows/tuning/host-repeat10.jsonl) | 6.30 | 79.17 | 760.13 | 655.72 | 5.49 | 7.19 |

Both rows pool twelve edits across ten simultaneous checkouts. Peaks
are medians of sampled per-wave sums. Median compiler CPU for the
interval after root parsing through expansion fell from 25.35 to 23.32 s,
and analysis fell from 14.38 to 13.64 s. The 5.1% compiler CPU reduction
came with about 200 MiB more peak private resident memory. Keep profile
feedback experimental. Training and compiler rebuilds are excluded from
the comparison and the training and test workloads use the same project.

Use `$bench` and `$wide` from above. Replace `$profdata` if the matching
tool is extracted outside the toolchain. Exit any previous session
before replacing the experimental driver.

```powershell
$build = 'tools/build_experiment.py','--bitcode','--frontend'
$profdata = Join-Path (rustc +1.100.1 --print sysroot) 'lib/rustlib/x86_64-pc-windows-msvc/bin/llvm-profdata.exe'
python @build --host-generate target/host-llvm/raw
python @bench --count 1 --rounds 4 --first-edit 8960 --batch-driver
& $profdata merge -o target/host-llvm/host.profdata target/host-llvm/raw
python @build
python @bench @wide --first-edit 8965
python @build --host-profile target/host-llvm/host.profdata
python @bench @wide --first-edit 8972
python @bench @wide --first-edit 8979
python @build
python @bench @wide --first-edit 8986
```

#### Training a compiler for one machine

I also tried training a build with one codegen unit per local compiler
crate and targeting this CPU. These options apply only while building
the experimental compiler. The project's release profile and compilation
target stay unchanged. Do not distribute a `--host-native` binary as a
portable compiler.

A [four-edit training run](results/windows/tuning/hostcpu-train1.jsonl)
produced an 8,873,728-byte profile with 21,690 functions. I checked
[two edits in three checkouts](results/windows/tuning/hostcpu-check3.jsonl)
before timing. The ten-way comparisons use both read-only incremental
readers. Each row pools twelve edits. The control uses the smaller
staged driver. This comparison measures the combined change, including
the extra staged front-end crates.

| Driver | Median edit s | Total wall s | Job CPU s | Compiler CPU s | Cargo CPU s | Peak private resident GiB | Peak private commit GiB |
|---|---:|---:|---:|---:|---:|---:|---:|
| [Regular](results/windows/tuning/hostcpu-base10.jsonl) and [repeat](results/windows/tuning/hostcpu-close10.jsonl) | 6.39 | 79.37 | 776.30 | 671.08 | 59.63 | 5.42 | 6.78 |
| [Tuned](results/windows/tuning/hostcpu-tuned10.jsonl) and [repeat](results/windows/tuning/hostcpu-repeat10.jsonl) | 6.44 | 80.07 | 777.28 | 666.52 | 67.23 | 5.43 | 6.79 |

The tuned driver spent 4.56 fewer compiler CPU seconds. Cargo CPU
rose by 7.61 seconds. Total CPU and elapsed time were slightly higher
and there was no peak memory advantage. Keep the regular build.

Use `$bench` and `$profdata` from above. The two compiler binaries
can also be built once and switched between closed sessions.

```powershell
$build = 'tools/build_experiment.py','--bitcode','--query-view'
$tune = '--frontend','--host-native','--host-units','1'
$mapped = '--batch-driver','--input-waits','--graph-read','read','--query-view','read'
$ten = '--count','10','--rounds','6'
python @build @tune --host-generate target/host-llvm/cpu-raw
python @bench @mapped --count 1 --rounds 4 --first-edit 9072
& $profdata merge -o target/host-llvm/cpu.profdata target/host-llvm/cpu-raw
python @build @tune --host-profile target/host-llvm/cpu.profdata
python @bench @mapped --count 3 --rounds 2 --first-edit 9077
python @build
python @bench @mapped @ten --first-edit 9080
python @build @tune --host-profile target/host-llvm/cpu.profdata
python @bench @mapped @ten --first-edit 9087
python @bench @mapped @ten --first-edit 9094
python @build
python @bench @mapped @ten --first-edit 9101
```

### Opening a baseline in a different checkout

The normal sharing wrapper creates a private history before invoking
rustc. It tries to hardlink closed native objects and copies compiler
metadata and pre-LTO bitcode. The direct-read experiment lets the pinned
Windows compiler use the donor as its previous session just once.
It holds the producer's shared lock while reading, checks the session
shape and work product names and keeps file handles open to exclude data
writers. The compiler writes the next complete checkpoint into a new
private directory. A second edit uses that directory.

This is an opt-in experiment for trusted, local NTFS stores. It depends
on the **pinned compiler's** use of distinct previous and working
directories. It excludes reusable compiler workers, custom linkers,
semantic restores and the experimental incremental linker. A rejected
candidate builds privately. Unknown layouts, busy files and bad headers
must not cause the producer to be deleted. A selected donor is only a
candidate until rustc loads it. The driver does not authenticate caches
from other users or sandbox code in a build.

#### What the copy costs

The [runner](../tools/bench_seeds.py) times three concurrent Cargo library
test builds through `--no-run`. It uses the same regular release linker
and warm dependencies for both arms. Each wave starts with three missing
private incremental histories. A single 517-file, 159.85 MiB baseline is
renamed into each isolated store between waves. The runner checks file
IDs, timestamps, lengths and SHA-256 digests of the donor after every wave,
requires successful graph decoding, checks independent metadata file IDs
and runs all 187 tests on every resulting executable outside the timer.
Each of four distinct edits ran once per arm, alternating the order in
pairs. Ordinary private *warm edit* results are a separate experiment.

The pilot let one of the timed checkouts supply the baseline. In the main
comparison all three checkouts differed from the fourth donor. The reduced
memory experiment enables the read-only graph and dependency metadata
views, compact resolver and earlier graph release on **both** paths.

| Setup | Path | Median wave (s) | Four waves (s) | Job CPU (s) | rustc CPU (s) | LINK CPU (s) | Read / write (MiB) | Peak private resident (GiB) | Peak private commit (GiB) | Private GiB·s resident |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Pilot](results/windows/tuning/direct256-root3.jsonl) | Fork | 14.33 | 57.32 | 93.55 | 85.41 | 4.21 | 1,514 / 900 | 2.16 | 3.19 | 17.78 |
| Pilot | Direct | 12.87 | 51.49 | 92.34 | 84.98 | 4.15 | 1,064 / 449 | 2.16 | 3.24 | 16.61 |
| [Separate donor](results/windows/tuning/direct256-away3.jsonl) | Fork | 15.78 | 63.49 | 129.10 | 122.63 | 3.21 | 1,202 / 907 | 2.66 | 4.04 | 23.23 |
| Separate donor | Direct | 14.65 | 58.49 | 129.66 | 123.27 | 3.33 | 752 / 457 | 2.88 | 4.18 | 23.19 |
| [Reduced memory](results/windows/tuning/direct256-lean3.jsonl) | Fork | 15.81 | 63.47 | 129.09 | 122.22 | 3.18 | 1,202 / 907 | 2.58 | 3.13 | 18.98 |
| Reduced memory | Direct | 14.53 | 57.92 | 129.08 | 123.02 | 3.19 | 752 / 457 | 2.82 | 3.31 | 19.55 |

Except for the four-wave wall sum, each column is a median over four
waves. I/O counts are logical transfers recorded by the Windows Job.
The separate donor saved 451 MiB of writes and about 1.13 seconds per
wave. Total Job CPU across four waves was 517.20 seconds for the fork
and 518.64 seconds for direct reads. Removing the fork did not remove
the compilation. Peak resident memory increased as the compiler phases
overlapped more. Releasing state earlier reduced the area under the
memory curve and peak commit but left a resident peak above the regular
fork. This is one reason direct reads remain opt-in.

In each separate-donor wave, 546 of 768 native objects retained donor
file identities in **both** arms. Of 768 pre-LTO files, 666 retained
donor identities on the direct path and zero on the fork path. Across
three private checkpoints the native files totaled 67.20 MiB logically,
of which 45.00 MiB shared donor IDs on the direct path and 15.37 MiB on
the fork path. The three new graphs, query caches and work product
indexes occupied 412.84 MiB of private bytes in each arm. File identities
measure physical sharing. Copies can still be reused by LLVM.

#### Compiler concurrency for the first private build

The following shorter comparisons used two paired edits per row, on
three different checkouts with a fourth donor. Each ran with the reduced
memory options. The budget is `CARGO_BUILD_JOBS` per checkout after
priming. There was no global change to the user's Cargo configuration.

| Jobs per checkout | Path | Median wave (s) | Job CPU (s) | rustc CPU (s) | Peak private resident (GiB) | Private GiB·s resident |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| [8](results/windows/tuning/direct256-jobs8.jsonl) | Fork | 14.86 | 121.71 | 114.84 | 2.56 | 17.28 |
| 8 | Direct | 13.46 | 122.12 | 115.76 | 2.71 | 17.40 |
| [6](results/windows/tuning/direct256-jobs6.jsonl) | Fork | 15.24 | 115.63 | 108.33 | 2.54 | 17.57 |
| 6 | Direct | 13.75 | 116.20 | 109.84 | 2.68 | 17.42 |
| [4](results/windows/tuning/direct256-jobs4.jsonl) | Fork | 16.33 | 100.61 | 93.13 | 2.51 | 18.60 |
| 4 | Direct | 14.81 | 100.72 | 94.59 | 2.62 | 18.47 |

The fastest option had eight jobs. The four-job direct run had both
lower CPU and a slightly lower peak than the earlier unrestricted
15.78 s fork. At the **same** job budget the direct path still peaked
higher. The job limit affects the computation as well as the overlap.
All six short series retained 549 native object names per wave against
546 in the unrestricted trials. These small trials do not justify a
global default.

The six- and four-job profiles also compared every native file with the
donor by name and SHA-256 after timing. In every wave, 741 of 768 native
objects and 747 of 768 pre-LTO files matched by bytes. Direct reads
retained 549 and 666 file identities respectively. The recorded colors
after codegen submission were green for all 256 units per build, even
when work had clearly taken place. A final green count cannot measure
avoided computation. Neither the observation nor a matching post-build
hash authorizes reuse.

#### Reproduce the direct-read comparison

Use the Windows Cargo fixture from [the scaling guide](scaling.md) with
at least four checkouts, the profiling Python environment and the
experimental driver built with `--bitcode`. All setups share the private
`target/seed` dependency directory inside each benchmark checkout. The optional `--prime-cache`
uses a private sccache server for preparation and shuts it down before
the timed commands.

```powershell
$seed = 'tools/bench_seeds.py','--root','target/sf-scale','--count','3','--pairs','4','--prime-cache'
python @seed --first-edit 8650 --include-producer > target/direct256-root3.jsonl
python @seed --first-edit 8660 > target/direct256-away3.jsonl
python @seed --first-edit 8670 --lean --graph-read read > target/direct256-lean3.jsonl
$lean = '--pairs','2','--lean','--graph-read','read'
python @seed @lean --first-edit 8680 --cargo-jobs 8 > target/direct256-jobs8.jsonl
python @seed @lean --first-edit 8684 --cargo-jobs 6 --observe > target/direct256-jobs6.jsonl
python @seed @lean --first-edit 8688 --cargo-jobs 4 --observe > target/direct256-jobs4.jsonl
python tools/bench_seeds.py --summarize target/direct256-away3.jsonl
```

#### What rustc actually generated

The [single-checkout trace](results/windows/tuning/direct256-audit1.jsonl)
uses a second checkout as the donor. For each of four builds the compiler
observed all 256 code generation units green *after* submission. At the
LLVM boundary, 34 modules were newly serialized, 39 were reoptimized from
previous bitcode and 183 bypassed optimization. Only the last count
measures object reuse at that decision. All 34 new modules went through
the backend. Of those, 27 matched the previous bitcode byte for byte,
20 also had the same ThinLTO key and all 20 produced byte-identical
objects. Seven equal bitcode inputs had a different key.

The [second trace](results/windows/tuning/direct256-crates1.jsonl) names
the first red dependency found when walking the previous graph. For 26
units, this was an external crate hash reached through optimized MIR.
Twenty paths led to `cargo_util_schemas`, five to `cargo_platform` and
one to `cargo_util_terminal`. Seven other paths reached local HIR
lowering. These paths identify candidates for investigation. A unit can
have several red inputs and the count cannot determine why *every*
module was regenerated.

The optional `--observe` instrument checks the previous records and opens
files for comparison. It adds work to the compiler. Use separate runs
without it to measure an optimization. These counts never authorize
skipping code generation. The donor included two units with assembly,
which can depend on additional files read during code generation.

```powershell
$trace = 'tools/bench_seeds.py','--root','target/sf-scale','--count','1','--pairs','2','--prime-cache','--lean','--graph-read','read','--cargo-jobs','6','--observe'
python @trace --first-edit 8745 > target/direct256-crates1.jsonl
```

#### Why dependency paths affect reuse

An otherwise identical `include!` of a generated Rust file under two
different `OUT_DIR` roots produced different crate hashes. In a small
standalone check, mapping the full path made those hashes agree, but
`file!()` inside the included file then returned the virtual path.
Limiting the remap to coverage or debug info preserved `file!()` and left
the hashes different. The wrapper therefore accepts existing prefix flags
only if they match its complete ordered list for the local target. It
neither replaces other user mappings nor chooses a dependency path policy.

For the [ordinary dependency build](results/windows/tuning/seed-hashes.json),
79 of 321 rlibs differed by SHA-256 between the two checkouts. Rustc
reported 73 differing crate hashes. Four of these showed no differing
referenced crate hash (`cargo_util`, `libsqlite3_sys`, `serde_core` and
`thiserror`). The two archives for `serde_core` and `thiserror` contained
checkout-specific paths to generated `private.rs` files. In the
[remapped fixture](results/windows/tuning/seedmap-hashes.json), just 16
rlibs differed by bytes and one by crate hash (`cargo_test_support`).
The [diagnostic](../tools/dependency_hashes.py) compares external hashes
reported by the pinned compiler. This cannot prove that a particular
input caused a downstream change.

These [ordinary](results/windows/tuning/direct256-crates1.jsonl) and
[remapped](results/windows/tuning/direct256-remap1.jsonl) pilots used a
separate producer, one new checkout, six jobs, read-only graph access
and reduced memory settings. Each row is the median of two observed
builds. The direct-read path is the same in both.

| Dependency flags | Wall s | Job CPU s | Compiler CPU s | Peak private resident GiB | Generated | Reoptimized | Restored objects | Shared bitcode files |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Ordinary | 9.60 | 24.83 | 22.96 | 0.91 | 34 | 39 | 183 | 222 |
| Explicit full path maps | 6.89 | 16.91 | 15.06 | 0.74 | 7 | 46 | 203 | 249 |

This is a tracing experiment with different edit values. It changes the
dependency build configuration, including Cargo's artifact names, and
excludes the cost of priming the dependencies and creating the producer.
It cannot establish a warm-build speedup or a semantics-preserving way
to turn on remapping for projects that do not already request it.

```powershell
$trace = 'tools/bench_seeds.py','--root','target/sf-scale','--count','1','--pairs','2','--prime-cache','--lean','--graph-read','read','--cargo-jobs','6','--observe'
python @trace --first-edit 8745 > target/direct256-crates1.jsonl
python @trace --first-edit 8750 --remap-dependencies > target/direct256-remap1.jsonl
python tools/dependency_hashes.py --root target/sf-scale > target/seed-hashes.json
python tools/dependency_hashes.py --root target/sf-scale --remap-dependencies > target/seedmap-hashes.json
```

The metadata diagnostic reads the first two prepared targets. It invokes
`rustc -Zls=root` with `RUSTC_BOOTSTRAP` only in an inspection subprocess.
It never compiles project code or supplies an input to Skyforge. Use a
fresh `target/seedmap` per checkout when changing the list of roots to
avoid mixing configurations in the archive census.

#### Three new histories with the same edits

Each wave started three missing private histories from a fourth donor.
The two six-job series used the same driver and wrapper, edits, order
within pairs, reduced-memory settings, regular linker and four waves
per arm. The mapped series ran first, so configuration order was not
randomized. Detailed LLVM tracing was off. Each resulting binary passed
the edited oracle and all 187 tests outside the timer. Columns are medians
per wave except for the four-wave totals.

| Dependencies | Previous history | Median s | Four waves s | Job CPU s | Compiler CPU s | LINK CPU s | Job CPU total s | Peak private resident GiB | Peak private commit GiB | Writes MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Ordinary](results/windows/tuning/direct256-deps3.jsonl) | Fork | 15.05 | 60.50 | 116.17 | 109.09 | 3.36 | 463.80 | 2.54 | 3.07 | 905 |
| Ordinary | Direct | 13.63 | 54.51 | 115.69 | 109.70 | 3.28 | 463.16 | 2.70 | 3.19 | 455 |
| [Mapped](results/windows/tuning/direct256-remap3.jsonl) | Fork | 11.28 | 45.86 | 76.16 | 69.37 | 3.23 | 304.30 | 1.91 | 2.42 | 892 |
| Mapped | Direct | 9.77 | 39.04 | 76.68 | 70.84 | 3.30 | 306.80 | 2.16 | 2.66 | 441 |

Reading the previous history in place avoided about 451 MiB of logical
writes at either setting. Peak private resident memory rose at both
settings. Nearly all the CPU improvement came from different compiler
inputs. With direct reads, mapping raised physical sharing from 549 to
609 of 768 objects and from 666 to 747 of 768 bitcode files, or from
46.9 to 57.6 MiB of 67.2 MiB total. Each compiler still wrote a full
private checkpoint. The Cargo fixture also has a legitimate per-checkout
input. `cargo_test_support` uses `env!("CARGO_MANIFEST_DIR")` in
`containers.rs`. The actual directory remained in each archive.

A [four-job retest](results/windows/tuning/direct256-remap4jobs.jsonl)
used only the first two edits. Direct reads took 9.97 s, 66.99 CPU s
and 2.10 GiB private resident, compared with 11.61 s, 66.64 CPU s and
1.92 GiB for the fork. The small time difference between four and six
jobs with direct reads does not establish a universal job limit.

These tests set Cargo's encoded rustflags in an isolated fixture. They
exclude dependency preparation, the first producer and test execution.
An experiment that changes absolute paths is unsuitable for validating
a release that should contain the original paths.

```powershell
$three = 'tools/bench_seeds.py','--root','target/sf-scale','--count','3','--prime-cache','--lean','--graph-read','read','--first-edit','8760'
python @three --pairs 4 --cargo-jobs 6 --remap-dependencies > target/direct256-remap3.jsonl
python @three --pairs 4 --cargo-jobs 6 > target/direct256-deps3.jsonl
python @three --pairs 2 --cargo-jobs 4 --remap-dependencies > target/direct256-remap4jobs.jsonl
```

#### What changes with the wrapper's dependency maps?

The [wrapper maps](results/windows/tuning/seed-wrapper-hashes.json)
reproduced the result from encoded flags. Sixteen of 321 rlibs had
different bytes, and one had a different rustc crate hash. These
[ordinary](results/windows/tuning/direct256-wcontrol3.jsonl) and
[mapped](results/windows/tuning/direct256-wrapper3.jsonl) pilot runs
used the same experimental compiler built with `--bitcode --frontend`,
front-end experiments off, two edits per arm and six jobs per checkout.
A separate donor and warm dependencies preceded the three simultaneous
first builds. All edited binaries passed their oracles and 187 tests
after timing.

| Wrapper mapping | History | Wall s | Job CPU s | Compiler CPU s | Peak private resident GiB | Writes MiB | Shared objects | Shared bitcode |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Local only | Fork | 15.56 | 113.03 | 105.83 | 2.53 | 906 | 549 | 0 |
| Local only | Direct | 13.75 | 117.74 | 111.55 | 2.70 | 455 | 549 | 666 |
| Including dependencies | Fork | 11.81 | 76.56 | 69.41 | 1.92 | 892 | 609 | 0 |
| Including dependencies | Direct | 9.93 | 78.77 | 72.38 | 2.17 | 442 | 609 | 747 |

Counts use file identities out of 768 possible files of each type. The
benchmark passes the same roots to the wrapper when priming dependencies
and building each arm. `--wrapper-maps` exercises the path policy of
`share --remap-dependencies` and selects a separate target per root list.
Mapping remains opt-in because absolute source paths can be observable.

```powershell
python tools/build_experiment.py --bitcode --frontend
python @three --pairs 2 --cargo-jobs 6 --wrapper-maps > target/direct256-wrapper3.jsonl
python @three --pairs 2 --cargo-jobs 6 > target/direct256-wcontrol3.jsonl
python tools/dependency_hashes.py --root target/sf-scale --wrapper-roots 4 > target/seed-wrapper-hashes.json
```

#### Borrowing two files with stock rustc

The Windows pilot `SKYFORGE_BORROW_METADATA=1` applies only when
`share` finds a closed donor and no private history. It checks the
x86_64 MSVC rustc 1.100.1 release and commit, a local NTFS volume, a
test executable invocation and the donor's session layout. It holds
[read handles that deny writes](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew)
on `dep-graph.bin` and `query-cache.bin` and creates temporary hardlinks
to those two files. Delete sharing permits ordinary invalidation. Rustc
still decides which previous results to use. Mutable ThinLTO bitcode
stays private. No borrowed metadata name enters a published history.

A failed pin or unexpected file layout results in a private build.
A compiler failure discards the stage. Only a new finalized session
with distinct metadata can become the private history. A killed wrapper
may leave an unreferenced working directory. The store must be local
and trusted, like Cargo's target directory. The wrapper cannot sandbox
build scripts, replace rustc's validation or authenticate another
program claiming the same compiler version. The
[interruption test](../tools/check_borrow.py) checks file identities
while a macro is blocked, attempts writes and renames, overlaps a stale
compilation and a failing one, forces a failed preparation and retries
after killing the wrapper.

Four paired edits per arm on the same Cargo fixture, three new histories,
one warm donor, six jobs each. `Prepare` measures the median across
waves of the median wrapper admission time. Reads and writes are Windows
Job transfer counts, including cached I/O. Each executable passed its
oracle and full library tests outside the timed interval.

| Dependency maps | History | Prepare ms | Wall s | Four waves s | Job CPU s | Compiler CPU s | Link CPU s | Peak private resident GiB | Reads MiB | Writes MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Local only](results/windows/tuning/guard256-stock3.jsonl) | Fork | 318 | 15.02 | 60.46 | 114.44 | 107.70 | 3.19 | 2.67 | 1,202 | 905 |
| Local only | Borrow | 305 | 14.94 | 63.16 | 114.64 | 107.73 | 3.17 | 2.66 | 790 | 493 |
| [Including dependencies](results/windows/tuning/guard256-wrapper3.jsonl) | Fork | 316 | 11.30 | 45.30 | 75.88 | 69.23 | 3.25 | 2.11 | 1,203 | 892 |
| Including dependencies | Borrow | 293 | 11.26 | 44.96 | 75.38 | 69.03 | 3.21 | 2.11 | 790 | 480 |

The two files saved 412 MiB of reads and 412 MiB of writes per wave.
There is little evidence of a latency improvement. The first borrow
with local maps took 18.37 s, including 2.33 s with just 0.17 CPU s
before linking. This outlier stays in the totals. The current wrapper
also pins directory ancestors and creates private bitcode files
exclusively. In the [repeat with those checks](results/windows/tuning/guard256-pinned3.jsonl)
and wrapper maps, preparation rose from 315 to 601 ms but the time from
the first test rustc starting to the first LINK starting fell from
8.55 to 7.45 s. This run changed the bitcode copying API as well as
the directory checks. It does not isolate either change.

| Six jobs per checkout | Wall s | Four waves s | Job CPU s | Compiler CPU s | Link CPU s | Peak private resident GiB | Peak private commit GiB | Writes MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Fork | 11.28 | 45.29 | 75.27 | 68.68 | 3.16 | 2.11 | 3.42 | 892 |
| Borrow | 10.47 | 41.91 | 79.08 | 71.66 | 3.10 | 2.26 | 3.55 | 480 |

The faster arm used more CPU and had a higher peak. Both arms shared
609 of 768 native objects by file identity and zero bitcode files after
publication. Stock rustc supplies no graph-acceptance counter here.
The borrowing option stays off by default.

```powershell
cargo +1.100.1 build --release --locked --target-dir target/guard
$wrapper = 'target/guard/release/cargo-skyforge.exe'
python tools/check_borrow.py --wrapper $wrapper
$stock = 'tools/bench_seeds.py','--root','target/sf-scale','--count','3','--prime-cache','--pairs','4','--cargo-jobs','6','--first-edit','8820','--stock-wrapper',$wrapper
python @stock > target/guard256-stock3.jsonl
python @stock --wrapper-maps > target/guard256-pinned3.jsonl
```

#### Keeping unchanged bitcode without copying it

On audited Windows x64 rustc 1.100.1, setting
`SKYFORGE_BORROW_METADATA=thin` changes the first-use protocol for
eligible optimized test executables on local NTFS. It temporarily
borrows the same two metadata files. It also links each donor bitcode
file into the disposable previous session and lets rustc retain links
to unchanged bitcode. It checks the compiler on **every** use and
keeps these histories in a separate, compiler-specific directory.
Switching this option off or using an unsupported compiler cannot
select that directory. There is an extra `rustc -vV` on eligible
invocations. Ordinary builds and unpinned compilers keep their existing
behavior.

This depends specifically on how the pinned compiler
[sets up separate old and new sessions](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_incremental/src/persist/fs.rs)
and [links previous bitcode](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/back/write.rs#L2255-L2283).
[New codegen](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/back/write.rs#L839-L855)
writes a different file. Other compiler versions may overwrite bitcode
in place. The wrapper verifies that each ThinLTO key has a matching
object and bitcode file, and pins donor objects and borrowed bitcode
against writes during initialization and compilation. It rejects
malformed or incomplete inventories before using them. This does not
detect arbitrary byte corruption. Rustc and a trusted store are still
required. The failure tests now include missing bitcode, empty objects,
broken or duplicate keys, held writers, returning to a previous source
version and switching the option off and on.

With an existing donor, the wrapper copied only `work-products.bin`
and `thin-lto-past-keys.bin`, **36,660 bytes per checkout**. Each
consumer temporarily linked 256 bitcode files. Of the 768 bitcode
files in the three finished sessions, 747 shared file identities with
the original producer. Both arms shared 609 of 768 native objects.
Shared native and bitcode content increased from 20.38 to 57.56 MiB.
These are physical identities measured after publication. They do
not count rustc query hits or imply any particular CPU saving.

The next table uses four paired edits per arm and the wrapper's
dependency maps. Columns are median values per three-checkout wave.
The six-job sequence also measures the next independent edit to each
history, keeping the same private Cargo target and checking that no
wrapper initialization ran on this second edit. The warm test starts
after running the checks on the first executable. Every build includes
the final link and excludes test execution. All executables passed
their worktree-specific oracle and all 187 tests.

| Jobs per checkout | Phase | Previous files | Prepare ms | Wall s | Job CPU s | Compiler CPU s | LINK CPU s | Peak private resident GiB | Private resident GiB·s | Writes MiB |
| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [4](results/windows/tuning/guard256-pin4jobs3.jsonl) | First | Fork | 330 | 11.67 | 66.55 | 59.66 | 3.20 | 2.11 | 12.69 | 892 |
| 4 | First | Metadata only | 611 | 10.86 | 68.95 | 61.52 | 3.33 | 2.23 | 11.82 | 480 |
| [4](results/windows/tuning/guard256-thin4jobs3.jsonl) | First | Fork | 318 | 11.53 | 66.66 | 59.63 | 3.27 | 2.11 | 12.58 | 892 |
| 4 | First | Metadata and bitcode | 229 | 10.39 | 67.28 | 61.01 | 3.17 | 2.22 | 11.59 | 442 |
| [6](results/windows/tuning/guard256-thin-warm3.jsonl) | First | Fork | 300 | 11.20 | 75.17 | 68.59 | 3.13 | 2.11 | 12.27 | 892 |
| 6 | First | Metadata and bitcode | 242 | 10.07 | 77.09 | 70.69 | 3.29 | 2.27 | 11.40 | 442 |
| 6 | Next | Fork | — | 6.07 | 19.56 | 13.97 | 3.20 | 2.07 | 5.85 | 432 |
| 6 | Next | Metadata and bitcode | — | 6.02 | 19.49 | 13.87 | 3.20 | 2.07 | 5.80 | 432 |

Avoiding the copies cut first-build logical writes by 451 MiB per
wave. The first builds finished sooner in all four six-job pairs.
The preparation interval shrank by about 58 ms, explaining only
part of the 1.13 s median wall change. CPU and peak resident memory
**increased** on the first build. The next edit retained all 747
shared bitcode identities and took about the same time, memory and
CPU as the ordinary fork. This option stays off by default. These
are matched comparisons inside Skyforge with warm dependencies.
The unrestricted Cargo comparisons are [separate](scaling.md).

To reproduce the paired experiment, use a prepared Cargo fixture with
at least four worktrees. Build the current wrapper and use the same
`$stock` arguments as above for six jobs. In the first command here
both the first and second edits have their own Job observations.

```powershell
python @stock --wrapper-maps --borrow-bitcode --follow-up > target/guard256-thin-warm3.jsonl
$four = 'tools/bench_seeds.py','--root','target/sf-scale','--count','3','--prime-cache','--pairs','4','--cargo-jobs','4','--first-edit','8820','--stock-wrapper',$wrapper,'--wrapper-maps'
python @four --borrow-bitcode > target/guard256-thin4jobs3.jsonl
python @four > target/guard256-pin4jobs3.jsonl
python tools/bench_seeds.py --summarize target/guard256-thin-warm3.jsonl
```

#### Queuing setup for a shared donor

To spread out the initial memory peaks without sleeping, combine
`SKYFORGE_QUEUE_SEEDS=1` and `SKYFORGE_BORROW_METADATA=thin`. Both are
experimental and off by default. This uses the same eligibility checks,
trusted local NTFS store and compiler pin as the previous experiment.
Dependency remapping is a separate opt-in that can change absolute
paths in the program.

The wrapper asks the existing broker for one slot keyed to the donor
while preparing a candidate. It releases the slot **before** requesting
normal compiler admission. Even a single-slot broker can progress.
Different donors need no common key. If there is no grant, normal
admission still works. A key never authorizes a cache hit. The compiler
and all candidate checks still run. Already-private builds skip the queue.
With tracing on, `seed_queue_us` measures waiting for the setup grant
and `seed_prepare_us` measures the work that follows. `admission_us`
covers the subsequent request for compiler capacity.

Three simultaneous checkouts, stock rustc 1.100.1, one separate donor
and four paired edits per job limit. Both paths used the same warm
dependencies and wrapper path mappings. These are per-wave medians
except for the sum of the four wall times. The peak and integral are
sampled private resident memory for the build processes. Tests ran
outside the timing window.

| Jobs per Cargo | Build | Wall s | Sum s | Job CPU s | Compiler CPU s | Peak GiB | GiB·s | Logical writes MiB |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| [4](results/windows/tuning/guard256-queue4jobs3.jsonl) | Copy | 11.84 | 47.57 | 68.60 | 61.59 | 2.11 | 12.96 | 892 |
| 4 | Queue and borrow | 10.73 | 43.21 | 68.20 | 61.75 | 2.08 | 11.93 | 442 |
| [6](results/windows/tuning/guard256-queue-warm3.jsonl) | Copy | 11.43 | 45.77 | 76.83 | 70.15 | 2.11 | 12.52 | 892 |
| 6 | Queue and borrow | 10.27 | 41.05 | 76.06 | 69.89 | 2.09 | 11.56 | 442 |
| 6 | Next private edit after copy | 6.06 | 24.25 | 19.44 | 13.87 | 2.07 | 5.83 | 432 |
| 6 | Next private edit after borrow | 6.10 | 24.40 | 20.08 | 14.28 | 2.07 | 5.86 | 432 |

With six jobs, waiting for setup took a median 268 ms and preparation
itself took 185 ms. The three test compilers started 367–379 ms apart
from first to last. In the copy arm the spread was at most 10 ms. The
earlier unqueued borrow reached 2.27 GiB and finished in 10.07 s in a
separate run. A lower observed peak can come at a latency cost. The
current pairs compare **both** queueing and borrowing against copying.
They do not isolate the effect of queueing alone.

All eight queued first builds kept 747 of 768 bitcode identities and
609 of 768 native object identities. A subsequent edit in each of the
six-job pairs took no setup grants. There was no warm speedup. The
small CPU differences varied by configuration. The clear improvement
here is the reduction in transferred bytes on the first build.

Use the same prepared fixture, wrapper, `$four` and `$stock` arguments.

```powershell
python @four --borrow-bitcode --queue-seeds > target/guard256-queue4jobs3.jsonl
python @stock --wrapper-maps --borrow-bitcode --queue-seeds --follow-up > target/guard256-queue-warm3.jsonl
python tools/bench_seeds.py --summarize target/guard256-queue-warm3.jsonl
```

#### Accounting for duplicate dependency files

Run this read-only check on an idle, prepared Cargo scaling fixture.
It streams SHA-256 over the matched dependencies after the timed builds.
It refuses inconsistent layouts, redirected files and observed changes
in identity, length or modification time while reading. Cargo files can
change in place, so a digest match from this report never authorizes
a link, substitution or cache hit.

```powershell
python tools/dependency_hashes.py --root target/sf-scale --content cargo --count 10
python tools/dependency_hashes.py --root target/sf-scale --content session --count 10
```

[Ordinary Cargo](results/windows/tuning/outputs256-cargo10.json) and
[Skyforge](results/windows/tuning/outputs256-session10.json) each had
321 dependency archives and 321 separate metadata files per checkout.
All 6,420 paths had distinct file identities. In every checkout 242
archives and 248 metadata files matched their counterparts by length
and digest. Out of 5.32 GiB per mode, **3.23 GiB** was repeated content
on distinct files. This counts file lengths. Allocation, filesystem
deduplication, physical I/O and CPU savings are separate questions.
Hardlinking writable Cargo outputs could propagate a later write to
another checkout. The audit leaves every file in place.

The same streaming hash validates the executable after each wave and
checks the donor before and after use. A [local check](results/windows/tuning/dependency-stream.json)
on a 106,351,317-byte previous dependency graph compared
`hashlib.sha256(path.read_bytes()).hexdigest()` with
`hashlib.file_digest(stream, "sha256").hexdigest()`. After warming the
file once, three blocks each ran buffer, stream, stream, buffer.
All digests agreed. Median peak traced Python allocation fell from
101.43 MiB to 266 KiB and median elapsed time from 80.74 to 65.29 ms.
The probe calls `gc.collect()` before each hash and uses a fresh
`tracemalloc.start()` and `tracemalloc.get_traced_memory()` around
each operation. This affects benchmark overhead outside compilation.

#### Rejecting damaged snapshots before borrowing

A local probe changed just the first bytes of `query-cache.bin` while
keeping its graph. Stock Windows rustc 1.100.1 exited 101 while promoting a
green query. Rustc's [cache loader](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_incremental/src/persist/load.rs)
can construct an empty query index while preserving the previous graph.

After the timings above, both borrowing modes gained bounded reads of
the three serialized files before use and publication. Check the compiler
header, end marker and the location, tag and encoded size of the
[query footer](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_middle/src/query/on_disk_cache.rs#L154-L167).
Before allocating the graph, check that its node and edge counts fit
the serialized bytes and that its index capacity fits the pinned
[chunk allocator](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_middle/src/dep_graph/serialized.rs).
`tools/check_borrow.py` exercises damaged offsets, tags, versions, graph
dimensions, end markers and incomplete sets. A rejected donor stays
untouched. This
guard is for first-use borrowing. It cannot fix stock rustc's handling of
its own private cache. The checks do not authenticate contents or detect
arbitrary corruption inside a correctly framed file. Use trusted stores.

### Opening the previous graph without a private copy

Rust's pinned Windows file mapping for incremental state reserves private
memory for the previous graph. The experimental reader uses a transient
read-only view of a guarded local NTFS file. It checks the directory,
resolved file path and sharing mode. Failure to get that view uses the
original reader. Both paths run the same header checks and decoder.
The view and handles drop after decoding.

A [three-worktree check](results/windows/tuning/mapping256-verify3.jsonl)
compared the bytes of both mappings for nine loads, including the opening
wave. All nine graphs decoded. A separate test exercised writer conflicts
and invalidation. I then ran the controls in the first and last positions
and the read-only path in the middle on ten worktrees, six function edits
per series. All 240 edited graphs decoded. None of the 120 read-only
requests fell back. Each compiler read a graph of about 101.43 MiB.

| Reader | Change in private commit on open (MiB) | Decode (ms) | Edit (s) | Six edits (s) | Job CPU (s) | rustc CPU (s) | Private resident peak (GiB) | Job commit high (GiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Control 1](results/windows/tuning/mapping256-control10.jsonl) | 101.63 | 118 | 6.28 | 39.34 | 388.41 | 336.66 | 5.43 | 7.50 |
| [Read 1](results/windows/tuning/mapping256-read10.jsonl) | 0.20 | 126 | 6.39 | 48.71 | 388.36 | 335.69 | 5.41 | 7.55 |
| [Read 2](results/windows/tuning/mapping256-read-b10.jsonl) | 0.20 | 121 | 6.39 | 39.62 | 384.02 | 336.08 | 5.40 | 7.51 |
| [Control 2](results/windows/tuning/mapping256-control-b10.jsonl) | 101.63 | 115 | 6.42 | 39.77 | 385.55 | 336.31 | 5.42 | 7.49 |

Commit change and decoder time are per-compiler medians. The change is
sampled immediately around opening and checking the header. Decode time
includes faults on first access. Edit and private resident peak are wave
medians. CPU is summed over the six edits and the Job commit high covers
the whole series. The transient commitment dropped by about 101 MiB per
compiler. The build peaks later. There is no clear improvement in peak
memory or latency.

Edit six in the first read-only series took 16.81 s against 7.93 s in
the repeat. Both wrote 1,436 MiB of logical Job transfers and used about
81 CPU seconds. All ten compilers were still alive before linking, with
little CPU activity for several seconds. The host then recorded about
1,314 MiB of writes in under one second. These host counters include
other processes and delayed writes. The trace cannot attribute the wait
to a particular disk operation.

Use `$inputs` and `$retain` from the copy and Cargo comparisons.

```powershell
python @inputs @retain --count 3 --rounds 2 --first-edit 8610 --graph-read verify
python @inputs @retain --count 10 --first-edit 8613 --graph-read control
python @inputs @retain --count 10 --first-edit 8620 --graph-read read
python @inputs @retain --count 10 --first-edit 8627 --graph-read read
python @inputs @retain --count 10 --first-edit 8634 --graph-read control
```

### Keeping the query cache read-only through compilation

The previous dependency graph is decoded immediately. The
[query index](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_middle/src/query/on_disk_cache.rs#L154-L202)
keeps its mapping for later lookups. The experimental Windows driver
can open that file read-only, allowing other readers and unlinking
while denying writers. The pinned implementation of
[memmap2](https://github.com/RazrFalcon/memmap2-rs/blob/v0.2.3/src/windows.rs)
keeps a duplicate of the file handle through unmapping. An isolated
[build host](../patches/rustc/view_host.rs) checks the single-field
rustc wrapper and compiles its own fixed adapter with the original
constructor. The host never processes project code. The ordinary
wrapper does not use the adapter.

The isolated driver now treats the graph and the query index as a
pair. A missing file, incompatible header, rejected guard or unreadable
index discards that pair for the current build. It cannot make an
internally corrupt disk cache safe. The stock compiler probe above
exited 101 on a bad header and the patched driver passed. A
[single checkout](results/windows/tuning/queries256-verify1.jsonl)
and [three concurrent checkouts](results/windows/tuning/queries256-multi3.jsonl)
compared mapped bytes with the original reader. All five edited indexes
loaded and matched.

Ten worktrees ran six localized edits twice for each setting. Each row
pools twelve waves with all pauses included. The 35.15 MiB files loaded
in all 240 edited processes. The read-only arm had zero fallbacks.
Loading the index does not count how many individual queries were reused.

| Query reader | Private commit increase at open, MiB | Index ms | Median edit s | Total wall s | Job CPU s | Compiler CPU s | Peak private commit GiB | Peak private resident GiB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| [Control](results/windows/tuning/queries256-base10.jsonl) and [repeat](results/windows/tuning/queries256-close10.jsonl) | 35.23 | 11.18 | 6.33 | 78.41 | 765.25 | 665.45 | 7.16 | 5.45 |
| [Read](results/windows/tuning/queries256-read10.jsonl) and [repeat](results/windows/tuning/queries256-repeat10.jsonl) | 0.07 | 10.74 | 6.24 | 80.68 | 749.08 | 651.75 | 6.81 | 5.45 |

Open and index measurements are per-compiler medians. The last two
columns are median sampled peaks across dirty waves. Private commit
is a reservation. The measured private working set barely moved.
The full Job commit high including setup was 7.49–7.55 GiB for
controls and 7.44–7.47 GiB for reads. The first edit of the second
read arm took 9.19 s, including a gap before the first external
linker started at 7.71 s. The total time rose despite the lower
median. The additional footer checks above were added after timing.

Use `$bench` and `$wide` from the front-end experiments. These timings
used the isolated bitcode build without `--frontend`.

```powershell
python tools/build_experiment.py --bitcode --query-view
python tools/check_experiment.py --bitcode --query-view
python @bench --batch-driver --input-waits --count 1 --rounds 2 --first-edit 9032 --graph-read verify --query-view verify
python @bench --batch-driver --input-waits --count 3 --rounds 1 --first-edit 9035 --query-view verify
python @bench @wide --first-edit 9037 --query-view control
python @bench @wide --first-edit 9044 --query-view read
python @bench @wide --first-edit 9051 --query-view read
python @bench @wide --first-edit 9058 --query-view control
```

### Keeping validated names on full saves

On Windows, even the [retained linker](#keeping-linker-inputs-across-commands)
still creates a second set of hard links whenever rustc publishes a
complete incremental cache. The isolated compiler can now rotate one
[directory of retired inputs](../patches/rustc/recycle.rs) from the
same private history. It takes it only during ordinary garbage collection
under rustc's exclusive lock, after a successful publication. An exclusive
create with delete-on-close claims the scratch directory without waiting.

Rustc and LLVM still choose what to reuse. For each selection, keep a
name only if open handles identify the same NTFS file in the previous
checkpoint and scratch directory. Hold both against changes. All compiler
writes go to an empty working directory. After code generation, unlink
obsolete scratch names, move in the fresh files and put the assembled
directory back under rustc's working lock. Never overwrite a stale link.
If the reservation or file identity check fails, use the ordinary path.
A failed merge can restore the omissions before moving files. An incomplete
merge blocks publication. The benchmark rejects any discarded save.

The [one](results/windows/tuning/sysret-verify1.jsonl) and
[three](results/windows/tuning/sysret-verify3.jsonl) checkout pilots
also compared the read-only [sysroot metadata](../patches/rustc/sysroot_view.rs)
to the stock mapping on the same handle. All 3,150 edited opens matched.
This path covers standalone target-library `.rmeta` files on local NTFS.
The compiler still performs candidate lookup, version checks and decoding.
Each process opened 210 files totaling 422.68 MiB on this installation
with `rustc-dev`. Files opened over time do not all remain live.

Each row below covers two series of six distinct function edits on
ten simultaneous warm Cargo worktrees. Run the four combinations in
opposite orders. Each series uses a complete save on edits three and
six. Deferred, full and all edit columns show median wall time.
Totals include all twelve edits, excluding opening and unchanged waves.
Memory is the median sampled peak across edited waves.

| Windows MSVC | Deferred s | Full s | All edits s | Total s | Job CPU s | Compiler CPU s | Private commit GiB | Private resident GiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Original](results/windows/tuning/sysret-base-a10.jsonl) and [repeat](results/windows/tuning/sysret-base-b10.jsonl) | 6.484 | 8.057 | 6.572 | 84.26 | 828.84 | 722.69 | 6.75 | 5.39 |
| [Sysroot view](results/windows/tuning/sysret-map-a10.jsonl) and [repeat](results/windows/tuning/sysret-map-b10.jsonl) | 6.526 | 8.007 | 6.613 | 84.40 | 832.31 | 726.86 | 5.86 | 5.37 |
| [Input rotation](results/windows/tuning/sysret-keep-a10.jsonl) and [repeat](results/windows/tuning/sysret-keep-b10.jsonl) | 6.554 | 6.935 | 6.613 | 80.59 | 791.81 | 685.09 | 6.72 | 5.36 |
| [Both](results/windows/tuning/sysret-both-a10.jsonl) and [repeat](results/windows/tuning/sysret-both-b10.jsonl) | 6.524 | 6.955 | 6.548 | 87.86 | 779.31 | 675.58 | 5.86 | 5.36 |

- Mapping sysroot metadata cut median peak private commitment by about
  0.9 GiB. Private resident memory was nearly flat. Per compiler the
  median cumulative time opening those files rose from 23 to 59 ms.
- With the same sysroot reader, rotation reduced the median span of
  native input preparation on full saves from 887 to 177 ms. Each of
  the 80 compiler saves using rotation kept 255 bitcode files and 254
  native objects, moved six new files and published successfully.
  Each retained name avoids a link operation. Ordinary materialization
  was already using hard links, so this is not a byte-copy count.
- With both changes, four full waves used 277.89 Job CPU seconds
  including 76.89 kernel seconds, down from 328.28 and 118.42 with the
  sysroot reader alone. All four took 35.62 s versus 32.13 s. On
  [edit three of the repeat](results/windows/tuning/sysret-both-b10.jsonl)
  the ten compilers all reached `tcx.finish()` and graph finalization
  before a 5.54 s interval with only 0.30 Job CPU seconds. No linker
  was running. The 14.87 s wave remains in the totals. These measurements
  do not identify the cause of the stall.

A restart may have no scratch directory. Seven of ten opening compilers
in the first combined series used ordinary saves. The test in
[check_recycle.py](../tools/check_recycle.py) also exercises conflicts,
an incomplete merge, failed compilation, stale hard links with matching
names, lengths and timestamps, and interchange with stock rustc.

Use the `$bench` array from [the front-end trial](#removing-copies-inside-rustcs-front-end).
Set the save interval to three for this comparison.

```powershell
python tools/build_experiment.py --bitcode --query-view --sysroot-view --recycle-inputs
python tools/check_experiment.py --bitcode --query-view --sysroot-view --recycle-inputs
$save = $bench -replace '^6$', '3'
$extra = '--batch-driver','--input-waits','--graph-read','read','--query-view','read'
python @save @extra --count 1 --rounds 6 --first-edit 9108 --sysroot-view verify --recycle-inputs
python @save @extra --count 3 --rounds 3 --first-edit 9115 --sysroot-view verify --recycle-inputs
$ten = '--count','10','--rounds','6'
python @save @extra @ten --first-edit 9119 --sysroot-view control
python @save @extra @ten --first-edit 9126 --sysroot-view read
python @save @extra @ten --first-edit 9133 --sysroot-view read --recycle-inputs
python @save @extra @ten --first-edit 9140 --sysroot-view control --recycle-inputs
python @save @extra @ten --first-edit 9147 --sysroot-view control --recycle-inputs
python @save @extra @ten --first-edit 9154 --sysroot-view read --recycle-inputs
python @save @extra @ten --first-edit 9161 --sysroot-view read
python @save @extra @ten --first-edit 9168 --sysroot-view control
```

### Keeping linker inputs on longer paths

The driver can fall back to ordinary temporary names when the full
object name would reach the Windows path limit. For digest mode, hash
the entire original filename into a compact spelling. This includes
the full content digest, crate and codegen unit. Use a separate suffix
for the compact form and check space for symbols, assembly, staging
and the retained object directory before reserving any paths. Count
UTF-16 code units, including both halves of a surrogate pair. The
journal keeps its own path rules.

Run `python tools/build_experiment.py --development` and
`python tools/check_experiment.py --development` followed by
`python tools/bench_paths.py`. The [boundary run](results/windows/tuning/pathedge3.jsonl)
used three simultaneous `rustc --test -O -Ccodegen-units=128` processes.
Each compiled 128 synthetic modules. Prime each length and rotate through
all six permutations of the lengths for the next six edits. Check every
binary after timing. Times and sizes below are medians across edited
waves except the two totals and the retained object counts.

| Directory UTF-16 units | Wall s | Total wall s | Total Job CPU s | Private resident MiB | Job writes MiB | Objects retained |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 144 | 0.324 | 2.049 | 5.70 | 80.05 | 4.97 | 2,268 |
| 175 | 0.318 | 2.064 | 6.23 | 79.56 | 5.01 | 2,268 |
| 176 | 0.622 | 3.755 | 11.91 | 135.32 | 14.80 | 0 |

The first two lengths kept 126 objects per compiler and completed
a full save on every third edit. The third length forced a full save
every time. This compares the two sides of the boundary in one build.
It does not measure a before-and-after change for Cargo. A longer
crate stem can hit the fallback earlier.

### Checking the parent path once per metadata directory

Each sysroot file still needs its own open handle, path and NTFS
checks. Keep a checked directory handle alive across opens in the
same metadata store. Also use the file information already obtained
in the final linker guard to check the read-only flag. This removes
a second path lookup per retained object.

The ten-checkout Cargo output directory was already eligible for
digest names. Use `$save` and `$extra` above with
`--count 10 --rounds 3 --sysroot-view read --recycle-inputs --disk-profile`.
Run `--first-edit` 9262 with the previous driver, 9266 and 9270 with
the revised one and 9274 with the previous one. Each side opened
12,600 sysroot files. Cumulative elapsed time for 210 opens per
compiler fell from a median 57.98 to 47.51 ms.

| Six edits | Wall median s | Wall total s | Job CPU s | Compiler CPU s | Median private resident GiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Original](results/windows/tuning/guard-base-a10.jsonl) and [repeat](results/windows/tuning/guard-base-b10.jsonl) | 6.627 | 39.859 | 389.83 | 335.19 | 5.418 |
| [Reuse](results/windows/tuning/guard-reuse-a10.jsonl) and [repeat](results/windows/tuning/guard-reuse-b10.jsonl) | 6.513 | 46.488 | 390.59 | 334.47 | 5.392 |

The shorter opens do not establish a total speedup. The last
edit in the second revised run took 13.797 s. From 5.90 to 12.46 s
the entire Job consumed only 0.297 CPU seconds. The largest sampled
average disk write latency was 412 ms. The table includes the stall.

### Reconnecting identical objects after a rebuild

An old retained linker input and the native object selected by LLVM can
have the same bytes but different NTFS file IDs. Each edit hashes both.
On these ten Cargo targets, this happened for 253 objects per checkout
on the first three and 33 each on the other seven. A new target with
no detached files has no work to recover.

The optional `--unify-objects` experiment can use a detached file for a
new checkpoint link. It requires a full save with a retired directory
reservation, a compiler-selected native object, an independently
verified content digest and a single-link pool file. Reopen without
delete sharing, check both file IDs and compare all bytes using bounded
buffers. Create only a vacant working name. Check the resulting file
identity, length and link count again. Failure before link creation
uses ordinary staging. A failed postcondition stops the build. The
[interchange checks](../tools/check_recycle.py) cover different timestamps,
same-length corruption, extra aliases, interrupted publication and a
subsequent stock compiler. Use trusted private local NTFS targets.

On the [deterministic fixture](results/windows/tuning/detached3.jsonl)
each of three compilers had 125 detached objects. The runners alternated
order on twelve edits per arm. The third edit linked all 375 files. The
sixth edit had to replace the older names in the other directory.
Total wall time increased from 3.28 to 3.65 s and Job CPU from 9.86 to
11.42 s. After both saves, the final six edits took 1.59 and 1.60 s.
Exclusive allocation across the pool and retired files fell from
1,524 to 24 KiB. Every test executable passed its value check.

For Cargo, use the same ten warm worktrees in sequence. Each series
has an opening edit and six measured edits with complete saves on
edits three and six. The table totals the six edits and keeps the
opening wave separate. Memory is the median peak private resident
working set. Exclusive allocation counts a file once only if *all*
of its links belong to the pool and retired files together.

| Series | Opening s | Six edits s | Job CPU s | Compiler CPU s | Private GiB | Native MiB hashed | Exclusive MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Before](results/windows/tuning/unify-a10.jsonl) | 13.38 | 39.42 | 385.80 | 334.36 | 5.40 | 837.96 | [60.88](results/windows/tuning/unify-a10-storage.jsonl) |
| [Rejoin](results/windows/tuning/unify-link10.jsonl) | 11.34 | 40.25 | 394.88 | 342.22 | 5.39 | 575.44 | [15.11](results/windows/tuning/unify-link10-storage.jsonl) |
| [Disabled again](results/windows/tuning/unify-after10.jsonl) | 11.01 | 39.35 | 386.47 | 335.98 | 5.38 | 575.44 | [15.11](results/windows/tuning/unify-after10-storage.jsonl) |

The middle series reconnected 990 files during opening. Their 43.76
MiB of contents were read from each side for the extra byte comparison.
The new links removed 5,940 second hashes over six edits, but also
required 990 extra link operations on opening and on the next full
save. The counters measure verified operations. The runner independently
rejects discarded saves. All 180 edited binaries passed their value
checks and all 30 final test programs passed 187 tests. The storage
reduction persisted. There is no clear speed benefit, so this stays
off in the development preset.

Use `--development` for the builder and checks. The small fixture
forces the duplicate condition in a temporary directory. The Cargo
study uses whatever detached objects already exist on the prepared
targets. Use `$save` and `$extra` from the [rotation study](#keeping-validated-names-on-full-saves).

```powershell
python tools/bench_paths.py --detached
$ten = '--count','10','--rounds','6','--sysroot-view','read','--recycle-inputs','--disk-profile'
$space = 'tools/scaling.py','storage','--root','target/sf-scale','--count','10','--modes','session','--checkpoints'
python @save @extra @ten --first-edit 9330
python @space
python @save @extra @ten --first-edit 9337 --unify-objects
python @space
python @save @extra @ten --first-edit 9344
python @space
```

### Repeated lookups of foreign definitions

During incremental decoding rustc can resolve the same external
definition many times. The [probe](../patches/rustc/lookups.rs)
keeps at most 2,048 successful results in the current crate store.
The slot index is a hint. Require a match on both the supplied
stable crate identity and the complete definition path hash. On
a collision or missing definition use rustc. No entry survives
the compiler invocation.

When decoding an upstream source position, rustc can also request
all the dependency's files again. Publish a per-crate completion bit
only after the ordinary import loop finishes. Races may repeat the
loop. Verification checks that every source slot is present, reruns
the original loop, and compares every proposed definition hit with
the unmodified lookup. These hooks are limited to incremental test
compilers in a separate build.

In the [verification run](results/windows/tuning/lookup-verify3.jsonl),
six edited compilations made 1,727,804 external lookups. All 814,566
candidate hits agreed with rustc. Of 2,382 source import calls, 1,980
repeated completed work covering 374,760 of 385,710 logical file
entries. These counts measure repeated table visits. They do not
measure how many file contents were read or copied.

Use the [rotation trial](#keeping-validated-names-on-full-saves)
variables with the same six edits and two complete saves in each
ten-way series. The [focused test](../tools/check_lookups.py)
also swaps two dependencies with the same name, reorders definitions,
changes crate aliases, removes and restores an upstream function and
switches back to stock rustc.

Ten worktrees, six edits per run, both orders. Wall and CPU totals
exclude opening and unchanged commands. Memory is the median sampled
wave peak in GiB. The comparison uses the same experimental binary.
The baseline leaves `--lookups` unset.

| Twelve edits | Wall median s | Wall total s | Job CPU s | Compiler CPU s | Private resident | Private commit |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Disabled](results/windows/tuning/lookup-base-a10.jsonl) and [repeat](results/windows/tuning/lookup-base-b10.jsonl) | 6.463 | 79.193 | 776.03 | 669.28 | 5.361 | 5.860 |
| [Reuse](results/windows/tuning/lookup-reuse-a10.jsonl) and [repeat](results/windows/tuning/lookup-reuse-b10.jsonl) | 6.517 | 79.302 | 772.38 | 667.09 | 5.358 | 5.855 |

17,460,529 of 40,674,441 lookups hit and 7,496,280 of 7,715,280 source
entries were skipped. Total compiler CPU fell by 0.33%. Elapsed time
was effectively unchanged. A separate [six-edit control counting requests](results/windows/tuning/lookup-control10.jsonl)
without storing results took 39.35 seconds and 387.89 Job CPU seconds.
This is close to half the twelve-edit baseline. It covers call counters
only and cannot isolate the cost of tracking individual hits. The normal development
build excludes these hooks.

```powershell
python tools/build_experiment.py --development --lookups
python tools/check_lookups.py
$paths = '--sysroot-view','read','--recycle-inputs','--disk-profile'
python @save @extra @paths --count 3 --rounds 2 --first-edit 9351 --lookups verify
$ten = '--count','10','--rounds','6'
python @save @extra @paths @ten --first-edit 9354
python @save @extra @paths @ten --first-edit 9361 --lookups reuse
python @save @extra @paths @ten --first-edit 9368 --lookups reuse
python @save @extra @paths @ten --first-edit 9375
python @save @extra @paths @ten --first-edit 9382 --lookups control
```

### Time spent parsing external modules

The optional [module profiler](../patches/rustc/modules.rs) measures
scanner and parser work for out-of-line modules on the expansion
thread. Timing begins after source loading and ends when the parser
returns. The denominator starts after parsing the crate root and includes
expansion, lowering and analysis. The cycle share uses only the calling
thread. Cycles on this hybrid CPU do not convert directly to seconds.

| Warm checkouts | Compiles | Scan ms | Parse ms | Through analysis ms | Combined time share | Combined cycle share |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [1](results/windows/tuning/modtrace1.jsonl) | 3 | 37 | 60 | 2,063 | 4.69% | 4.76% |
| [3](results/windows/tuning/modtrace3.jsonl) | 9 | 43 | 70 | 2,525 | 4.28% | 4.33% |
| [10](results/windows/tuning/modtrace10.jsonl) and [repeat](results/windows/tuning/modtrace-b10.jsonl) | 60 | 88 | 125 | 4,201 | 5.09% | 5.21% |

These are per-compiler medians over edits, including medians of each
compiler's own ratios. The compiler saw 217 files and 3,702,079 source
bytes on a typical edit. Removing even these entire intervals would
leave most of the front end to run. All parsing and diagnostic paths
remain active. At ten checkouts the six waves took 41.51 s with
profiling versus 41.86 s in [control one](results/windows/tuning/modbase10.jsonl)
and [control two](results/windows/tuning/modbase-b10.jsonl) combined.
Both used the same build. Keep the profiler off for speed trials.

Use `$save` and `$extra` from the preceding experiment.

```powershell
python tools/build_experiment.py --bitcode --query-view --sysroot-view --recycle-inputs --frontend
$mods = '--sysroot-view','read','--recycle-inputs','--rounds','3'
python @save @extra @mods --count 1 --first-edit 9175 --module-profile
python @save @extra @mods --count 3 --first-edit 9179 --module-profile
python @save @extra @mods --count 10 --first-edit 9183
python @save @extra @mods --count 10 --first-edit 9187 --module-profile
python @save @extra @mods --count 10 --first-edit 9191 --module-profile
python @save @extra @mods --count 10 --first-edit 9195
```

### Skipping two syntax walks

An optional lowering experiment avoids searching an item for nested
owners if no other resolver owner descends from its local definition.
The indexer still inserts that item. It checks all resolver owners
against the index and replays the deferred walks whenever one is
missing. The second switch avoids a search for closure and coroutine
initializers when the downstream lowering code has no move expressions
to process. The [implementation](../patches/rustc/leaf.rs) keeps no
syntax tree between requests.

The [single](results/windows/tuning/walkverify1.jsonl) and
[three-way](results/windows/tuning/walkverify3.jsonl) verification
runs replayed 12,238 predicted leaf walks out of 15,873 item visits per
compiler. They found no missed owners. All 3,266 closure scans reached
an empty occurrence set. In the three-way run indexing including
verification took a median 19.22 ms, versus 9.91 ms with
[pruning](results/windows/tuning/walkreuse3.jsonl). The closure scans
together took just 0.87 ms in the verification run. Tests include
nested items in macros, closures and associated items, changed includes,
explicit move expressions and diagnostics compared with stock rustc.

| Ten worktrees | Median edit s | Total wall s | Job CPU s | Compiler CPU s | Peak private resident GiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Control](results/windows/tuning/walk-base-a10.jsonl) and [repeat](results/windows/tuning/walk-base-b10.jsonl) | 6.78 | 40.70 | 399.56 | 342.91 | 5.34 |
| [Both](results/windows/tuning/walk-reuse-a10.jsonl) and [repeat](results/windows/tuning/walk-reuse-b10.jsonl) | 6.60 | 39.88 | 391.09 | 335.45 | 5.37 |

Each row covers six edited waves including two complete saves. The
enabled index took a median 13.15 ms. Other phases varied too. The
small difference in whole-build time cannot all be attributed to
skipping syntax walks. This trial used the smaller compiler build
without the extra parser experiments. Use `$save` and `$extra` as above.

```powershell
$walks = '--bitcode','--query-view','--sysroot-view','--recycle-inputs','--walks'
python tools/build_experiment.py @walks
python tools/check_experiment.py @walks
$trial = '--sysroot-view','read','--recycle-inputs'
python @save @extra @trial --count 1 --rounds 2 --first-edit 9237 --leaf-index verify --move-scan verify
python @save @extra @trial --count 3 --rounds 2 --first-edit 9240 --leaf-index verify --move-scan verify
python @save @extra @trial --count 3 --rounds 2 --first-edit 9243 --leaf-index reuse --move-scan reuse
python @save @extra @trial --count 10 --rounds 3 --first-edit 9246
python @save @extra @trial --count 10 --rounds 3 --first-edit 9250 --leaf-index reuse --move-scan reuse
python @save @extra @trial --count 10 --rounds 3 --first-edit 9254 --leaf-index reuse --move-scan reuse
python @save @extra @trial --count 10 --rounds 3 --first-edit 9258
```

### Updating only the changed portions of a checkpoint

On a complete checkpoint the Windows experiment can claim one retired
dependency graph after rustc has finished with its session. It still
serializes the entire new graph. It checks for a private local file,
compares in 4 MiB read-only windows and groups changes on 4 KiB pages.
It retains at most 64 KiB of changed bytes and 32 ranges before falling
back to a buffered comparison. Each view drops before any file write.
Missing, busy and shared scratch files use the stock writer. This adds
up to one graph of disk storage per participating incremental unit.

A [three-worktree verification](results/windows/tuning/windows256-verify3.jsonl)
compared the complete bytes with the stock stream. All three edited
checkpoints matched, with 66,102 bytes written per graph. Tests cover
oversize and truncated files, dense changes, competing readers and
multiple hardlinks. A separate switch shortens only the first interval
by a session-specific offset so later saves can fall on different edits.

| Ten warm checkouts | Median edit (s) | Longest (s) | Six edits (s) | Job CPU (s) | rustc CPU (s) | Peak private resident (GiB) | Job reads (MiB) | Host writes (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Control 1](results/windows/tuning/windows256-base10.jsonl) | 6.37 | 7.79 | 40.08 | 389.42 | 338.23 | 5.38 | 2,864 | 1,537 |
| [Buffered](results/windows/tuning/windows256-stream10.jsonl) | 6.44 | 7.83 | 39.85 | 390.62 | 337.84 | 5.41 | 3,879 | 988 |
| [Windowed](results/windows/tuning/windows256-window10.jsonl) | 6.35 | 7.76 | 39.37 | 386.47 | 334.91 | 5.41 | 2,865 | 444 |
| [Staggered](results/windows/tuning/windows256-spread10.jsonl) | 6.63 | 7.10 | 39.96 | 385.25 | 330.70 | 5.40 | 2,866 | 1,656 |
| [Control 2](results/windows/tuning/windows256-base-b10.jsonl) | 6.28 | 7.93 | 39.41 | 385.09 | 335.53 | 5.39 | 2,866 | 1,547 |

Only edited waves are included. CPU and I/O are totals. Memory is the
median peak across waves. Host writes come from machine-wide counters
and may include unrelated activity and delayed writes. Job transfers
count the null-device stream too and can miss mapped reads. The host
and Job counts cannot isolate bytes written to the SSD.

Both comparisons claimed ten graphs of 1,014.26 MiB total on edit six.
The buffered writer submitted 6.60 MiB to those files. The windowed
writer submitted 0.69 MiB and needed no buffered fallback across 260
views. The query cache, object index, LLVM output and links still ran.
The staggered saves fell 3, 2, 2, 0, 2 and 1 per wave. The longest
wave was shorter but the median was higher. One series cannot establish
a tail latency improvement. Neither policy changes default behavior.

Using the same `$inputs` and `$retain` arrays as above, save stdout from
each command to a different JSONL file.

```powershell
python @inputs @retain --count 3 --first-edit 8690 --graph-delta verify --spread-checkpoints
python @inputs @retain --count 10 --first-edit 8700
python @inputs @retain --count 10 --first-edit 8707 --graph-delta stream
python @inputs @retain --count 10 --first-edit 8714 --graph-delta window
python @inputs @retain --count 10 --first-edit 8721 --spread-checkpoints
python @inputs @retain --count 10 --first-edit 8728
```

### Saving every edit without recreating unchanged files

For this Windows experiment `--checkpoint-interval 1` requires a complete
publication on every successful eligible edit. It never uses a deferral
counter. Each row combines **eight** such waves at ten worktrees under the
same experimental compiler and incremental MSVC link settings. The
controls surround the two changes in reverse order. Peak columns are
medians of the measured per-wave peaks. Private working set over time
is the median integral per wave. Wall and CPU totals include every
edited wave and exclude opening, unchanged and verification requests.

| Strategy | Median s | Total s | Job CPU s | Compiler CPU s | Peak private resident GiB | Peak private commit GiB | Private resident GiB·s | Host writes MiB total |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Full saves](results/windows/tuning/saveall-base-a10.jsonl) and [repeat](results/windows/tuning/saveall-base-b10.jsonl) | 8.43 | 67.26 | 681.94 | 607.66 | 5.77 | 6.47 | 26.27 | 11,739 |
| [Rotate inputs](results/windows/tuning/saveall-keep-a10.jsonl) and [repeat](results/windows/tuning/saveall-keep-b10.jsonl) | 7.40 | 59.29 | 588.53 | 512.38 | 5.83 | 6.51 | 23.47 | 11,515 |
| [Rotate and update pages](results/windows/tuning/saveall-write-a10.jsonl) and [repeat](results/windows/tuning/saveall-write-b10.jsonl) | 7.20 | 57.46 | 588.59 | 511.63 | 5.87 | 6.55 | 22.89 | 1,406 |

Rotation saved 93.4 Job CPU seconds and reduced median native input
preparation from 889 to 154 ms. Job kernel CPU fell from 254 to 173
seconds. Median peak private resident memory rose by about 56 MiB.
Updating graph pages reduced writes considerably, with similar CPU
and another 37 MiB increase in the median peak. Drive activity includes
all processes and delayed writes that fall in the sampling interval.
The graph writer itself submitted 5,771,968 bytes for 8,508,259,080 bytes
of new graphs over 80 saves. All 80 used the scratch graph.

The separate [single](results/windows/tuning/saveall-verify1.jsonl)
and [three-worktree](results/windows/tuning/saveall-verify3.jsonl)
checks verified all twelve edited graphs byte for byte. They wrote a
second reference stream. During the second three-way edit a drive sample
showed 177 outstanding requests, and the largest interval mean write
latency was 1.70 s. The whole Job used only 0.22 CPU seconds between
6.40 and 14.51 seconds. The counters cannot attribute the stall.

#### Storage left by the experiment

[After this sequence](results/windows/tuning/saved-checkpoints10.jsonl)
the ten retired input directories held 5,120 names for 224.0 MiB of
file content. Of 233.79 MiB allocated, just **760 KiB** was held
exclusively by those names. Other hard links still referenced the rest.
The ten separate spare graphs held **1,014.29 MiB** exclusively.
These results depend on the edits. More divergence can leave more
exclusive files. Turning off the experiment does not delete retired
files. A normal clean of the private target removes them.

Run the [storage measurement](../tools/checkpoint_storage.py) on idle
targets. Windows reports [allocation and link counts](https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_standard_info)
on the same open file. The report groups names by device and file ID.
Only files with no links outside the measured group count toward
exclusive bytes. Directory and filesystem metadata are excluded.

Use `$bench` and `$extra` from the earlier trials, with the same
`--frontend` build as the module trace. Both studies ran on a store
used for earlier graph experiments. A fresh store first needs an old
graph or input set to retire.

```powershell
$complete = $bench -replace '^6$', '1'
$drive = '--sysroot-view','read','--disk-profile'
python @complete @extra @drive --count 1 --rounds 3 --first-edit 9219 --recycle-inputs --graph-delta verify
python @complete @extra @drive --count 3 --rounds 3 --first-edit 9223 --recycle-inputs --graph-delta verify
python @complete @extra @drive --count 10 --rounds 4 --first-edit 9199
python @complete @extra @drive --count 10 --rounds 4 --first-edit 9204 --recycle-inputs
python @complete @extra @drive --count 10 --rounds 4 --first-edit 9227 --recycle-inputs --graph-delta window
python @complete @extra @drive --count 10 --rounds 4 --first-edit 9232 --recycle-inputs --graph-delta window
python @complete @extra @drive --count 10 --rounds 4 --first-edit 9209 --recycle-inputs
python @complete @extra @drive --count 10 --rounds 4 --first-edit 9214
python tools/scaling.py storage --root target/sf-scale --modes session --count 10 --checkpoints
```

### Can the compiler avoid rewriting unchanged graph bytes?

After seven edited waves, a [block comparison](results/windows/tuning/state-compare.jsonl)
on the first three worktrees compared SHA-256 hashes of 4 KiB blocks at
the same offsets in the finalized files. Each entry below is the median
fraction of matching blocks. The sibling comparison uses the next of
the three checkouts in a ring at the final edit.

| File | Same worktree before and after | Different worktrees |
| --- | ---: | ---: |
| Dependency graph | 99.93% | 58.99% |
| Query cache | 51.72% | 72.73% |
| Work product index | 100% | 100% |

This measures similarity of the encodings. Rustc must still validate
inputs, execute queries and serialize a new graph. The high local match
rate motivated a [modified compiler](../tools/build_experiment.py). When
rustc takes its exclusive lock to collect an old finalized directory, the
experiment can retain one graph as scratch space. It never edits a live
session. The [writer](../patches/rustc/graph.rs) claims the file inside
rustc's new working directory, rejects open, redirected or multiply
linked files, then compares the new encoder stream with the old file in
chunks up to 64 KiB. It checks for errors before publication. This uses
one extra file per incremental unit and one 64 KiB buffer per active
compiler in compare mode. It needs no resident service.

In the [verification run](results/windows/tuning/graph-verify3.jsonl)
all nine graphs matched a second copy of the unmodified encoder stream
byte for byte. Of 957,112,236 encoded bytes, the writer issued 7,016,277
to the nine graph files. This excludes the reference files, the query
cache and all other writes. All nine compilers retained 254 of 256
objects by identity.

| Worktrees | Writer | Median wall, s | Median CPU, s | Job reads, MiB | Wall total, s |
| ---: | --- | ---: | ---: | ---: | ---: |
| 3 | [Control](results/windows/tuning/graph-control3.jsonl) | 5.30 | 18.42 | 680 | 21.11 |
| 3 | [Compare](results/windows/tuning/graph-compare3.jsonl) | 5.23 | 18.26 | 984 | 21.05 |
| 10 | [Control](results/windows/tuning/graph-control10.jsonl) | 13.25 | 109.58 | 1,396 | 52.36 |
| 10 | [Compare](results/windows/tuning/graph-compare10.jsonl) | 13.19 | 105.49 | 2,410 | 55.28 |

Each row uses four edits and a compact link. The control and candidate
used the same experimental compiler. Median host writes at ten
worktrees fell from 1,679 to 589 MiB. This includes unrelated processes
and delayed writes. Job transfer counts include the encoder's full
stream to the Windows null device. Neither counter isolates physical
graph writes. The extra GiB of reads bought no clear latency win. Total
CPU at ten fell from 435.08 to 425.67 s, but wall time rose 5.6%.
The shipping compiler keeps rustc's stock graph writer.

### Saving a complete session less often

The isolated compiler can try `--graph-writes checkpoint` on a warm
Windows test executable with compact links. It waits for rustc to load
a compatible graph and find work products. Rustc still parses, expands
and analyzes the current crate, checks the graph, runs LLVM and links
the executable on every dirty build. The experiment changes what gets
written for the *next* compilation.

On entry it establishes a full checkpoint. Up to two subsequent
admissions can use the last complete session without replacing it.
They stream the graph to the Windows null device, skip promoting and
serializing queries, and skip publishing the work-product index.
The compiler discards only its locked working directory. The next
build after the budget runs out must refresh the checkpoint. A failed
edit can consume a turn. A busy, malformed or hard-linked counter
selects normal saving. The counter is local to the incremental unit.
It grants no permission to reuse compiler data.

With `--object-batch after` or `overlap`, the deferred builds can also
omit the second hard link that would put an unchanged native object in
the disposable cache. They still materialize every temporary LINK input.
An incremental link needs [special handling for reversions](#linking-after-a-source-reversion)
because a source reversion can restore objects older than the last linked
image. Custom linkers and the separate semantic checkpoint exporter are
excluded.

This trades fewer writes for a potentially older compiler baseline.
Windows logical writes can include the null device. Neither a skipped
save nor a smaller file count measures CPU savings. See the
[rebuild instructions](#rebuild-the-compiler-experiment) for the
stock interchange, failed compilation and source reversion checks.

The first pilot repeated six literal edits in three concurrent
worktrees. Each row uses the same isolated compiler, compact links and
256 codegen units. Times are totals over the edited waves in seconds.
Memory is the median sampled peak in GiB.

| Saving | Object copies | First edit | Wall | Job CPU | rustc CPU | Private |
|---|---|---:|---:|---:|---:|---:|
| [Every build](results/windows/tuning/save-before3.jsonl) | stock | 7440 | 27.70 | 103.11 | 81.86 | 3.24 |
| [Periodic](results/windows/tuning/save-cycle3.jsonl) | stock | 7447 | 27.23 | 96.50 | 74.78 | 3.07 |
| [Periodic](results/windows/tuning/save-batch3.jsonl) | overlap | 7454 | 26.17 | 89.44 | 67.97 | 3.09 |
| [Every build](results/windows/tuning/save-batchbase3.jsonl) | overlap | 7461 | 27.17 | 97.25 | 76.33 | 3.22 |
| [Every build](results/windows/tuning/save-after3.jsonl) | stock | 7468 | 27.61 | 103.45 | 81.91 | 3.24 |

With batched copies, deferring 12 of 18 saves removed 8.36 s of compiler
CPU and 1.00 s of elapsed time. Use `tools/scaling.py run` with
`--count 3 --modes session --rounds 6 --cpu-profile --timeline`, the
listed `--first-edit`, `--graph-writes control` or `checkpoint`, and
optionally `--object-batch overlap` on prepared targets.

The pilot counter could start the cycle on an existing stock session.
The current counter records the exact directory after a successful
publication by this compiler. A stock publication forces a fresh save.
In a separate [instrumented run](results/windows/tuning/checkpoint256-probe3.jsonl)
at edit 7475 with `--diagnose --rounds 3`, all three compilers saved on
entry and the third edit. Both publications retained 254 of 256 object
identities per worktree. All six intervening compiles batched 254 native
objects and left the completed session alone. Those compiles have no
newly published objects to compare. Their logical job writes were
339 MiB per wave against 445 MiB on the third edit.

### How often to save the whole checkpoint

An optional interval of six or twelve increases the number of changes
that can use the last complete rustc checkpoint. Three is the default.
Each policy has a separate counter, checked against both the current
launcher and the actual finalized directory. Switching policy or compiler,
losing a work product, or failing a counter check can only bring the next
full save forward. A longer gap means rustc can redo more work if edits
spread to new parts of the program. Every run below includes 12 edited
waves, so all intervals include at least one full save.

The ten-way local edits used retained objects and digest names. The
three-way module edits used the learned partition, journal names and
overlapping ordinary copies. All used read-only metadata, compact
resolution, early graph release and direct bitcode inputs. The table
shows seconds for the wave median, total for all edits, and entry plus
all edits, with total job CPU and compiler CPU for the edits. The peak
is median sampled private resident GiB. The last column counts direct
pre-LTO inputs across all edits.

| Workload | Interval | Median | Edits | With entry | Job CPU | rustc CPU | Peak | Direct |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Local ×10 | [3](results/windows/tuning/period256-local3x10.jsonl) | 6.34 | 81.48 | 93.30 | 800.33 | 703.56 | 5.46 | 20,400 |
| Local ×10 | [6](results/windows/tuning/period256-local6x10.jsonl) | 6.28 | 79.20 | 93.72 | 774.53 | 674.33 | 5.44 | 25,500 |
| Local ×10 | [12](results/windows/tuning/period256-local12x10.jsonl) | 6.21 | 76.23 | 88.38 | 737.58 | 640.81 | 5.46 | 28,050 |
| Module ×3 | [3](results/windows/tuning/period256-module3x3.jsonl) | 4.90 | 57.37 | 63.91 | 201.77 | 181.22 | 1.75 | 6,090 |
| Module ×3 | [6](results/windows/tuning/period256-module6x3.jsonl) | 4.74 | 58.32 | 65.00 | 188.45 | 166.70 | 1.71 | 7,608 |
| Module ×3 | [12](results/windows/tuning/period256-module12x3.jsonl) | 4.77 | 54.89 | 64.80 | 196.22 | 173.98 | 1.74 | 8,349 |

Moving from three to twelve reduced total job CPU by 7.8% on ten
localized edits at a time. Elapsed time for 12 edits improved 6.4%.
The savings concentrate on the waves that switch from a full save
to a deferral. The 11 deferred waves in the twelve-edit arm had a
median of 6.20 s. A complete save still took 7.68 s. For the module workload,
six used the least CPU but took longest across all edits, including
6.73 s and 6.81 s waves. Three finished soonest with entry included.
These single runs support keeping the default at three and counting
at least one full save in comparisons.

Use the same [build and check steps](#using-the-original-thinlto-bitcode).
Here are the commands in measurement order.

```powershell
$base = 'tools/scaling.py','run','--root','target/sf-scale','--modes','session',
        '--rounds','12','--cpu-profile','--timeline','--phase-profile','--graph-writes','checkpoint',
        '--incremental-link','--metadata-view','read','--compact-resolver','--release-graph','--borrow-bitcode'
$ten = '--count','10','--object-batch','retain','--stage-objects','digest'
$three = '--count','3','--object-batch','overlap','--stage-objects','journal',
         '--edit-pattern','module','--cgu-groups','pool'
python @base @ten --checkpoint-interval 6 --first-edit 8143
python @base @ten --checkpoint-interval 3 --first-edit 8156
python @base @ten --checkpoint-interval 12 --first-edit 8169
python @base @three --checkpoint-interval 12 --first-edit 8182
python @base @three --checkpoint-interval 3 --first-edit 8195
python @base @three --checkpoint-interval 6 --first-edit 8208
```

### Linking after a source reversion

An incremental linker can see an older timestamp if edit B links one
object and the next build restores a cached object from checkpoint A.
The isolated Windows driver allows checkpoint deferrals with incremental
links only when it has reserved a separate set of temporary names using
`--stage-objects digest`. This setting also separates the names of new
objects from the other staging modes in case the next command switches
back. A competing reservation disables both staging and deferral.

LLVM still selects which objects need optimization. A freshly optimized
object newer than the existing image can keep a stable name. The driver
names other inputs by BLAKE3 of their codegen unit name and actual bytes.
It uses the symbol list's bytes for that synthetic input. Reverting to
older contents can now change the input *name*, letting LINK do a full
link. The names last only until the linker finishes. They never authorize
reuse or change the names of rustc's work products. As with tag staging,
an interrupted process may leave a reservation behind and disable the
optimization. These tests require a trusted local target.

An [instrumented run](results/windows/tuning/digest256-probe3.jsonl) with
three worktrees switched link settings on entry. The entry wave took
40.19 s. On the first edit, 254 of 256 inputs per compiler received
content names and two switched to stable names. All three LINK processes
reported full links. All six subsequent links reported incremental
updates. The third edit saved a new checkpoint, retaining 762 of 768
native objects by file identity. In separate compiler tests we verified
A → B → A using expected answers external to the binary, switching back
to ordinary staging before reverting, and recovering after a failed
link. The tests also check that the completed checkpoint remains intact.

The following trials turned off pass timers. Each used six edited
waves, three worktrees and batched copies. Both controls at the ends
use ordinary tag staging and save every build. Time columns are totals
in seconds except for the median wall time.

| Staging | Saves | First edit | Median wall | Wall total | Job CPU | rustc CPU | Median peak private, GiB |
|---|---|---:|---:|---:|---:|---:|---:|
| [Tag](results/windows/tuning/digest256-start3.jsonl) | Every build | 7550 | 4.28 | 25.77 | 89.45 | 78.34 | 3.24 |
| [Digest](results/windows/tuning/digest256-control3.jsonl) | Every build | 7557 | 4.47 | 26.79 | 92.64 | 81.97 | 3.23 |
| [Digest](results/windows/tuning/digest256-cycle3.jsonl) | Periodic | 7564 | 4.15 | 25.35 | 83.78 | 72.70 | 3.08 |
| [Tag](results/windows/tuning/digest256-end3.jsonl) | Every build | 7571 | 4.31 | 25.85 | 90.47 | 79.31 | 3.23 |

Reading and renaming the objects after codegen cost about one second
over six waves. Fewer saves recovered that time, leaving only a small
wall-time advantage. Turning diagnostic flags off also cost 39.23 s
on entry to the first timed series. The other opening waves took
6.05–6.61 s.

To repeat on the prepared targets, add `--modes session --count 3
--rounds 6 --timeline --cpu-profile --incremental-link --object-batch
overlap` to `tools/scaling.py run`. Use the listed `--first-edit`,
`--stage-objects tag` or `digest` and `--graph-writes control` or
`checkpoint`. For the diagnostic use digest and checkpoint with
`--first-edit 7545 --rounds 3 --diagnose`.

### Naming objects during the copy

`--object-batch fused` computes each name on the LLVM worker copying
the object. It holds the source against writes or renames while creating
the temporary hard link or private copy. A worker claims eight objects
at a time with a single atomic increment. After all workers finish,
the driver checks the exact paths against the completed modules before
linking. It hashes any remaining inputs for which it cannot establish
fresh generation. No digest list survives the compilation.

These follow-up runs used the same compiler, three worktrees and six
timed edited waves each. The tag controls saved every build and used
`--object-batch overlap`. Every digest arm deferred 12 of 18 edited
saves. The two local digest runs used different points in the cycle for
the opening build. A previously saved checkpoint can survive session
shutdown.

| Change | Staging | First edit | Median wall | Wall total | Job CPU | rustc CPU | Link CPU | Median peak private, GiB |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| Local | [Digest after copy](results/windows/tuning/fused256-existing3.jsonl) | 7580 | 4.23 | 25.65 | 85.45 | 73.27 | 5.72 | 3.08 |
| Local | [Digest during copy](results/windows/tuning/fused256-inline3.jsonl) | 7587 | 4.05 | 24.75 | 82.69 | 71.81 | 4.39 | 3.08 |
| Local | [Tag](results/windows/tuning/fused256-tag3.jsonl) | 7594 | 4.27 | 25.60 | 87.97 | 77.64 | 4.41 | 3.23 |
| Moving | [Digest during copy](results/windows/tuning/fused256-move3.jsonl) | 7601 | 4.55 | 27.18 | 96.72 | 78.47 | 12.05 | 3.08 |
| Moving | [Tag](results/windows/tuning/fused256-reset3.jsonl) | 7608 | 4.35 | 26.30 | 93.73 | 82.62 | 4.80 | 3.23 |

On the local edit, the fused variant saved 0.85 s of wall time and
5.28 s of job CPU over six waves versus tag staging. On moving edits
it lost 0.88 s and used 2.99 s more CPU. Moving to another function
can change which objects receive content names. Twelve nested linker
processes appeared in those digest waves, versus zero with ordinary tag
staging. The opening wave also changed the fixture and took 19.50 s.
Keep this tradeoff in mind when choosing a development linker.

Use the commands above with the listed first edits, replacing `overlap`
with `fused` for naming during the copy. The moving rows also set
`--edit-pattern reshape`. A separate [trace](results/windows/tuning/fused256-probe3.jsonl)
at 7615 used `--rounds 5 --diagnose` and the local fused configuration.
The changed command took 39.33 s on entry. The first edited wave
reported three full links. The next four reported twelve incremental
updates. The single complete save during those five waves retained 254
of 256 objects in every worktree.

### Remembering link inputs in a session

The set of freshly generated objects changes as edits move between functions.
The first journal prototype held a record of the previous link for
the lifetime of the experimental launcher. Each compiler took a
[nonblocking claim](https://doc.rust-lang.org/std/fs/struct.File.html#method.try_lock)
on a [temporary file](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew)
and checked its volume, file identity, single link, header, length and
checksum. The launcher requested deletion on close. This experiment
assumes a trusted local build and private targets.

The compiler compared BLAKE3 fingerprints of the exact executable, ILK
and canonical output path. It recorded the ordered native input hashes
and which ones had used digest names, 8,560 bytes for 256 inputs.
The compiler invalidated the record before linking and published it
only on success. A missing record assigned a new namespace. A busy or
damaged record used rustc's private temporary names and a full save.
No recorded value could grant a compiler cache hit or skip linking.

All rows used three worktrees. Entry times are separate. The four totals
sum six edited waves in seconds. A previous checkpoint remained eligible
across session shutdown. The measurements include switching between
ordinary and moving edits.

| Edits | Staging | Entry | Wall median | Wall total | CPU total | rustc CPU | Link CPU | Peak private GiB |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| Moving after local | [Journal](results/windows/tuning/journal256-move3.jsonl) | 22.31 | 4.71 | 54.22 | 324.72 | 311.38 | 5.88 | 3.16 |
| Moving | [Tag](results/windows/tuning/journal256-tag3.jsonl) | 6.57 | 4.36 | 33.19 | 94.00 | 81.70 | 5.58 | 3.22 |
| Moving | [Fused](results/windows/tuning/journal256-fused3.jsonl) | 7.13 | 4.54 | 27.22 | 98.19 | 79.02 | 12.95 | 3.08 |
| Moving | [Journal](results/windows/tuning/journal256-again3.jsonl) | 6.52 | 4.54 | 27.44 | 93.27 | 82.38 | 4.80 | 3.08 |
| Local after moving | [Journal](results/windows/tuning/journal256-local3.jsonl) | 19.05 | 4.18 | 38.69 | 199.56 | 187.67 | 5.02 | 3.10 |

Against fused staging the journal saved 8.15 s of linker CPU and used
3.36 s more compiler CPU in the two steady moving runs. Median latency
was unchanged. Scanning the image, ILK and native inputs costs time.
The tag run includes an 11.47 s wave. The other five took 4.24–4.45 s.

Switching fixtures was much more expensive. Only 42 of 256 CGUs were
eligible for the copy batch. The opening build deferred its save and
repeated that expensive code generation on the next two edits. Those
edits took 17.94 and 17.93 s. Switching back also repeated the expensive
build once. A low median alone would have hidden both regressions.

To repeat the original implementation, check out the compiler patches
and harness at `31bd4d6` and use `tools/scaling.py run` with
`--count 3 --rounds 6 --modes session --timeline --cpu-profile --incremental-link`.
Start from an ordinary checkpoint with both deferrals available.
In order, use `--first-edit` 7670, 7677, 7684, 7691 and 7698.
Add `--edit-pattern reshape` to the first four. Use
`--graph-writes checkpoint --object-batch overlap --stage-objects journal`
for the journal rows. The tag and fused flags follow the preceding section.
A [diagnostic repeat](results/windows/tuning/journal256-probe3.jsonl)
added `--diagnose` at 7705 with moving edits. Its opening command took
39.39 s after the flag change. LINK reported three full links on entry
and incremental updates on all 18 edited commands. The two full saves
each preserved 753 of 768 previous objects by file identity.

#### Keeping an object name stable when its contents change

The current `journal` strategy skips scanning the executable and ILK.
Instead it tracks how each temporary name has been used since this
session started. The record uses 16,768 bytes for 256 inputs. It holds
at most 4,096 names, each keyed by the hash of its normalized filename.
A different output directory or Cargo target suffix starts a new
namespace. The record is deleted at launcher exit.

* A new name can carry the exact same bytes at any later link. The
  compiler hashes the input while holding a handle that denies writes
  and renames. The hash includes the actual codegen unit and file kind.
* Once a name has carried different bytes, it needs fresh output on
  **every** subsequent use. A restored object gets a new private copy
  for LINK only. The object saved by rustc can remain hard-linked.
  Skyforge never touches the timestamps of a cached object.
* The new input must be strictly newer than the prior image and the
  time bound recorded for all previous uses in this namespace.
  Uncertain times, missing evidence and unsafe spellings get content
  names. With grouped codegen, the compiler checks the actual proposed
  LINK path after applying the private layout.

The [tests](../tools/check_experiment.py) restore an older EXE and ILK
over the current pair while rustc has the newer objects cached.
They verify the resulting program against an external input and check
that the stored files kept the same bytes, modification times and file
identities. They also cover damaged records, a competing owner, failed
links, coarse timestamps, abandoned aliases and a return to stock rustc.

To avoid paying repeatedly for a large edit, the experimental launcher
now scopes each 63-byte checkpoint admission record to one live session.
Every test unit takes a complete save on its first changed invocation.
This applies to compact links and both incremental checkpoint modes.

| Three worktrees | First edit | Entry | Median wall | Wall total | Job CPU | rustc CPU | Link CPU | Median peak private, GiB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| [Moving after local](results/windows/tuning/input256-switch3.jsonl) | 7750 | 19.99 | 4.15 | 25.28 | 88.98 | 77.72 | 5.17 | 3.07 |
| [Moving](results/windows/tuning/input256-move3.jsonl) | 7757 | 6.79 | 4.13 | 25.28 | 88.73 | 77.91 | 4.58 | 3.08 |
| [Local after moving](results/windows/tuning/input256-return3.jsonl) | 7764 | 19.34 | 4.05 | 24.62 | 81.61 | 70.48 | 5.22 | 3.10 |
| [Local](results/windows/tuning/input256-local3.jsonl) | 7771 | 6.24 | 4.01 | 24.52 | 81.70 | 70.52 | 4.81 | 3.08 |
| [Module after local](results/windows/tuning/input256-module3.jsonl) | 7778 | 10.02 | 4.92 | 28.61 | 103.53 | 92.12 | 4.81 | 3.18 |
| [Module](results/windows/tuning/input256-again3.jsonl) | 7785 | 6.65 | 4.97 | 28.95 | 104.55 | 92.77 | 5.47 | 3.18 |

Each total includes six edits. After changing fixtures the first two
moving edits took 4.13 and 4.07 s. Both used the newly saved entry
checkpoint. In steady moving edits the new strategy lowered median job
reads from 637 to 147 MiB, made twelve private copies in eighteen builds
and finished the six waves in 25.28 s versus 27.44 for the earlier
journal. In steady local edits no private copies were necessary.
Each module run used 18 private copies and nine layout aliases. Deferring
a save can increase later code generation. By wave five, LLVM selected
247–249 copies in the module experiment, down from 250–252 on wave one.

Use the journal command above with the first edits listed, in that
order. Moving edits use `--edit-pattern reshape`. Local edits take
the default. Module edits add `--cgu-groups pool --edit-pattern module`
and start with a [shared placement hint](#sharing-a-layout-across-warm-checkouts).
A [separate trace](results/windows/tuning/input256-probe3.jsonl) of the
same module run with `--diagnose --first-edit 7792` reported three
full links on entry and 18 incremental updates. The third and sixth
waves each retained 748 of 768 previous objects by file identity.

### Keeping a concurrent reader alive

The [1.85 compiler](https://github.com/rust-lang/rust/blob/1.85.0/compiler/rustc_incremental/src/persist/fs.rs)
copied or linked files into a new session at the start of a build.
The [1.100.1 implementation](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_incremental/src/persist/fs.rs)
retains a shared reader lock on the previous directory. The
[loader](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_incremental/src/persist/load.rs)
can invalidate that directory on an options mismatch while a different
compiler still needs its files.

We deliberately pointed two incompatible compilers at the same writable
incremental directory with distinct output directories. Six of twelve
stock compiles failed to copy cached pre-LTO bitcode. The original
experimental compiler saw the same failure. Skyforge's normal worktree
lineages and all performance comparisons here use **private writable
directories**.

The experimental build now releases its reader lock before attempting
invalidation, then requires a nonblocking exclusive lock before deleting
anything. If it cannot acquire the lock, it discards its own reference
and leaves cleanup to rustc. All twelve concurrent builds then succeeded.
The [regression test](../tools/check_experiment.py) also holds a shared
lock for the entire lifetime of an incompatible compile and checks every
file in the old session. Neither the installed compiler nor the regular
Skyforge driver is patched.

After this fix [six more edited graphs](results/windows/tuning/graph-safe-verify3.jsonl)
matched the reference stream. The three-worktree repeat took 5.37 s
with [comparison](results/windows/tuning/graph-safe-compare3.jsonl)
and 5.36 s with the [control](results/windows/tuning/graph-safe-control3.jsonl).

A later two-writer test exposed a separate failure in the optional graph
writer. Rustc could no longer find its staged graph during the final
rename. A small NTFS reproducer found that two simultaneous renames of
the same source to different destinations could **both** report success
(1,999 of 2,000 races). Opening the source with exclusive data access
first reduced that count to zero. The [claim code](../patches/rustc/spare.rs)
now does that before moving the file. A competing compiler falls back
immediately to the regular encoder. The test suite races two writers
128 times and verifies that exactly one owns the file through publication.
The scratch filename changed to v2 to separate it from earlier experiments.

### Rebuild the compiler experiment

To repeat the experiment on trusted, private x64 Windows MSVC targets,
follow the [setup and priming instructions](scaling.md#reproduce).
Use Python 3.11 or newer. The builder copies selected crates from the
exact pinned `rustc-dev` sources, builds only the experiment with private
compiler APIs and puts the result in `target/experiment/release`.
It leaves the installed compiler and normal Skyforge binaries untouched.

```powershell
python tools/build_experiment.py
python tools/check_experiment.py
python tools/scaling.py run --root target/sf-scale --count 3 --modes session --rounds 3 --first-edit 6300 --cpu-profile --graph-writes verify --diagnose
python tools/scaling.py run --root target/sf-scale --count 3 --modes session --rounds 4 --first-edit 6310 --cpu-profile --graph-writes control
python tools/scaling.py run --root target/sf-scale --count 3 --modes session --rounds 4 --first-edit 6320 --cpu-profile --graph-writes compare
python tools/scaling.py run --root target/sf-scale --count 10 --modes session --rounds 4 --first-edit 6330 --cpu-profile --graph-writes compare --timeline
python tools/scaling.py run --root target/sf-scale --count 10 --modes session --rounds 4 --first-edit 6340 --cpu-profile --graph-writes control --timeline
```

### Batching ThinLTO object copies

In the [pinned compiler](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/back/write.rs#L1906-L1950),
each post-LTO copy becomes a work item. A cap on concurrent workers still
permits many short-lived threads. The [experiment](../patches/rustc/batch.rs)
lets LLVM choose which objects can be reused. For a simple native test
executable with at least eight reusable objects, it can handle those
copies in one pass after codegen or share them among existing LLVM
workers in batches of eight. It creates the same two names for each
object, one in the temporary outputs and one in the new incremental
directory. Any failed copy fails the build.

| Worktrees | Copy scheduling | Wall, s | Job CPU, s | rustc CPU, s | Peak private, GiB |
| ---: | --- | ---: | ---: | ---: | ---: |
| 3 | [Control](results/windows/tuning/batchcgu-off3.jsonl) | 5.22 | 18.34 | 13.87 | 3.21 |
| 3 | [After codegen](results/windows/tuning/batchcgu-on3.jsonl) | 5.30 | 17.12 | 12.70 | 3.21 |
| 10 | [Control](results/windows/tuning/batchcgu-off10.jsonl) | 13.16 | 108.03 | 82.38 | 10.55 |
| 10 | [After codegen](results/windows/tuning/batchcgu-on10.jsonl) | 13.53 | 107.70 | 80.73 | 10.53 |
| 3 | [Control](results/windows/tuning/cgu-steal-off3.jsonl) | 5.20 | 18.67 | 13.91 | 3.20 |
| 3 | [Overlap](results/windows/tuning/cgu-steal-3.jsonl) | 5.22 | 18.23 | 13.41 | 3.19 |
| 10 | [Control](results/windows/tuning/cgu-steal-off10.jsonl) | 13.18 | 110.34 | 83.84 | 10.55 |
| 10 | [Overlap](results/windows/tuning/cgu-steal-10.jsonl) | 13.17 | 110.58 | 84.29 | 10.56 |

Each pair used its own compiler with batching off and on. The first
ten-way pair used three edited waves per arm. All other pairs used four.
The two pilots recorded the switch as 0 or 1. To repeat with the current
experimental driver, use `--object-batch control`, `--object-batch after`
or `--object-batch overlap` on the session arm. These trials use compact
links.

Across six [serial](results/windows/tuning/batchcgu-probe3.jsonl) and six
[overlapped](results/windows/tuning/cgu-steal-probe3.jsonl) compiles,
every edit retained 254 of 256 objects by identity. Median time in
`join_codegen` fell from 304 to 140 ms. This measures the wait for the
backend, including work that can overlap earlier phases. Total time for
the ten-way overlap trial was 53.24 s versus 52.76 s for its control.
Both variants remain experimental.

The [object test](../tools/check_experiment.py) starts all three compilers
from the same saved history and compares both hashes and reuse by identity.
All 82 objects matched stock rustc. A [combined trace](results/windows/tuning/all-hooks3.jsonl)
enabled overlapping copies, direct temporary names, graph verification and
the incremental MSVC link. All six edits preserved 254 objects and LINK
reported six updates. Three builds used the normal graph writer when
no spare file was available. The other three graphs matched their reference
streams byte for byte. The trace is excluded from speedup estimates.

## Backend threads and linker slots

Medians for three concurrent, instrumented worktrees follow. All 45 edited
compiler invocations reused 254 of 256 objects by file identity.

| Setting | Link slots | Wall, s | Job CPU, s | rustc CPU, s |
| --- | ---: | ---: | ---: | ---: |
| [Original defaults](results/windows/tuning/tune-base3.jsonl) | 2 | 6.31 | 22.81 | 15.62 |
| [Extra link slot](results/windows/tuning/tune-wide3.jsonl) | 3 | 6.00 | 22.80 | 15.30 |
| [Two frontend threads](results/windows/tuning/tune-front2.jsonl) | 3 | 5.83 | 23.45 | 15.91 |
| [Two backend threads](results/windows/tuning/tune-back2.jsonl) | 3 | 5.54 | 21.73 | 14.20 |
| [One backend thread](results/windows/tuning/tune-back1.jsonl) | 3 | 5.76 | 21.36 | 13.88 |

At five worktrees without pass tracing, moving from
[two](results/windows/tuning/tune-base5.jsonl) to
[five](results/windows/tuning/tune-wide5.jsonl) link slots cut the median
from 8.68 to 7.49 s. [Capping the backend at two](results/windows/tuning/tune-back5.jsonl)
brought it to 7.19 s. This cost 41.33 CPU seconds versus 40.03 with the
original settings. Doubling frontend concurrency as well moved the median
to 7.13 s, too small a difference to draw a conclusion.

### Does more frontend parallelism help?

After the scheduler and memory changes, a second three-worktree test
varied only `--frontend-jobs`. The control ran at both ends of the sweep.
Only the opening control has four edits. All others have three.

| Frontend jobs per compiler | Wall, s | Job CPU, s | Compiler CPU, s | Peak private, GiB |
| --- | ---: | ---: | ---: | ---: |
| [Default, opening](results/windows/tuning/front-base3.jsonl) | 5.52 | 18.91 | 14.08 | 3.17 |
| [2](results/windows/tuning/front-dual3.jsonl) | 5.36 | 19.27 | 14.27 | 3.26 |
| [4](results/windows/tuning/front-four3.jsonl) | 5.21 | 18.61 | 14.34 | 3.29 |
| [8](results/windows/tuning/front-eight3.jsonl) | 5.23 | 19.14 | 14.66 | 3.29 |
| [Default, closing](results/windows/tuning/front-control3.jsonl) | 5.28 | 18.39 | 13.66 | 3.19 |

Four threads finished only 70 ms ahead of the second control while using
more CPU and memory. The default leaves the frontend setting with rustc.

### Asking rustc to lower items in parallel

The pinned compiler [converts each syntax tree owner](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_ast_lowering/src/lib.rs#L704-L781)
into high-level intermediate representation (HIR). The
[query declaration](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_middle/src/queries.rs#L237-L252)
requires evaluation each session. The [experimental callback](../patches/rustc/lowering.rs)
requests these queries on rustc's existing frontend pool after expansion.
It collects owner IDs before starting work, leaves every computation to
rustc and still runs the usual crate walk. The driver retains no HIR
between requests.

Each row uses three worktrees with compact links and four edited waves
except the final control, which uses three. In every timed prefetch
invocation, the driver requested 15,874 owners. Median time inside the
hook was 405 ms with two threads and 396 ms with four.

| Frontend threads | Lowering | Wall, s | Job CPU, s | rustc CPU, s | Peak private, GiB |
| --- | --- | ---: | ---: | ---: | ---: |
| Default | [Opening control](results/windows/tuning/hir-control3.jsonl) | 5.29 | 18.42 | 13.93 | 3.19 |
| 2 | [Stock order](results/windows/tuning/hir-pool-dual3.jsonl) | 5.51 | 19.69 | 14.55 | 3.26 |
| 2 | [Prefetch](results/windows/tuning/hir-dual3.jsonl) | 5.22 | 19.34 | 14.73 | 3.32 |
| 4 | [Stock order](results/windows/tuning/hir-pool3.jsonl) | 5.34 | 19.62 | 14.57 | 3.26 |
| 4 | [Prefetch](results/windows/tuning/hir-four3.jsonl) | 5.21 | 21.87 | 16.96 | 3.40 |
| Default | [Closing control](results/windows/tuning/hir-control-end3.jsonl) | 5.38 | 18.38 | 14.08 | 3.19 |

Separate two-wave traces recorded 1,304 ms for analysis with the
[default pool](results/windows/tuning/hir-plain-probe3.jsonl),
1,249 ms with [four frontend threads](results/windows/tuning/hir-pool-probe3.jsonl)
and 1,183 ms with [four threads and early requests](results/windows/tuning/hir-probe3.jsonl).
These are medians per compiler. Aggregate CPU during that phase rose
from 3.89 to 4.38 and 6.99 seconds per wave. All 18 compilers kept
254 of their 256 objects by identity.

Both settings used more CPU and memory than the default. The compiler
experiment also compares all 82 objects in the small fixture to stock
rustc and runs 40 generated tests on each successful edit. Those tests
exercise nested items, derives, const generics, traits, async bodies,
included source and recovery after an intentional type error. Changed
query order can affect diagnostics. This remains an opt-in experiment.

## What changes with a different release profile?

These are three edited waves of three Skyforge sessions with compact
links and no pass timers. The first row is the usual incremental release
profile. Each other row changes just one Cargo setting. This measures the
cost of the profile within Skyforge. All the results in the
[main comparison](scaling.md) use the original settings.

| Setting | Wall, s | Job CPU, s | rustc CPU, s | Peak private, GiB |
| --- | ---: | ---: | ---: | ---: |
| [Default](results/windows/tuning/study-base3.jsonl) | 5.27 | 18.61 | 13.70 | 3.18 |
| [Build dependencies at opt-level 2](results/windows/tuning/study-macro3.jsonl) | 4.93 | 17.45 | 13.11 | 3.25 |
| [LTO off](results/windows/tuning/study-lto3.jsonl) | 4.98 | 15.94 | 11.77 | 3.18 |
| [64 codegen units](results/windows/tuning/study-cgu64-3.jsonl) | 11.23 | 73.66 | 69.59 | 3.25 |

In separate traces with two edits, median macro expansion per compiler
took [1,124 ms at the default](results/windows/tuning/study-base-probe3.jsonl)
and [973 ms with optimized build dependencies](results/windows/tuning/study-macro-probe3.jsonl).
Both retained 254 of 256 objects. Turning [LTO off](results/windows/tuning/study-lto-probe3.jsonl)
retained 255 objects and left no bitcode files. The default left 256.
Even with one replacement object, editing still required the frontend,
code generation, persistence and a new executable.

To repeat, pass the same flag to both `prime` and `run` in
[the runner](scaling.md#reproduce). Use `--host-opt-level 2`,
`--lto-off` or `--codegen-units 64` individually. We used
`--modes session --count 3` with `--batch 2` for priming and
`--cpu-profile --rounds 3` for timing. The first edit numbers were
6200, 6230, 6220 and 6210 in table order. The first three traces used
`--diagnose --rounds 2` at 6730, 6740 and 6750.
[Cargo build overrides](https://doc.rust-lang.org/cargo/reference/profiles.html#build-dependencies)
can affect code that runs during compilation. Both [LTO](https://doc.rust-lang.org/cargo/reference/profiles.html#lto)
and [unit count](https://doc.rust-lang.org/rustc/codegen-options/index.html#codegen-units)
can change the generated code. Skyforge leaves these choices to the project.

## Isolating one function in a full partition

The original [function experiment](driver.md#function-level-reuse-and-incremental-linking)
needs a free codegen unit. This test already fills every available unit.
The [new hook](../patches/rustc/isolation.rs) runs after
[rustc's normal merger](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_monomorphize/src/partitioning.rs#L317-L461)
and before rustc chooses which symbols to make private. It can move one
local, nongeneric function with a changed optimized MIR result to its own
unit. It merges the remaining items from the original group into the
smallest other group, so the total count stays fixed. Both groups keep
their required private inline copies. Rustc handles external references,
inlining, dependency validation and reuse.

A marker in the new unit name carries the definition's stable path hash.
The next compilation uses it as a placement hint. There is no separate
database, extra resident process or new interprocess lock. The first
eligible function keeps its slot while eligible, including while another
function changes. With no prior hint, ambiguous candidates leave the
normal layout alone. Changing unit boundaries can change generated code.
This is limited to the [isolated Windows compiler](#rebuild-the-compiler-experiment).

### How much does changing the partition cost?

The following traces used three worktrees. Each count is the number of
old native objects retained by file identity **per compiler**, identical
across each set of worktrees. ThinLTO is the median duration of the pass
on the next six compiles over two waves. It can overlap other passes.

| Unit cap | Placement | First build | Next edits | ThinLTO per edit |
| ---: | --- | ---: | ---: | ---: |
| 256 | [Control](results/windows/tuning/unit256-probe0.jsonl) | 254 | 254 | 338 ms |
| 256 | [One function](results/windows/tuning/unit256-probe1.jsonl) | 245 | 255 | 289 ms |
| 64 | [Control](results/windows/tuning/unit64-probe0.jsonl) | 37 | 37 | 6,570 ms |
| 64 | [One function](results/windows/tuning/unit64-probe1.jsonl) | 25 | 63 | 148 ms |

The first switch to isolation cost 8.75 s at 256 units and 15.69 s at
64 units, including session startup. The two controls took 7.53 s and
13.27 s. The smaller partition had much more to gain on the next edits.
Both controls ran the local optimized MIR provider just once per build.
The number of functions recomputed by that provider did not predict how
many final objects LLVM would need to replace.

Those early probes preceded added guards for explicit linkage, assembly
and profiling. The [compiler checks](../tools/check_experiment.py) also
cover failed edits, private inline copies, changes to an isolated
function's signature, deletion, switching back to stock rustc and
incremental MSVC links with staged object names.

### Three simultaneous worktrees with compact links

For the default incremental profile, [six matched rounds](results/windows/tuning/unit256-matched.jsonl)
against unrestricted Cargo used the new placement in all 18 compiles.
Both arms started with their own warm layout. The session already had
the placement from the preceding trace. All six waves favored Skyforge.
Including the opening command would add 14.79 s to Cargo and 7.66 s to
the session. These first commands are particularly sensitive to other
activity on the machine.

| Default 256 units | Median wall, s | Job CPU, s | rustc CPU, s | Peak private, GiB | Total wall, s | Total CPU, s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Cargo | 6.68 | 19.41 | 13.80 | 3.30 | 39.58 | 116.11 |
| Skyforge with one function isolated | 5.31 | 17.15 | 12.91 | 3.18 | 31.68 | 103.50 |

This compares the whole session to Cargo. To measure just the placement
change we ran four edits using the same compiler with the hook
[disabled](results/windows/tuning/unit256-off.jsonl) and then
[enabled](results/windows/tuning/unit256-on.jsonl). Median wall time
went from 5.35 to 5.23 s and job CPU from 18.45 to 17.70 s. Both peaked
at 3.18 GiB private memory. A 0.12 s gap with overlapping observations
does not establish a consistent benefit on this profile.

### When one edit triggers a large ThinLTO rebuild

In a [second matched trial](results/windows/tuning/unit64-matched.jsonl)
all three arms used 64 units for the release profile. The session
started with a warm ordinary partition and switched during the first
command. Every arm used a compact link. The first five measurements in
each row are medians over six edited waves. Totals exclude the first
command and the unchanged waves.

| 64 units | Wall, s | Job CPU, s | rustc CPU, s | Link CPU, s | Peak private, GiB | Total wall, s | Total job CPU, s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Cargo | 11.71 | 103.89 | 98.42 | 2.78 | 3.36 | 70.86 | 624.55 |
| sccache | 11.39 | 103.40 | 97.89 | 2.73 | 3.36 | 68.37 | 619.91 |
| Skyforge with one function isolated | 5.02 | 14.94 | 10.87 | 2.87 | 3.22 | 30.03 | 89.69 |

Skyforge finished first on all six edits. Its median wall time was
**2.33× faster than Cargo**. The compilers used 65.08 CPU seconds in
total, down from 591.44. That is a 9.09× ratio for compiler CPU. Total
job CPU fell 86%. All 18 sccache edit requests were uncacheable. The
session reported the retained placement on all 18 edits. Each mode
checked every edit and passed 187 tests per final executable.

| Cumulative elapsed, s | Cargo | sccache | Skyforge |
| --- | ---: | ---: | ---: |
| First command on warm targets | 12.27 | 13.80 | 19.83 |
| Plus one edit | 23.98 | 25.27 | 24.89 |
| Plus two edits | 35.72 | 36.53 | 30.00 |
| Plus all six edits | 83.13 | 82.17 | 49.87 |

The session recovered the initial cost by the second edit against
Cargo. It used 191.00 CPU seconds including the first command versus
738.73 for Cargo. Source preparation, untimed verification and
unchanged builds are excluded throughout. Projects already using the
default 256 units should not switch to 64 on the strength of this
result. The much larger ratio comes mainly from a slower baseline.

Holding the experimental compiler and session settings fixed isolates
the cost of the placement itself. We switched
[back to the ordinary layout](results/windows/tuning/unit64-off.jsonl),
then [back to one isolated function](results/windows/tuning/unit64-on.jsonl).
The opening commands took 16.15 and 15.63 s respectively. Over four
more edits per arm the median fell from 11.13 to 4.67 s. Total job CPU
fell from 290.69 to 62.45 s and total compiler CPU from 273.94 to 44.48 s.
Median peak private memory was slightly higher at 3.27 versus 3.25 GiB.
These two short series ran consecutively, so they do not control for
changes in background activity as well as the alternating trials.

A [matched diagnostic](results/windows/tuning/unit64-diag.jsonl) checked
the compiler's previous and new ThinLTO keys in each worktree. All
18 edited invocations kept all 64 module names. In each of the six
Cargo builds and six sccache builds, **37** LLVM keys matched and
**37** native objects kept their previous file identity. With the
placement active, all six Skyforge compilers recorded **63** matching
keys and **63** retained objects. The extra rebuilds occurred even
though the module names were stable. The [LLVM backend](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_llvm/src/back/lto.rs#L503-L526)
checks the key as well as the compiler's eligibility decision.

To repeat the 64-unit experiment, first [build the experimental compiler](#rebuild-the-compiler-experiment).
Use a prepared Cargo workspace with three worktrees. Prime the session
without the placement change to include its startup cost in the first
measurement. Priming each mode separately is also possible.

```powershell
$fixture = @('--root', 'target/sf-scale', '--count', '3', '--codegen-units', '64')
python tools/scaling.py prime @fixture --batch 2 --modes cargo sccache session
if ($LASTEXITCODE) { throw 'Priming failed' }
python tools/scaling.py run @fixture --cpu-profile --modes cargo sccache session --rounds 6 --first-edit 6830 --isolate-cgu one
python tools/scaling.py run @fixture --cpu-profile --modes session --rounds 4 --first-edit 6840 --isolate-cgu control
python tools/scaling.py run @fixture --cpu-profile --modes session --rounds 4 --first-edit 6850 --isolate-cgu one
python tools/scaling.py run @fixture --cpu-profile --modes cargo sccache session --rounds 2 --first-edit 6860 --isolate-cgu one --diagnose
```

For the default profile omit `--codegen-units 64`. The default trial
used `--modes cargo session` on the first comparison, then the session
alone on the next two, with edit numbers 6800, 6810 and 6820. To start
with the same prior placement run two diagnostic rounds first in
control and one-function mode, with first edits 6780 and 6790.

### Moving between functions

How much does the first placement help when work moves elsewhere?
Three worktrees edited three different functions at a time with the
[rotating fixture](scaling.md#changing-more-than-one-function-over-time).
The first worktree changed edit distance twice, duration parsing twice,
URL normalization twice and edit distance twice. The other worktrees
started one and two functions later in that same cycle. The test in
each binary checked the latest results for every function.

Each entry below shows the number of native objects that kept their
file identities from the preceding build. Each compiler produced 256
objects. The counts were identical for the [literal changes](results/windows/tuning/rotate256-ctrl.jsonl)
and the [control-flow changes](results/windows/tuning/shape256-ctrl.jsonl).
The isolated compiler kept the first function it chose in each worktree.
It did not move the new target into that slot.

| Placement and rounds | Edit distance | Duration | URL |
| --- | ---: | ---: | ---: |
| Ordinary, all eight | 254 | 254 | 252 |
| First isolation, round 1 | 251 | 251 | 249 |
| Edited isolated function, rounds 2, 7 and 8 | 255 | 255 | 255 |
| Edited another function, rounds 3 through 6 | 254 | 254 | 252 |

The [literal isolation probe](results/windows/tuning/rotate256-one.jsonl)
included a 12.78 s first edit. The [control-flow isolation probe](results/windows/tuning/shape256-one.jsonl)
took 6.08 s on its first edit. All four traces include compiler pass
timers and extra accounting. They show no consistent time saving.
The initial placement has a cost, and the new location does little for
subsequent edits to other functions.

We also [extracted and restored private helpers](results/windows/tuning/extract256-ctrl.jsonl)
on seven waves with ordinary placement. The test kept the 256 object
names and replaced four, six and four native objects respectively.
Distance changes matched 254 LLVM keys but kept 252 objects. Even
matching keys do not guarantee that the compiler can reuse the input.
All 21 edited binaries passed the independent checks, and the seven-round
sequence ended with the helpers present for the full test suites.

Use `--count 3 --modes session --cpu-profile --diagnose --rounds 8`.
For `--edit-pattern rotate`, run `--isolate-cgu control` at first edit
6870 and `--isolate-cgu one` at 6880. For `--edit-pattern reshape`
repeat with 6890 and 6900. For `--edit-pattern extract` use seven
rounds and `--isolate-cgu control --first-edit 6910`. Each run installs
the three-site test during the opening command and verifies the full
suite only after the last unchanged build. These diagnostic trials are
separate from the [timed three-way measurements](scaling.md).

### Preserving codegen groups across helper edits

The same three-worktree extraction sequence behaved very differently
with a **64-unit** limit. Each compile kept just one of 64 objects.
Rustc had 456 initial units to fit in those 64 slots. Its
[merger](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_monomorphize/src/partitioning.rs#L317-L461)
uses estimated size and overlap of inline items. Even a small size change
can move unrelated modules between groups and change their LLVM keys.
Isolating the first edited function did little to stop this.

The [grouping hook](../patches/rustc/groups.rs) stores an ordered list of
indices into rustc's sorted input units with the other incremental files.
Each compile can reconstruct the previous grouping from **current** items.
Every input must occur once. Every resulting name must match a distinct
previous work product. A missing, stale or malformed plan falls back to
ordinary merging. Rustc still determines linkage and checks dependencies.
LLVM still checks the new ThinLTO keys. The experiment changes code
placement and can affect optimization. It is off by default.

| Three simultaneous compiles | Unchanged object identities per compile | Median wall, s | Job CPU, s | Compiler CPU, s | Peak private, GiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Ordinary](results/windows/tuning/extract64-ctrl.jsonl) | 1 | 19.97 | 151.72 | 144.41 | 3.34 |
| [One function isolated when eligible](results/windows/tuning/extract64-one.jsonl) | 1 | 20.27 | 152.34 | 145.38 | 3.33 |
| [Retain groups](results/windows/tuning/group64-probe.jsonl) | 33–43 | 12.04 | 74.64 | 67.09 | 3.28 |

These are separate **diagnostic** runs with seven edited waves per row.
All 21 invocations in the last row accepted a 1,052-byte plan. They kept
all 64 group names. They still changed 21–31 LLVM keys per compile.
All 63 edited programs passed the three-site check. Each run ended with
187 tests passing in each worktree. The [small compiler tests](../tools/check_experiment.py)
also compare recording with stock rustc, reject malformed membership
and check calls between modules, signature changes and failed edits.

Use the same three primed worktrees with `--codegen-units 64`.
Run `--modes session --cpu-profile --diagnose --edit-pattern extract --rounds 7`
with `--isolate-cgu control --first-edit 6920`, then
`--isolate-cgu one --first-edit 6930`, then
`--cgu-groups keep --first-edit 6940`.

### Timed helper edits with 64 units

The [seven-round comparison](results/windows/tuning/group64-matched.jsonl)
turned off the diagnostic pass timers. All three modes started with warm
ordinary partitions. Every mode built exactly the same sources, opened
its own targets and linked compact executables. The table shows medians
of the edited waves and separates out the opening command.

| Mode | Open, s | Edit, s | Job CPU, s | Compiler CPU, s | Peak private, GiB | Seven edits, s | Seven edits CPU, s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Cargo | 17.50 | 17.07 | 230.23 | 224.55 | 3.58 | 119.27 | 1,612.00 |
| sccache | 17.93 | 16.98 | 229.98 | 224.48 | 3.58 | 118.64 | 1,610.48 |
| Skyforge retaining groups | 23.28 | 12.18 | 70.14 | 65.22 | 3.28 | 85.57 | 490.78 |

Skyforge finished first on all seven edits. It accepted a plan on every
edit and on none of the opening builds. It recovered its opening delay
by edit two, taking 48.19 s cumulatively against Cargo's 51.37 s. Including
the opening command and all seven edits, elapsed time fell from 136.77 s
to 108.85 s. All three modes passed their independent checks and all nine
final executables passed 187 tests each. The sccache server reported 21
uncacheable edit requests.

The whole session changes more than placement. A [record-only control](results/windows/tuning/group64-record.jsonl)
with the same experimental compiler and scheduling, including the default
two backend jobs per warm compile, had a median of 19.41 s and 146.10 CPU
seconds over four edits. Compared with plain Cargo, it spent less CPU time
and took longer to finish. Scheduling alone cannot explain the speedup.

To repeat on the same three-worktree fixture, run the following with
the experimental driver installed locally.

```powershell
$fixture = @('--root', 'target/sf-scale', '--count', '3', '--codegen-units', '64')
python tools/scaling.py prime @fixture --batch 2 --modes session
python tools/scaling.py run @fixture --modes session --edit-pattern extract --cgu-groups record --cpu-profile --rounds 4 --first-edit 6950
python tools/scaling.py prime @fixture --batch 2 --modes cargo sccache session
python tools/scaling.py run @fixture --modes cargo sccache session --edit-pattern extract --cgu-groups keep --cpu-profile --rounds 7 --first-edit 6960
```

### Adding or removing a Rust module

With the default **256** units, moving a function into its own module
changes the initial unit count. The index-only plan cannot describe
this. The `adapt` experiment also records each sorted 25-byte input name.
It reconstructs and verifies every old output name before mapping the
surviving modules to current indices. It drops removed members, fills
vacated groups first and places additions in the smallest group. If the
group count would fall, it takes a member from another multi-input group.
It leaves a larger change (over 16 added and removed inputs total) to
rustc. There is no lookup by an unchecked name from disk. The test crate's
plan takes 12,836 bytes for 456 inputs and 12,863 for 457.

In two diagnostic runs on three worktrees, each column below counts
reused native objects out of 256 per worktree. Counts were identical
for additions and removals. The 21 compiles per run each changed one
function. The first three columns identify the function being edited.

| Layout | Edit distance | Duration | URL | Median wall, s | CPU, s | Compiler CPU, s | Peak private, GiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Ordinary](results/windows/tuning/module256-record.jsonl) | 41 | 43 | 51 | 18.81 | 139.52 | 132.39 | 3.33 |
| [Adapt](results/windows/tuning/module256-adapt.jsonl) | 248 | 248 | 252 | 6.83 | 28.38 | 21.03 | 3.24 |

The normal merger kept 187, 190 and 195 names respectively. The new
mapping kept 255 each time. Each count of matching LLVM keys equaled
the corresponding count of retained native objects. All six final
executables passed 187 tests each. These diagnostic timings compare
the same isolated compiler using the same scheduling. They include
profiling overhead and exclude the opening command.

Run `--count 3 --modes session --cpu-profile --diagnose --edit-pattern module --rounds 7`
with `--cgu-groups record --first-edit 6980` and then
`--cgu-groups adapt --first-edit 6990`. Leave the codegen count unset.

### Placing a new helper with its caller

The [caller experiment](results/windows/tuning/module256-caller.jsonl)
uses rustc's current [usage map](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_monomorphize/src/collector.rs#L259-L287).
It looks for a single direct user of a new module's roots in an
existing group. Placing the helper there can spare a second group
that would otherwise have to change. The compiler uses the smallest
group if there are multiple users, no suitable root or the combined
size estimate would exceed twice the mean.

With `--cgu-groups caller --first-edit 7070` and the other arguments
above, all 12 additions found a sole caller. The nine removals also
preserved the other groups. The compiler kept 252, 250 and 252 native
objects respectively. Median elapsed time was 6.43 s, compiler CPU
17.27 s, total job CPU 24.59 s and peak private memory 3.24 GiB.
This run used a new build of the experimental compiler. Its opening
command started without the plan in one worktree and with the earlier
plan in two. The reported medians exclude that command.

The [first compact-link timing](results/windows/tuning/module256-pilot.jsonl)
compared unrestricted Cargo with this compiler over four waves of three
simultaneous worktrees. Each mode was primed with ordinary placement.
Pass timers and object tracking were off.

| Mode | Median edit, s | Total edit time, s | Total job CPU, s | Total compiler CPU, s | Median peak private, GiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Cargo | 16.23 | 64.96 | 820.25 | 797.98 | 3.55 |
| Skyforge with caller placement | 6.27 | 24.97 | 83.52 | 66.73 | 3.20 |

The ratio was 11.96× for total compiler CPU and 2.59× for median elapsed
time. Cargo used about 12.6 CPU seconds per second of elapsed time.
Skyforge used 3.3. A large reduction in parallelizable LLVM work
left less work that could use all the hardware simultaneously. The
first command took 17.60 s with Cargo and 20.85 s with Skyforge.
Including it gave 82.57 and 45.82 s respectively. This pilot alternated
adding and removing a submodule on **every** edit in every worktree.
It says little about the gain for ordinary edits within a function.

Use `--count 3 --modes cargo session` on both prime and run. Prime with
`--batch 2`. Run with `--rounds 4 --first-edit 7090 --cpu-profile --timeline
--cgu-groups caller --edit-pattern module`.

### Processor placement

On this Windows machine, the operating system reported eight physical
cores in the higher [efficiency class](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-system_cpu_set_information)
with logical processor numbers 0–15 and eight other cores numbered
16–23. In [nine ordinary compiles](results/windows/tuning/cpu3-sample.jsonl)
and the 21 caller-placement compiles above, all 60 samples at the end of
expansion and analysis were on logical processors 0–15. The same
thread ran both callbacks on each compile. In 25 of 30 cases it
reported a different processor number at the two points. These samples
cannot show how often a thread moved or the cost of those moves. We
left scheduling with Windows. Repeat with `--count 3 --modes session
--rounds 3 --first-edit 7080 --cpu-profile --diagnose`.

### Revisiting three modules

When the input set is stable, `--cgu-groups focus` looks for a single
initial unit with changed optimized MIR for local nongeneric function
roots. It can separate that unit from a group. The other members move
to a small merged group, provided its new estimated size would be at
most twice the mean. This bounds growth as edits move around. The MIR
signal is only a placement hint. It cannot authorize artifact reuse.

In [13 diagnostic waves](results/windows/tuning/extract64-focus.jsonl)
with 64 codegen units, three worktrees extracted and restored helpers.
Each promoted a module on rounds 1, 3 and 5. Those first visits took
13.15, 13.94 and 13.25 s. After visiting all three sites, no further
movement was needed. From round 7 onward the compiler kept 60 objects
when editing distance, 47 for duration and 58–60 for URL normalization.
All 39 edited executables passed their checks.

| Rounds | Total wall, s | Total job CPU, s | Total compiler CPU, s |
| --- | ---: | ---: | ---: |
| [Fixed groups](results/windows/tuning/group64-probe.jsonl), 1–7 | 87.91 | 539.58 | 481.77 |
| Focus, 1–7 | 71.10 | 401.91 | 346.94 |
| Focus, 7–13 | 54.25 | 244.81 | 192.69 |
| Focus, 1–13 | 117.43 | 609.84 | 510.62 |

The two seven-round windows overlap on round 7. The focus run took
135.03 s including its opening command. Median peak private memory
was 3.27 GiB on the edits. This comparison includes diagnostic overhead
and the two settings were measured separately. Use
`--count 3 --modes session --codegen-units 64 --cgu-groups focus --edit-pattern extract --rounds 13 --first-edit 7040 --cpu-profile --diagnose`.

### Deciding when to separate an edited module

On one worktree with 64 units, a literal change in edit distance kept
37 native objects with [retained groups](results/windows/tuning/single64-caller.jsonl).
After [separating that module](results/windows/tuning/single64-focus.jsonl)
it kept 62. Both counts held on all three subsequent edits. The switch
itself kept only 32 objects and took 10.28 s, including session startup.
These are consecutive diagnostic trials. Start after the one-function
trial, use `--count 1 --modes session --codegen-units 64 --rounds 3
--cpu-profile --diagnose`, then run with `--cgu-groups caller --first-edit 7150`
and `--cgu-groups focus --first-edit 7160` in that order.

The experimental `--cgu-groups feedback` mode keeps the caller rule for
added modules. When the module set is unchanged, it waits for another
edit to the same module. A move also requires the previous local ThinLTO
pass to have selected at least a quarter of the units for optimization,
with a minimum of two. The one-quarter threshold is a trial setting.
The size and membership checks above still apply.

The [compiler](../patches/rustc/groups.rs) can record one 25-byte module
name when optimized MIR changes in a single source module. The
[LLVM adapter](../patches/rustc/batch.rs) writes two four-byte counts
after LLVM selects optimization and copy jobs. Those 33 bytes exclude
the grouping plan and filesystem overhead. Both hints live in rustc's
private working directory and follow its usual publication process.
Missing or malformed observations prevent a move. An incorrect but
plausible observation can affect placement. Only rustc and LLVM decide
which objects are valid. The checks include mismatched module names,
truncation, invalid counts, actual changes to a second module, a failed
compile and comparison with stock native objects.

In a [three-worktree trace](results/windows/tuning/feedback64-probe.jsonl)
with 64 units, LLVM chose to optimize 27 units and copy 37 on entry,
optimize 32 and copy 32 during the move, then optimize two and copy 62.
The number of copied objects matched the count of preserved file
identities for each of the twelve compiles. Use `--count 3 --codegen-units
64 --modes session` on prime and run, with `--batch 1` on prime and
`--cgu-groups feedback --cpu-profile --diagnose --rounds 3 --first-edit
7170` on run.

With the pass timers off and [all three modes warmed again](results/windows/tuning/feedback64-wide3.jsonl),
we measured the cost of waiting to see the first expensive edit.

| Three worktrees | Opening, s | Edit 1, s | Edits 2–6, median s | Entry and six edits, s | Six edits CPU, s | Median peak private, GiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Cargo | 11.07 | 11.07 | 10.89 | 76.77 | 606.45 | 3.38 |
| sccache | 11.39 | 10.98 | 10.88 | 76.81 | 603.11 | 3.40 |
| Skyforge with feedback | 12.64 | 12.76 | 4.72 | 49.12 | 169.17 | 3.27 |

All three Skyforge compilers moved the module on edit one. The session
recovered that cost by edit two. In this six-edit sequence, knowing in
advance that the same function would be edited repeatedly was useful.
[Immediate isolation](scaling.md#isolating-a-function-with-64-codegen-units)
used 95.80 CPU seconds over six edits in a separate three-worktree run.
Both approaches change how rustc groups generated code. They remain
experimental.

### Sharing a layout across warm checkouts

An ordinary warm checkout already has its own LLVM work products. What
it lacks on the first structural edit is the old mapping from modules
to codegen units. A [small placement hint](../patches/rustc/layout.rs)
can supply that mapping. The experimental `--cgu-groups pool` mode
applies the same feedback policy as above. It consults the shared
directory only if the local layout file is missing.

The compiler hashes the sorted names of the receiving checkout's
previous work products to select one of 256 slots. It reconstructs all
the proposed group names and requires an exact match with the receiving
compiler's own previous products. It checks the membership of every
module before adapting the layout to the **current** compilation.
The hash only selects a file to try. Rustc checks its dependencies and
LLVM chooses the actual copy jobs. No source, object, bitcode, or
compiler query result crosses checkouts through this directory.

The compiler holds the candidate in memory until the link succeeds.
One writer can create the pending file for a slot. Other writers move
on immediately. The winner rechecks for a matching publication before
writing and renaming the file. A collision, damaged hint or abandoned
pending file can cost future hits. Each slot holds at most one published
file and one pending file, each bounded at 237,580 bytes. Use an
absolute, trusted local `CARGO_HOME`. This experiment writes under
`$CARGO_HOME/skyforge/layouts-v1` and needs no resident service.

To try this on an x64 Windows test crate, first
[build and check the experimental compiler](scaling.md#repeating-the-compiler-experiments).
In a separate PowerShell session, run from the project root with the
same Cargo home in each checkout. Adapt the path and package selection
to your checkout.

```powershell
$env:SKYFORGE_CGU_GROUPS = 'pool'
$env:CARGO_BUILD_INCREMENTAL = 'true'
& C:\path\to\skyforge\target\experiment\release\skyforge.exe session test --release --locked --offline --no-run
```

The experiment requires the prepared toolchain. Its placement decisions
can change optimization and code size. Keep the ordinary release build
for final validation.

### Cost on ordinary edits

In a fresh ten-worktree comparison, each checkout kept editing a local
literal. The feedback rule kept the existing layout on all 120 Skyforge
edits across two runs. Here are medians across six waves per mode.
Times are seconds, CPU includes all ten worktrees and memory is the
sampled peak of their combined private bytes.

| Run | Mode | Wall | Job CPU | rustc CPU | Linker CPU | Private GiB |
|---|---|---:|---:|---:|---:|---:|
| [Compact](results/windows/tuning/feedback256-wide10.jsonl) | Cargo | 13.58 | 102.06 | 75.43 | 15.17 | 11.03 |
| | sccache | 13.24 | 104.28 | 75.88 | 16.10 | 11.14 |
| | Skyforge | 9.93 | 96.20 | 77.91 | 10.97 | 10.37 |
| [Incremental LINK](results/windows/tuning/feedback256-ilk10.jsonl) | Cargo | 13.16 | 102.64 | 75.51 | 15.30 | 10.98 |
| | sccache | 13.54 | 103.70 | 76.18 | 14.95 | 11.13 |
| | Skyforge | 9.06 | 89.08 | 78.80 | 3.34 | 10.49 |

Skyforge finished ahead of Cargo in all 12 waves. Compiler CPU was
slightly higher. The incremental link run had a per-worktree Skyforge
p95 of 9.09 s and an opening wave of 18.45 s. Only Skyforge changed
link settings. Reproduce with `--study feedback --widths 10 --timeline
--first-edit 7320`, then `--first-edit 7350 --incremental-link` in
the [compiler benchmark](scaling.md#repeating-the-compiler-experiments).

We also held the experimental binary and compact link mode constant,
switching just the grouping policy off, on and off again. Use
`scaling.py run --count 10 --modes session --cpu-profile --timeline
--rounds 4` with the prepared root and the flags below.

| Setting | First edit | Wall | Job CPU | rustc CPU | Private GiB |
|---|---:|---:|---:|---:|---:|
| [`--object-batch control`](results/windows/tuning/groupbase256-open10.jsonl) | 7330 | 9.92 | 93.88 | 77.23 | 10.44 |
| [`--cgu-groups feedback`](results/windows/tuning/groupcost256-on10.jsonl) | 7335 | 9.85 | 93.50 | 76.55 | 10.46 |
| [`--object-batch control`](results/windows/tuning/groupbase256-close10.jsonl) | 7340 | 9.67 | 93.97 | 77.26 | 10.52 |

The grouping result sits between its controls. Its four waves actually
took 42.48 s in total versus 39.87 and 38.75 s, including a 13.08 s
fourth wave. These runs give no reason to expect faster compilation
from grouping when rustc already retains almost every object.

## Keeping Cargo warm

The prepared Cargo now discards the default sparse registry's in-memory
records for other versions after successful offline graph capture. It still
checks content hashes, missing paths and target discovery and runs Cargo's
freshness checks. On warm units it avoids redundant directory creation and
skips constructing an unused artifact list if no link or JSON output is
required. With at most one dirty unit, the queue can run on Cargo's implicit
first token. The compiler still inherits the jobserver.

| Worktrees | Before | After | Retained private MiB before / after |
| ---: | ---: | ---: | ---: |
| 3 | [5.44 s](results/windows/tuning/queue-before3.jsonl) | [5.42 s](results/windows/tuning/queue-after3.jsonl) | 249 / 144 |
| 5 | [7.95 s](results/windows/tuning/queue-before5.jsonl) | [7.93 s](results/windows/tuning/queue-after5.jsonl) | 410 / 241 |

The main gain was memory. The five-way after series also included a 22.92 s
wave. There is no convincing wall-time change from this comparison alone.

### Validating the driver and preparing fresh units

At ten worktrees I changed how Cargo reads the compiler binary to validate
the saved graph and when it prepares diagnostics for fresh units. Each
series used retained objects, the same input counters, six function edits
and six unchanged waves. Times are seconds. Only the CPU and six-wave wall
columns are totals over the edited waves. Memory is the median peak of the
sum of private working sets in an edited wave.

| Option | Opening | Median edit | Unchanged | Six edits | Job CPU | Cargo CPU | rustc CPU | LINK CPU | GiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [First control](results/windows/tuning/inputs256-retained10.jsonl) | 13.72 | 7.27 | 0.70 | 44.11 | 385.64 | 27.88 | 336.73 | 18.30 | 5.42 |
| [Stream validation](results/windows/tuning/inputs256-stream10.jsonl) | 12.28 | 6.36 | 0.71 | 39.59 | 386.92 | 27.83 | 338.84 | 18.14 | 5.42 |
| [Both](results/windows/tuning/inputs256-cargo10.jsonl) | 11.82 | 6.19 | 0.64 | 39.18 | 383.53 | 26.00 | 334.97 | 18.78 | 5.44 |
| [Defer setup](results/windows/tuning/inputs256-fresh10.jsonl) | 11.81 | 6.26 | 0.64 | 38.91 | 379.73 | 25.33 | 332.42 | 18.66 | 5.41 |
| [Repeat control](results/windows/tuning/inputs256-repeat10.jsonl) | 11.58 | 6.39 | 0.73 | 39.66 | 386.11 | 29.75 | 334.97 | 18.69 | 5.39 |

The first control included edits of 8.21 and 8.87 seconds. The repeat had
almost the same total CPU but finished 4.45 seconds sooner. The clearer
signal is less Cargo CPU and lower unchanged latency with deferred setup.
The smaller differences in edit medians are within the observed variation.
Every series hashed 837.96 MiB of linker inputs and made zero private
object copies during its six edits.

#### Checking the compiler executable once per simultaneous batch

The [Cargo validation pilot](../patches/cargo/stable/validation_driver.rs)
extends the existing sparse registry check when `SKYFORGE_STREAM_DRIVER=1`
and `SKYFORGE_BATCH_DRIVER=1` are both set. A group must agree on the
resolved local NTFS file, path and expected BLAKE3 digest. Each member
opens its own read handle denying writes and deletion **before** joining.
The leader closes admission, hashes the full file and writes the success
record only to the handle shared by that group. A conflicting writer,
changed file ID or failed admission requires private checks. A failed
digest causes fresh resolution. Workspace inputs and compiler selection
are still checked per checkout.

The [integration test](../tools/check_driver_batch.py) checks a same-size
edit with the timestamp restored, a stale record, a failed leader, a
conflicting open and file replacement. The pilot assumes the same
trusted local Cargo cache as registry validation. A file identity by
itself never authorizes a hit.

Four series in the order shown used ten worktrees, six edits and six
unchanged requests each. All used the same 20.65 MiB isolated compiler
with the parser experiments off. Every overlapping wave recorded one
validator and nine peers. All ten clients reported a driver guard in
each enabled wave. The series used streaming validation in both arms.
Reads are median logical reads by the Cargo session processes, measured
separately from the compiler and LINK. CPU and total time columns sum
the six edited waves. Preparation is the median across 60 Cargo processes.

| Validation | Reads MiB | Prepare ms | Edit s | Unchanged s | Six edits s | Job CPU s | Cargo CPU s | Peak private resident GiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Individual](results/windows/tuning/driver256-control10.jsonl) | 275.44 | 159.0 | 6.60 | 0.727 | 41.33 | 399.80 | 31.36 | 5.29 |
| [Shared](results/windows/tuning/driver256-batch10.jsonl) | 89.56 | 147.4 | 6.70 | 0.717 | 41.46 | 402.77 | 30.95 | 5.32 |
| [Shared](results/windows/tuning/driver256-repeat10.jsonl) | 89.56 | 146.4 | 6.71 | 0.709 | 50.59 | 405.22 | 31.23 | 5.31 |
| [Individual](results/windows/tuning/driver256-close10.jsonl) | 275.44 | 154.6 | 6.63 | 0.718 | 41.22 | 404.48 | 32.92 | 5.30 |

Sharing avoided about 186 MiB of logical reads on **both** edited and
unchanged requests. Across twelve unchanged waves total elapsed time
fell from 8.66 to 8.53 s. The edited runs regressed from 82.54 to
92.05 s. The second edit in the repeat took 15.76 s, including an 8.54 s
interval with no measured Job CPU. All Cargo preparation had finished
within 144 ms. At the pause, seven compilers had long native input tasks
and one was between indexing and finalization. No LINK had started. This
does not isolate a particular file operation. Batching remains opt-in.

After preparing the patched Cargo, reproduce with the `$bench` and `$ten`
arrays from [the front-end trial](#removing-copies-inside-rustcs-front-end).

```powershell
python tools/build_cargo.py --stable
python tools/build_experiment.py --bitcode --frontend --lazy-cursor
python tools/check_driver_batch.py target/experiment/release/skyforge.exe
python @bench @ten --first-edit 8900
python @bench @ten --first-edit 8907 --batch-driver
python @bench @ten --first-edit 8914 --batch-driver
python @bench @ten --first-edit 8921
```

### Restarting a session

A separate three-worktree trial reused the checkpoint **schedule** only
when rustc found the same finalized directory and period. Cargo still
validated its inputs. The old linker's private journal was never adopted.
Each of four trials per option opened three sessions, handled one edit
and an unchanged build per tree and exited. The starting point on disk was warm.

| Option | Four opening walls (s) | Median opening CPU (s) | Median edit (s) | Median edit CPU (s) | Median edit peak private resident GiB |
| --- | --- | ---: | ---: | ---: | ---: |
| Restart | [5.63](results/windows/tuning/restart256-1.jsonl), [5.48](results/windows/tuning/restart256-2.jsonl), [5.54](results/windows/tuning/restart256-3.jsonl), [5.46](results/windows/tuning/restart256-4.jsonl) | 16.56 | 3.69 | 11.91 | 1.65 |
| Resume | [5.53](results/windows/tuning/resume256-1.jsonl), [4.97](results/windows/tuning/resume256-2.jsonl), [5.04](results/windows/tuning/resume256-3.jsonl), [5.62](results/windows/tuning/resume256-4.jsonl) | 15.04 | 3.65 | 11.64 | 1.62 |

Opening latency depended on where the next complete write fell. The
medians were 5.51 and 5.29 seconds. This short run does not establish
a durable improvement across repeated checkpoint cycles.

Use the `$inputs` array from [the copy comparison](#direct-counts-on-the-cargo-fixture)
and redirect each command's stdout separately.

```powershell
$retain = '--stage-objects','digest','--object-batch','retain'
python @inputs @retain --count 10 --first-edit 8563 --stream-driver
python @inputs @retain --count 10 --first-edit 8570 --stream-driver --fresh-units
python @inputs @retain --count 10 --first-edit 8577 --fresh-units
python @inputs @retain --count 10 --first-edit 8584
foreach ($first in 8591,8593,8595,8597) {
    python @inputs @retain --count 3 --rounds 1 --first-edit $first
}
foreach ($first in 8599,8601,8603,8605) {
    python @inputs @retain --count 3 --rounds 1 --first-edit $first --resume-checkpoint
}
```

## Windows allocator

The experiment used copies of the prepared executables with and without a
[segment heap manifest](https://learn.microsoft.com/en-us/windows/win32/sbscs/application-manifests#heaptype).
Only the Skyforge driver and the prepared Cargo process opt in. The user's
test programs, system Cargo and machine settings are unchanged.

| Worktrees | Heap selection | Wall, s | Job CPU, s | Peak private, GiB | Retained, MiB |
| ---: | --- | ---: | ---: | ---: | ---: |
| 3 | [Control](results/windows/tuning/heap-control3.jsonl) | 5.49 | 19.02 | 3.32 | 145 |
| 3 | [Driver](results/windows/tuning/heap-rustc3.jsonl) | 5.32 | 18.73 | 3.23 | 146 |
| 3 | [Both](results/windows/tuning/heap-both3.jsonl) | 5.45 | 18.38 | 3.20 | 136 |
| 10 | [Control](results/windows/tuning/ten-heap-control.jsonl) | 14.99 | 88.77 | 5.75 | 476 |
| 10 | [Driver](results/windows/tuning/ten-heap-rustc.jsonl) | 14.63 | 85.12 | 5.63 | 476 |
| 10 | [Both](results/windows/tuning/ten-heap-both.jsonl) | 14.68 | 89.06 | 5.49 | 427 |

The ten-worktree trial limited simultaneous compilers to five. Both widths
showed a modest drop in peak memory. CPU and elapsed time varied, including
an individual 22.99 s edit with the driver-only change.

## Linker choice

These pairs use the same split test runtime, two backend jobs, five link slots
and warmed targets. Each checks the actual binaries after timing.

| Worktrees | Linker | Wall, s | Job CPU, s | rustc CPU, s | Linker CPU, s |
| ---: | --- | ---: | ---: | ---: | ---: |
| 5 | [MSVC](results/windows/tuning/tune-link5-final.jsonl) | 7.52 | 42.58 | 30.81 | 7.70 |
| 5 | [rust-lld, one thread](results/windows/tuning/tune-lld5.jsonl) | 6.99 | 39.22 | 33.81 | 3.31 |
| 10 | [MSVC](results/windows/tuning/ten-wide.jsonl) | 13.09 | 109.89 | 82.42 | 19.39 |
| 10 | [rust-lld, one thread](results/windows/tuning/ten-lld.jsonl) | 13.60 | 107.52 | 90.33 | 7.86 |

The reduction in linker CPU did not translate into a consistent wall-time
win. Linker choice remains explicit. Each column is a separate median.

### Incremental MSVC links

The development setting `SKYFORGE_MSVC_INCREMENTAL=force` keeps stable
names for input objects and asks LINK for an incremental update. It also
disables dead-code removal and identical-code folding. The test image grew
from 9.85 MiB to 29.15 MiB, with a further 52 MiB or more for the private
linker database. The benchmark ends before launching the test program.
It cannot measure the cost of loading the larger executable during testing.
The default keeps the compact link.

At three worktrees, [compact links](results/windows/tuning/new-compact3.jsonl)
read 201 MiB per linker and used 3.39 CPU seconds per wave.
[Incremental links](results/windows/tuning/new-ilk3.jsonl) read 13 MiB per
linker and used 1.05 CPU seconds. Median wall time went from 5.37 to
5.09 s. Read counts are logical transfers. In a
[separate diagnostic run](results/windows/tuning/new-ilk-probe3.jsonl)
LINK reported incremental updates in all six cases. The diagnostic adds
a tracked lint to surface LINK's messages, so the first command on entry
can recompile the entire crate.

The Windows driver now moves the compiler's temporary name to a vacant
name in the same directory. This saves one filesystem operation per
object. A collision, uncertain timestamp or failed move keeps rustc's
unique name. Other links to the file in the incremental directories
remain untouched. See the [driver notes](driver.md#function-level-reuse-and-incremental-linking).

| Worktrees | Name preparation | Wall, s | Job CPU, s | Link CPU, s | Peak private, GiB |
| ---: | --- | ---: | ---: | ---: | ---: |
| 3 | [Link and remove](results/windows/tuning/new-ilk3.jsonl) | 5.09 | 16.77 | 1.05 | 3.21 |
| 3 | [Move](results/windows/tuning/move-ilk3.jsonl) | 4.75 | 16.34 | 1.38 | 3.22 |
| 10 | [Link and remove](results/windows/tuning/new-ilk10.jsonl) | 10.93 | 93.00 | 4.89 | 10.50 |
| 10 | [Move](results/windows/tuning/move-ilk10.jsonl) | 11.51 | 89.53 | 4.81 | 10.47 |
| 10 | [Move, ten link slots](results/windows/tuning/move-all10.jsonl) | 11.03 | 93.39 | 6.14 | 10.55 |

The change reduced measured CPU in both five-link-slot comparisons.
Wall times went in opposite directions. In the
[new trace](results/windows/tuning/move-probe3.jsonl), all six updates
kept the identities of 254 out of 256 objects. Preparing the 256 object
names, symbols and runtime import still took about 180 ms per compiler.

### Giving rustc stable temporary names

An [experimental compiler hook](../patches/rustc/stage.rs) tries to create
one empty temporary directory for a test target. Only the owner of a new
directory can use predictable temporary names. An existing directory,
including one abandoned after a crash, selects the normal path. The
compiler owns all the files it creates in the directory. It checks object
timestamps before linking and gives uncertain inputs unique names.
The driver removes the directory only when empty.

In the [three-worktree trace](results/windows/tuning/stage-probe3.jsonl),
median preparation fell to 15 ms. All six builds kept 254 object identities
and LINK confirmed six incremental updates. Both measured arms below
used the same experimental compiler and incremental development linker.
Each row covers four edited waves.

| Worktrees | Object preparation | Wall, s | Job CPU, s | rustc CPU, s | Peak private, GiB | Wall total, s |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 3 | [Move](results/windows/tuning/stage-control3.jsonl) | 4.92 | 16.65 | 14.58 | 3.19 | 19.77 |
| 3 | [Direct](results/windows/tuning/stage-new3.jsonl) | 4.75 | 16.58 | 14.33 | 3.18 | 19.11 |
| 10 | [Move](results/windows/tuning/stage-control10.jsonl) | 11.18 | 91.22 | 79.28 | 10.50 | 50.32 |
| 10 | [Direct](results/windows/tuning/stage-new10.jsonl) | 10.29 | 88.45 | 76.05 | 10.44 | 43.15 |

The slowest wave was 17.55 s with the original naming scheme. The small
sample limits confidence in the ten-way improvement. Switching temporary
layouts invalidated the test crate's existing codegen work. The first
direct waves took 32.34 and 54.89 s at three and ten worktrees, respectively.
Use one layout consistently. To reproduce, [build the experimental driver](#rebuild-the-compiler-experiment)
and add `--graph-writes control --incremental-link` to the session arm
of `scaling.py run`. Add `--stage-objects` for the direct variant.

### Direct staging against unrestricted Cargo

Two more ten-worktree comparisons each alternated five edits with a new
Cargo control. Both released all ten commands at once. The second set
limited only Skyforge's active compiler slots. Both sessions used the
experimental compiler with `--stage-objects --incremental-link`. The
controls used ordinary release links. The last two columns are totals
across five waves. All other columns are medians.

| Trial | Mode | Wall, s | Job CPU, s | rustc CPU, s | Link CPU, s | Peak private, GiB | Wall total, s | CPU total, s |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Default slots](results/windows/tuning/stage-paired10.jsonl) | Cargo | 15.37 | 115.84 | 81.78 | 22.33 | 11.09 | 77.69 | 578.48 |
| | Session | 9.85 | 90.47 | 78.59 | 5.27 | 10.44 | 49.08 | 454.14 |
| [Five slots](results/windows/tuning/stage-limit10.jsonl) | Cargo | 15.39 | 115.48 | 81.80 | 22.36 | 11.18 | 97.92 | 580.38 |
| | Session | 12.36 | 74.50 | 62.45 | 5.28 | 5.54 | 61.77 | 373.98 |

Skyforge won all ten rounds. With the default budget the slowest edited
wave took 10.23 s. With `--jobs 5` the slowest took 12.46 s. The second
Cargo control included a 36.58 s stall. With five slots, median private
memory fell by 50%, total compiler CPU by 23% and total job CPU by 36%.
The first session commands, excluded from these warm medians, took
77.64 s after changing settings and 17.44 s on the next run. Cargo
took 27.05 and 15.52 s respectively. All 200 edited programs passed
the value check. All 40 final binaries passed the selected 187 tests.

### Changing only the temporary filename

The pinned [output filename type](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_session/src/config.rs#L1186-L1204)
includes the temporary directory in the stable hash and excludes the
random invocation tag. The second experiment leaves the directory alone.
It reserves an unused tag with an exclusive marker directory, then checks
the entire output directory for possible collisions. An occupied marker,
leftover file or unreadable listing selects rustc's random names. Only the
owner removes its empty marker. Like the other experiments this assumes
a trusted, private target with no outside writers.

We [started with normal naming](results/windows/tuning/tag-probe-control3.jsonl)
and [switched to the tag](results/windows/tuning/tag-probe3.jsonl)
without changing diagnostics. Each of the three compilers kept 254 out of
256 objects **on the first change of layout**. LINK performed three full
links on entry and six incremental updates on the next two edits. Median
preparation time inside the link hook was 193 ms before and 13 ms after.
The earlier directory scan is outside that interval and inside wave time.

With diagnostics off, the first three-worktree commands entering and
leaving tag mode took 6.75 and 6.94 s. Median edited times were
[4.81 s before](results/windows/tuning/tag-control3.jsonl),
[5.46 s with the tag](results/windows/tuning/tag-switch3.jsonl) and
[4.84 s after](results/windows/tuning/tag-return3.jsonl). The tag trial
included a 15.78 s stall. The first two trials used four edits each,
the last used three. The compiler retained its history across the switch,
but the small trial shows no reliable wall-time benefit.

To check a switch, [build the isolated driver](#rebuild-the-compiler-experiment),
prime a normal development link, and keep the same diagnostic flags on
both commands. Changing the diagnostics themselves can invalidate
compiler state. `--object-batch control` selects the same experimental
compiler with its ordinary object handling.

```powershell
python tools/scaling.py prime --root target/sf-scale --count 3 --modes session --incremental-link --object-batch control
python tools/scaling.py run --root target/sf-scale --count 3 --modes session --incremental-link --object-batch control --diagnose --cpu-profile --rounds 1 --first-edit 6560
python tools/scaling.py run --root target/sf-scale --count 3 --modes session --incremental-link --stage-objects tag --diagnose --cpu-profile --rounds 2 --first-edit 6570
```

We restored [ordinary object naming](results/windows/tuning/tag-control10.jsonl)
before switching all ten worktrees to tag mode. The first tagged session
command took 16.53 s. The first Cargo command took 15.49 s. Each trial below
ran five more edited waves with a fresh Cargo control. Use `--count 10
--rounds 5 --modes cargo session --stage-objects tag --incremental-link
--cpu-profile --timeline` without diagnostic flags, then repeat with
`--jobs 5` and an unused edit range.

| Trial | Mode | Wall, s | Job CPU, s | rustc CPU, s | Link CPU, s | Peak private, GiB | Wall total, s | CPU total, s |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Default slots](results/windows/tuning/tag-paired10.jsonl) | Cargo | 15.41 | 116.06 | 81.17 | 21.28 | 11.06 | 78.23 | 577.81 |
| | Session | 9.97 | 91.98 | 79.09 | 5.47 | 10.44 | 49.66 | 461.78 |
| [Five slots](results/windows/tuning/tag-budget10.jsonl) | Cargo | 15.85 | 115.30 | 81.48 | 20.95 | 11.16 | 90.29 | 575.17 |
| | Session | 12.29 | 73.81 | 61.73 | 5.19 | 5.56 | 61.23 | 367.77 |

Skyforge finished first in all ten matched edits. The default-slot run
saved 20% total job CPU but only 1.7% of compiler CPU. The five-slot
run saved 36% of job CPU and 24% of compiler CPU. Its Cargo control
included a 27.59 s stall. All 200 edit checks and all 40 final suites
passed. Both experiments changed the linker configuration in addition
to object handling. These differences cannot be attributed to the
filename change alone.

### Keeping LINK incremental after a module change

The [MSVC incremental linker](https://learn.microsoft.com/en-us/cpp/build/reference/incremental-link-incrementally?view=msvc-170)
can do a full link when an object appears or disappears. Even with a
stable invocation tag, adding a helper to a group changes rustc's hash
of the group members. That changes the temporary object's filename.

The experimental `--stage-objects group` option uses the first constituent
module's name for LINK. The compiler validates the entire working layout
against the completed products. It waits for LLVM to save its products
before renaming the temporary objects. It preserves object contents,
timestamps, argument order, actual unit names and private cache entries.
It checks older inputs against the previous session by file identity.
The normal reservation and timestamp checks still apply. An occupied
destination cannot be replaced.

An ordinary linker error can unwind past rustc's temporary cleanup.
The current driver records file identities for its own reserved link
inputs and checks them again before removing surviving names on unwind.
A killed process can still leave a marker that disables staging.
The compiler checks force a missing native library and then require
a successful staged rebuild. These recovery checks were added after
the initial group and delta measurements.

The `delta` variant keeps a separate copy of the original grouping in the
private session (12,836 bytes for this crate). It renames a temporary
object only if that group now has a different name. The root modules
must match one to one and no destination may coincide with a different
source object. The compiler starts a new naming baseline when the old
one is absent, incomplete or incompatible. No link naming hint is used
for code generation or shared with another worktree.

Three warm checkouts alternately extracted and removed a helper submodule
for six waves. All three runs retained 4,524 of 4,608 objects by file
identity. LINK's messages confirmed all 18 full links in the tag run
and all 36 updates in the other two. Each full link also launched a
second LINK process. Opening commands are separate. Both transitions
between schemes required three full links.

| Temporary naming | Updates | Median wall, s | Job CPU, s | rustc CPU, s | Linker CPU, s | Job reads, MiB | Six waves, s |
|---|---:|---:|---:|---:|---:|---:|---:|
| [Invocation tag](results/windows/tuning/pool256-taglink3.jsonl) | 0 | 5.79 | 23.11 | 16.70 | 2.62 | 1,004 | 34.80 |
| [Group](results/windows/tuning/pool256-groupprobe3.jsonl) | 18 | 5.66 | 22.31 | 17.54 | 0.81 | 130 | 39.84 |
| [Delta](results/windows/tuning/pool256-deltaprobe3.jsonl) | 18 | 5.43 | 21.64 | 17.14 | 0.77 | 131 | 32.95 |

One group wave took 11.70 s. The six-wave total regressed even though
linker CPU fell. Delta reduced the number of temporary renames from 4,608
to nine. Its six edited waves finished in 5.39–5.49 s. These diagnostics
include pass timers and file probes.
To repeat on a prepared root, run `tools/scaling.py run` with `--count
3 --modes session --incremental-link --edit-pattern module --cgu-groups
pool --rounds 6 --diagnose --cpu-profile --timeline`. Keep flags constant
between `--stage-objects tag --first-edit 7380`, `--stage-objects group
--first-edit 7390` and `--stage-objects delta --first-edit 7397`.
Allow an earlier command to warm the diagnostic
configuration and the placement plan.

### Trading concurrency for CPU and memory

In [five alternating rounds](results/windows/tuning/move-limit10.jsonl)
all ten worktrees started together. Only Skyforge limited simultaneous
compilations to five. It also used the experimental incremental link.
The values below are medians, except for the two totals.

| Mode | Wall, s | Job CPU, s | rustc CPU, s | Link CPU, s | Peak private, GiB | Wall total, s | CPU total, s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Cargo | 14.86 | 113.00 | 80.25 | 19.95 | 11.18 | 74.29 | 566.80 |
| Skyforge | 12.87 | 76.44 | 64.77 | 4.88 | 5.55 | 74.59 | 376.38 |

The limited run used 34% less total CPU and about half as much peak
private memory. Skyforge was faster in four rounds. Its 23.16 s second
wave erased the overall wall-time advantage. This is a useful option
when resource contention matters. Use `--modes cargo session --jobs 5
--incremental-link --timeline --cpu-profile` on the ten-worktree
`scaling.py run` command to try it.

With [compact links and the same five compiler slots](results/windows/tuning/eco-compact10.jsonl),
the ten-worktree session used 443.03 CPU seconds across five edits versus
565.80 for unrestricted Cargo. Median peak private memory fell from 11.15
to 5.53 GiB. Compiler CPU per wave fell from 80.66 to 65.66 s and linker
CPU from 21.17 to 15.88 s. Median wall time increased from 14.70 to
15.16 s. Total wall time increased from 74.26 to 79.60 s.

## Separating compilation and linking limits

With ten worktrees, allowing the next compiler to start as soon as an
earlier one reached the linker gave [15.01 s and 99.44 CPU seconds](results/windows/tuning/pipe-limit5.jsonl)
at five compiler and five linker slots. Keeping the compiler slot until
the end of the link gave [14.68 s and 89.06 CPU seconds](results/windows/tuning/ten-heap-both.jsonl).
The prototype also tried [six compilers](results/windows/tuning/pipe-limit6.jsonl)
and [seven compilers](results/windows/tuning/pipe-limit7.jsonl). Median
elapsed times were 14.59 and 14.67 s. Skyforge keeps the simpler scheduler.

With all ten compilers admitted, [five linker slots](results/windows/tuning/pipe-wide10.jsonl)
took 13.02 s. [Ten slots](results/windows/tuning/pipe-all10.jsonl) took
12.90 s, with individual waves from 11.04 to 28.30 s. The prepared Windows
session now starts a broker with up to five link slots, subject to machine
size and explicit overrides.

### Limiting part of the compiler

Ten worktrees started each command together. The experimental
[driver](../patches/rustc/gate.rs) borrowed one of five linker slots for
the selected phase of a warm test compilation. The normal compiler budget
continued to apply. Expansion and analysis acquired the slot during
compiler setup and released it at the corresponding callback. Backend
held it from the beginning of codegen through the join. All three
released it before requesting the normal linker slot. A one-slot test
requires EOF on the first lease before granting another and also checks
recovery after a compiler error.

Both sets of six-wave measurements used read-only rlib mappings and
[the same checkpoint and link policies](scaling.md#combining-read-only-metadata-checkpoints-and-incremental-links)
as the preceding paired runs. The control in each set used the same
driver without a phase limit. The table gives medians in seconds and GiB,
then totals over all edits. Private WS counts sampled resident pages
private to the processes. Commit counts sampled private bytes. The p95
covers individual commands.

| Edit | Phase limited | Wall | p95 | Job CPU | rustc CPU | Private WS | Commit | Total wall | Total CPU |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Module | [Backend](results/windows/tuning/limit256-module-backend.jsonl) | 10.26 | 10.81 | 93.25 | 82.11 | 5.72 | 7.51 | 60.38 | 550.22 |
| Module | [Expansion](results/windows/tuning/limit256-module-expansion.jsonl) | 10.23 | 10.79 | 99.38 | 87.97 | 4.98 | 6.63 | 60.59 | 585.06 |
| Module | [Analysis](results/windows/tuning/limit256-module-analysis.jsonl) | 11.72 | 31.70 | 96.07 | 85.27 | 4.40 | 6.04 | 88.19 | 572.22 |
| Module | [Control](results/windows/tuning/limit256-module-control.jsonl) | 9.52 | 10.43 | 109.59 | 98.50 | 5.98 | 7.78 | 57.17 | 637.75 |
| Function | [Backend](results/windows/tuning/limit256-single-backend.jsonl) | 8.54 | 9.54 | 72.09 | 57.48 | 5.69 | 7.38 | 51.51 | 431.30 |
| Function | [Expansion](results/windows/tuning/limit256-single-expansion.jsonl) | 8.29 | 9.25 | 68.40 | 58.02 | 4.79 | 6.41 | 51.38 | 433.72 |
| Function | [Analysis](results/windows/tuning/limit256-single-analysis.jsonl) | 9.44 | 10.15 | 67.18 | 56.71 | 4.29 | 5.88 | 57.79 | 427.34 |
| Function | [Control](results/windows/tuning/limit256-single-control.jsonl) | 8.00 | 16.63 | 75.98 | 66.37 | 5.76 | 7.46 | 57.23 | 477.78 |

On the module edit, the backend limit saved 13.7% of total CPU and cost
5.6% of total time. Limiting expansion cut private resident memory by
17% with a similar time cost. The analysis limit gave the smallest
resident peak. Its fifth wave took 31.83 s, with two low-CPU periods
totaling 18.75 s. The five longest waits for admission to analysis were
about 3.3 s each during that wave. All had already finished waiting before
the first [long pause](#long-pauses). The timeline does not identify what
blocked progress.

For a function edit the expansion limit cut total CPU by 9.2% and
the median private resident peak by 17%. It cost 0.29 s on median wall
time. Although it finished all six waves 5.85 s sooner, the control's
16.64 s third wave accounts for that difference. Limiting analysis saved
another 0.50 GiB of private resident memory at the cost of 1.15 s per
wave. The control remains the default for latency.

To reproduce, start with all ten worktrees on the module fixture, after
[the combined trials](scaling.md#combining-read-only-metadata-checkpoints-and-incremental-links).
Use the following sequence to include each transition in the opening
command. The actual lease times are in `phase_limits`, in microseconds.

```powershell
$base = 'tools/scaling.py','run','--root','target/sf-scale','--count','10','--rounds','6',
        '--modes','session','--timeline','--cpu-profile','--graph-writes','checkpoint',
        '--incremental-link','--metadata-view','read'
$first = 7876
foreach ($edit in 'module','single') {
    $workload = if ($edit -eq 'module') {
        '--stage-objects','journal','--object-batch','overlap','--cgu-groups','pool','--edit-pattern','module'
    } else {
        '--stage-objects','digest','--object-batch','fused'
    }
    foreach ($phase in 'backend','expansion','analysis','control') {
        $setting = @()
        if ($phase -ne 'control') { $setting = '--phase-limit',$phase }
        python @base @workload @setting --first-edit $first > "limit256-$edit-$phase.jsonl"
        if ($LASTEXITCODE) { throw "Failed $edit $phase" }
        $first += 7
    }
}
```

## Sharing simultaneous registry checks

Only sessions validating identical registry inputs at the same time can
join a check. Every session still validates its private inputs. The table
compares independent checks with shared checks on the same targets. Reads
are logical transfer counts for the whole job, including reads unrelated
to validation.

| Worktrees | Check | Edit, s | Cargo CPU, s | Read, MiB | Unchanged, s | Unchanged job CPU, s |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 3 | [Independent](results/windows/tuning/batch-local3.jsonl) | 5.27 | 1.20 | 734 | 0.46 | 1.27 |
| 3 | [Shared](results/windows/tuning/batch-share3.jsonl) | 5.33 | 1.08 | 670 | 0.39 | 0.94 |
| 5 | [Independent](results/windows/tuning/batch-local5.jsonl) | 7.18 | 2.30 | 826 | 0.80 | 3.56 |
| 5 | [Shared](results/windows/tuning/batch-share5.jsonl) | 6.87 | 1.67 | 697 | 0.69 | 2.72 |
| 10 | [Independent](results/windows/tuning/batch-local10.jsonl) | 12.54 | 7.33 | 1,651 | 1.60 | 10.52 |
| 10 | [Shared](results/windows/tuning/batch-share10.jsonl) | 13.53 | 5.34 | 1,362 | 1.29 | 7.50 |

At ten worktrees, 23 of 30 edited requests joined a peer. Three led a
check and four checked locally. This reduced Cargo CPU and reads at
every width. Edited wall times worsened at three and ten. One ten-way
shared wave took 29.85 s. The default enables this for large input sets
on Windows x64 MSVC. Set `SKYFORGE_BATCH_VALIDATION=0` to opt out.

At ten worktrees, [limiting all concurrent compilers to five](results/windows/tuning/batch-economy10.jsonl)
reduced median peak private memory from 10.52 to 5.50 GiB and job CPU
from 105.72 to 86.28 s. Median wall time rose from 13.53 to 14.82 s.
Use `SKYFORGE_JOBS=5` when that tradeoff is appropriate.

## Registry code generation on a new copy

This separate experiment used one new Cargo copy at a time. It asked if
the [registry codegen path](driver.md#experimental-registry-codegen)
could help even on dependencies that load procedural macros. Each arm
started with empty compiler stores, built a seed, built a second copy
and edited that second copy. Both used the standard registry cache.
All eight commands produced executables that passed 187 tests outside
timing. Each value is one observation.

| Wave | Setting | Wall, s | CPU, s | rustc CPU, s | C/C++ CPU, s | Peak private, GiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Cold | [Default](results/windows/tuning/cargo-cpu-control-no-run.jsonl) | 105.29 | 1,389.41 | 939.20 | 403.58 | 2.86 |
| Cold | [Registry CGUs](results/windows/tuning/cargo-cpu-cgu.jsonl) | 109.97 | 1,440.69 | 982.27 | 407.14 | 2.80 |
| New copy | Default | 90.31 | 1,211.30 | 758.75 | 410.17 | 2.94 |
| New copy | Registry CGUs | 89.59 | 1,185.33 | 722.64 | 413.86 | 2.93 |
| Warm edit | Default | 4.43 | 5.17 | 4.17 | 0 | 1.10 |
| Warm edit | Registry CGUs | 4.48 | 5.30 | 4.25 | 0 | 1.08 |

Both new copies reused 176 verified registry libraries. With the
experiment enabled, 47 of 69 eligible compiler invocations also found
verified incremental directories. The trace recorded 592 reused objects
by identity. The extra cost of the initial build exceeded the CPU
reduction on the next copy. The warm edit never requested a registry
compile. The switch stays off.

Use the same toolchain and Python environment as the
[main comparison](scaling.md#reproduce). Repeat this command with
`--registry-cgu` appended for the second arm.

```powershell
python tools/compare.py cargo --profile incremental --agents 1 --cold 1 --rounds 1 --modes session --no-run --cpu-profile --scratch-dir $HOME
```

## Drive queues during simultaneous edits

This [paired comparison](results/windows/tuning/drive256-pair10.jsonl)
uses ten warmed worktrees at once, the same six function edits per mode
and `cargo test --release --offline --locked -p cargo --lib --no-run`.
The harness alternated the order, checked the changed code after each
wave and ran all 187 tests in each final executable outside the timer.
The experimental session uses deferred checkpoints and **development
linking**. Use ordinary release builds for production validation.

| Mode | Median wave s | Total wall s | Job CPU s | Compiler CPU s | LINK CPU s | Peak private resident GiB | Peak private commit GiB | Unchanged s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Unrestricted Cargo | 11.89 | 71.41 | 611.20 | 454.58 | 94.33 | 6.70 | 11.10 | 3.21 |
| Skyforge | 6.56 | 40.69 | 395.80 | 342.39 | 18.48 | 5.34 | 6.70 | 0.71 |

CPU and total wall columns sum six edits. Memory peaks and unchanged
times are medians. Per-checkout latency p50/p95/p99 was
11.83/12.12/12.17 s for Cargo and 6.32/8.13/8.15 s for Skyforge.
The last Skyforge wave published a complete checkpoint and took 8.15 s.
Idle sessions held 450 MiB of private commit in aggregate before
shutdown. Separate opening waves took 47.29 and 12.28 s. These reused
existing targets with different histories, so their ratio is
unsuitable for comparing cold starts.

Median wave speedup was **1.81×**. Across the six edits, native object
staging made 2,600 links and copied zero bytes. It still took 77 ms per
compiler at the median, overlapping other work. Median CPU per wave
after root parsing through expansion was 24.16 s and analysis added
14.43 s. A 10× wall target here is 1.19 s, or at most 28.54 CPU seconds
at full use of all 24 logical processors. Reaching it would require
cutting compiler work even with instantaneous linking and file setup.

The new `--disk-profile` switch samples Windows
[logical-drive and memory counters](https://learn.microsoft.com/en-us/windows/win32/api/pdh/nf-pdh-pdhaddenglishcounterw)
every 250 ms on the existing timeline. All target directories must
use one local drive letter. The first sample is a baseline. Rates
and average latencies describe intervals between collections. The
query is created before the wave. Subsequent samples took a median
0.20–0.22 ms, with a maximum of 0.58 ms in the edited waves.

| Mode | Median of peak interval-average queue | Median of peak average read ms | Median of peak average write ms | Job read MiB | Job written MiB |
|---|---:|---:|---:|---:|---:|
| Cargo | 4.92 | 2.13 | 0.74 | 1,049 | 1,438 |
| Skyforge | 0.18 | 0.92 | 0.33 | 419 | 1,084 |

All drive counters include other processes. In Cargo's fifth edit,
an interval averaged 109 ms per write while the build Job reported
no writes in that interval. The whole wave took 11.96 s. Neither a
slow drive interval nor the Job's logical transfers identify the
source of a stall. Job writes include the deferred graph stream to the
null device. Physical drive writes can also lag the process.

Use a [prepared root](scaling.md#reproduce) with warm targets.

```powershell
python tools/build_experiment.py --bitcode --query-view
$drive = 'tools/scaling.py','run','--root','target/sf-scale','--modes','cargo','session',
         '--count','10','--rounds','6','--cpu-profile','--timeline','--disk-profile',
         '--graph-writes','checkpoint','--incremental-link','--object-batch','retain',
         '--stage-objects','digest','--metadata-view','read','--phase-profile',
         '--compact-resolver','--release-graph','--borrow-bitcode','--checkpoint-interval','6',
         '--input-io','--stream-driver','--batch-driver','--input-waits',
         '--graph-read','read','--query-view','read'
python @drive --first-edit 9065 > target/drive256-pair10.jsonl
```

## Long pauses

In the [interactive report](scaling.md#reproduce), select a flagged wave
to see the intervals shaded in the relevant mode's color. These markers
require the whole Windows Job to use less than half of one logical CPU
on average in each successive sampling interval for at least two
seconds. Gaps over 750 ms break the sequence. Opening and edited waves
recorded with `--timeline` can show markers. They identify low activity, with no
adjustment to time or resource totals. Select **First edit on entry**
to inspect the cost of starting each session. When the observations
are complete, the report counts top-level linker processes present for
the entire highlighted interval. A live process can be waiting.

Examples include the last [mixed Skyforge edit](scaling.md#one-module-change-in-ten-worktrees),
the last [ten-way Cargo module edit](results/windows/tuning/module256-wide10.jsonl)
and the second [ten-way sccache edit with 64 units](results/windows/tuning/unit64-wide10.jsonl).
The observed intervals lasted 10.74, 3.13 and 2.89 s respectively. The
data do not isolate one wrapper, scheduler or storage operation.

A [ten-worktree trace](results/windows/tuning/ten-resources.jsonl) took
15.30 s on the first edit and 27.60 s on the second. The slower wave used
132.89 CPU seconds versus 140.98 on the faster wave. About 8 to 19 seconds
into the slower wave, progress across the build processes almost stopped.
Most logical CPUs were idle. Host write throughput rose when the build
resumed. This is consistent with an I/O stall. The counters cannot establish
which request or process caused it. The system drive was nearly full during
these trials. No security or operating system settings were changed.

After recovering 9.57 GiB from finished release targets, a
[four-round repeat](results/windows/tuning/post-cleanup10.jsonl) with
timelines showed the same effect. Median wall time was 15.08 s for Cargo
and 12.91 s for Skyforge. Total wall time was 62.12 and 62.86 s, and
total CPU time was 468.27 and 430.67 s respectively. The slowest session
wave took 24.49 s. Even that wave had at least 8.9 GiB of available RAM
at the sampled points. The build processes used almost no CPU from
roughly 11 to 22 seconds into the wave. This is a machine-wide
observation on one host. Freeing some space did not eliminate the pauses.

Where available, `host_reads` and `host_writes` count operations across
the whole host. The two `host_*_time_raw` fields retain psutil's counter
units. [Windows psutil 7.1.3](https://github.com/giampaolo/psutil/blob/release-7.1.3/psutil/arch/windows/disk.c#L171-L172)
divides the system times by 10,000,000. The fields were relabeled in
the five-slot trial to avoid interpreting these values as milliseconds.
They are separate from the Job CPU and wall clocks.
