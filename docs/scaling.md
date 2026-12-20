# Concurrent warm release builds

For Linux results, setup and cgroup measurements, see the
[Linux benchmark report](linux.md).

How long does it take for the **last linked test executable** to be ready when several builds start together? This benchmark runs 3, 5 and 10 concurrent builds of [Cargo at 3acc79c](https://github.com/rust-lang/cargo/tree/3acc79c0c841844675bc53a605922dbfc441e750). Each build gets a separate Git worktree and a distinct source edit.

```text
cargo test --release --offline --locked -p cargo --lib --no-run
```

The command selects Cargo's library test target. Each worktree has a private, fully warmed target directory for each of three modes. Plain Cargo and Cargo with sccache use the toolchain's normal job limits. Skyforge uses `skyforge session test` with the same flags. All three set `CARGO_BUILD_INCREMENTAL=true`. This enables incremental release builds and avoids sccache rejecting `CARGO_INCREMENTAL=1`. The project configuration, including its checkout-specific environment variable, is unchanged.

## Keeping checkpoint files in place on function edits

The [Windows development preset](driver.md#trying-development-links-on-windows)
now uses [guarded reads and checkpoint rotation](tuning.md#keeping-validated-names-on-full-saves)
on eligible test builds. This measures the combined configuration against
freshly timed controls. All three modes used 256 local codegen units.
Each worktree changed the same function differently. The server and
targets were warm. Every sixth edit included a complete checkpoint.

These are medians for six waves, excluding the separate opening and
unchanged requests. Wall measures the last completion in a wave. The
percentiles pool all individual worktree latencies. Private WS and
commit are the medians of the sampled wave peaks. All times are seconds.

| Trees | Mode | Wall | p50 | p95 | p99 | Private WS GiB | Commit GiB |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [3](results/windows/tuning/rotation256-wide3.jsonl) | Cargo | 6.00 | 5.80 | 6.01 | 6.01 | 1.97 | 3.30 |
| | sccache | 6.03 | 5.92 | 6.14 | 6.14 | 1.98 | 3.31 |
| | Skyforge | 3.75 | 3.71 | 4.08 | 4.08 | 1.66 | 1.82 |
| [5](results/windows/tuning/rotation256-wide5.jsonl) | Cargo | 7.72 | 7.51 | 7.83 | 7.84 | 3.37 | 5.59 |
| | sccache | 7.67 | 7.53 | 7.96 | 7.97 | 3.39 | 5.62 |
| | Skyforge | 4.73 | 4.69 | 4.91 | 4.91 | 2.69 | 2.95 |
| [10](results/windows/tuning/rotation256-wide10.jsonl) | Cargo | 12.11 | 11.93 | 21.59 | 21.86 | 6.68 | 11.05 |
| | sccache | 12.20 | 12.04 | 12.20 | 12.34 | 6.68 | 11.09 |
| | Skyforge | 6.74 | 6.60 | 7.57 | 7.60 | 5.26 | 5.76 |

Each row also has one opening wave with its own edit, timed separately
in the first column below. The remaining columns total six edited waves.
CPU measurements include time in the kernel. Job CPU includes the
compiler, Cargo, the external linker and other descendants. Short-lived
processes can be missing from the per-tool breakdown.

| Trees | Mode | Open wall s | Six edits s | Job CPU s | rustc CPU s | Cargo CPU s | Link CPU s |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | Cargo | 6.19 | 35.71 | 110.69 | 82.80 | 11.03 | 14.58 |
| | sccache | 9.08 | 36.22 | 113.55 | 85.47 | 10.88 | 14.70 |
| | Skyforge | 6.17 | 22.79 | 71.06 | 59.31 | 6.50 | 4.64 |
| 5 | Cargo | 7.93 | 46.05 | 229.50 | 176.25 | 19.95 | 29.50 |
| | sccache | 8.29 | 45.85 | 231.88 | 177.67 | 19.50 | 29.45 |
| | Skyforge | 7.88 | 28.59 | 147.50 | 123.48 | 12.91 | 9.31 |
| 10 | Cargo | 13.39 | 82.66 | 617.16 | 461.28 | 55.25 | 89.66 |
| | sccache | 13.84 | 73.04 | 623.53 | 461.64 | 54.02 | 93.22 |
| | Skyforge | 14.22 | 41.33 | 396.11 | 331.92 | 38.94 | 20.41 |

Median speedups over Cargo were **1.60×, 1.63× and 1.80×**. All three
widths used about 36% less total Job CPU. At ten worktrees the compiler
used 28% less CPU and the linker used 77% less. Keeping ten sessions open
cost about 446 MiB of private commitment between requests. The benchmark
extends the idle timeout. All 324 edited executables passed the individual
value check. Each of 54 final executables passed all 187 selected tests.
sccache marked all 108 edited requests non-cacheable. This comparison
says little about the value of caching cold dependency builds.

The sixth ten-way Cargo wave took 21.86 s. Two intervals totaling
6.11 s accounted for 0.188 Job CPU seconds. The highest sampled average
write latency was 4.39 s on the logical drive, which includes other
processes and delayed writes. The drive had about 3.3 GiB free between
waves. Those counters cannot establish a cause. The table includes
this wave. The medians over the first five waves alone were 12.09 s
for Cargo, 12.19 s for sccache and 6.73 s for Skyforge.

After freeing the ten sccache target directories and re-priming both
remaining modes, the [ten-way repeat](results/windows/tuning/rotation256-pair10.jsonl)
had about 12.9 GiB free. No edited wave met the report's long-pause
criterion. Medians were 11.93 s for Cargo and 6.89 s for Skyforge, a
**1.73× speedup**. The six edits took 71.79 and 40.98 s. Job CPU fell
from 620.97 to 386.70 s, compiler CPU from 462.95 to 329.69 s and
median peak private resident memory from 6.71 to 5.30 GiB. Opening
the ten sessions and building the first change still took 12.43 s
versus 11.80 s for Cargo. All 20 final test binaries passed.

**What was actually copied?** Across the ten-way edits the native
adapter copied zero object bytes, created 60 hardlinks, used 15,180
existing linker names and hashed 838 MiB. That includes 990 second
checks per wave when a retained object had the same contents as the
selected one under a different file ID. On the sixth wave the ten
compilers kept 2,540 native names and 2,550 bitcode names in place and
moved 60 fresh files. These step counts overlap. The full save took
7.60 s. The other five took 6.56–6.97 s. Median Job transfers still
totaled 421 MiB of reads and 1,084 MiB of writes per wave, including
cached I/O and writes to the null device.

The [storage snapshot](results/windows/tuning/rotation256-storage.jsonl)
found 5,120 retired filenames totaling 224 MiB. Only 760 KiB of file
data was exclusively allocated to the retired directories. This excludes
directory and filesystem metadata. Total distinct target file lengths
were 10.16 GB with both controls and 11.13 GB with Skyforge. The larger
test images and private MSVC linker databases are still a cost. These
targets and shared caches have been used by earlier experiments.

Finishing ten times faster than Cargo's ten-way median would take 1.21 s.
Even perfect use of 24 logical CPUs allows only 29.05 CPU seconds.
The measured median from root parsing through expansion and analysis
was 38.89 process CPU seconds across ten compilers. Eliminating every
remaining copy in the backend could not close this gap. See the
[reproduction commands](#retained-objects-and-stable-linker-filenames)
and [compiler profile](tuning.md#separating-the-calling-thread-from-backend-work).

## Stable linker filenames on module edits

When each worktree added or removed a private helper module,
[the slots experiment](#retained-objects-and-stable-linker-filenames)
finished a median wave **3.10×, 3.66× and 4.57×** faster than
unrestricted incremental Cargo. CPU use across all six edits fell
by factors of 13.19, 10.84 and 8.50. At ten worktrees the 10× goal would require
finishing in 3.93 s.

This edit changes how rustc partitions code. All 18 opening builds
read a compatible layout from a warm donor. Skyforge held the existing
groups steady as it placed new items with their callers. On the ten
worktrees, rustc selected 15,017 ThinLTO work products for reuse and
343 for optimization across six edits. The adapter retained 14,927
linker inputs, including 351 new hardlink names, and borrowed 12,680
pre-LTO bitcode files during 50 deferrals. The remaining ten compilations
saved full checkpoints. These counts describe separate steps and overlap.
The [isolated LINK trace](tuning.md#keeping-a-linker-filename-when-the-object-changes)
checks for full relinks. The timed builds used normal LINK verbosity.

Median seconds and GiB per edited wave. CPU columns are measured process
times. Job CPU includes all descendants. Private WS is the sampled peak
of resident private pages. Commit is the sampled peak of private bytes.
Job peak is the Windows Job high-water mark across the entire arm,
including opening and unchanged requests.

| Trees | Mode | Wall | Job CPU | rustc CPU | Cargo CPU | Link CPU | Private WS | Commit | Job peak |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [3](results/windows/tuning/slots256-wide3.jsonl) | Cargo | 14.64 | 199.05 | 194.11 | 1.75 | 2.62 | 2.31 | 3.61 | 3.80 |
|  | sccache | 14.63 | 199.45 | 194.82 | 1.75 | 2.65 | 2.33 | 3.61 | 3.81 |
|  | Skyforge | 4.73 | 15.14 | 13.33 | 1.01 | 0.76 | 1.76 | 2.28 | 2.43 |
| [5](results/windows/tuning/slots256-wide5.jsonl) | Cargo | 21.91 | 344.23 | 335.09 | 3.34 | 5.09 | 3.77 | 5.92 | 6.04 |
|  | sccache | 22.04 | 345.66 | 336.56 | 3.31 | 5.05 | 3.77 | 5.89 | 6.13 |
|  | Skyforge | 5.99 | 33.12 | 29.09 | 2.00 | 1.62 | 2.82 | 3.70 | 4.00 |
| [10](results/windows/tuning/slots256-wide10.jsonl) | Cargo | 39.31 | 721.93 | 694.80 | 9.01 | 15.23 | 7.23 | 11.58 | 12.77 |
|  | sccache | 39.28 | 723.47 | 695.33 | 8.95 | 15.41 | 7.33 | 11.66 | 11.83 |
|  | Skyforge | 8.60 | 86.18 | 74.58 | 6.47 | 4.08 | 5.44 | 7.17 | 7.67 |

Opening is a separate edit on warm targets with new processes. Percentiles
pool individual commands in the next six edits. Unchanged is the median
wave immediately after an edit. Totals cover those six edits only, in
seconds. Retained is median private commitment between requests in MiB.

| Trees | Mode | Opening | p50 | p95 | p99 | Unchanged | Wall total | CPU total | rustc total | Retained |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | Cargo | 15.06 | 13.94 | 15.53 | 15.53 | 1.11 | 88.78 | 1193.91 | 1165.31 | 0.00 |
|  | sccache | 15.22 | 13.94 | 15.00 | 15.00 | 1.11 | 88.01 | 1196.70 | 1167.84 | 7.22 |
|  | Skyforge | 9.90 | 4.44 | 5.06 | 5.06 | 0.38 | 27.48 | 90.50 | 79.09 | 136.52 |
| 5 | Cargo | 22.42 | 21.32 | 27.38 | 27.39 | 1.64 | 136.82 | 2070.02 | 2014.59 | 0.00 |
|  | sccache | 22.62 | 21.08 | 22.35 | 22.35 | 1.64 | 132.11 | 2076.22 | 2019.39 | 7.24 |
|  | Skyforge | 13.45 | 5.45 | 6.20 | 6.26 | 0.44 | 34.36 | 190.88 | 167.27 | 225.38 |
| 10 | Cargo | 39.76 | 37.98 | 39.32 | 39.41 | 3.12 | 234.70 | 4334.70 | 4167.48 | 0.00 |
|  | sccache | 40.40 | 38.06 | 39.54 | 40.09 | 3.15 | 236.11 | 4351.53 | 4176.80 | 8.23 |
|  | Skyforge | 22.04 | 8.06 | 14.92 | 15.16 | 0.71 | 56.59 | 510.11 | 441.25 | 433.07 |

The first ten-way Skyforge edit took 15.17 s. During the first 6.56 s
the whole Job used just 0.23 CPU seconds. All ten sessions spent
6.96–7.00 s in preparation and the first rustc process appeared
after 7.46 s. That pause happened before compiler object staging.
The other edits took 7.93, 8.45, 7.42, 8.87 and 8.74 s. Including the opening edit gives
274.46 s for Cargo, 276.51 s for sccache and 78.63 s for Skyforge.
Per compiler the median interval from root parsing to expansion was
2.53 s and the next interval through analysis was 1.61 s. The median
span from the first to the last batched materialization task was
only 90 ms. These timings can overlap other work. Eliminating all
the remaining object staging alone cannot account for the gap to 10×.

The [storage snapshot](results/windows/tuning/slots256-storage.jsonl)
includes files from earlier experiments on these targets. With ten
worktrees, unique bytes across the target directories totaled 10.16 GB
for Cargo and 11.13 GB for Skyforge. Each Skyforge executable was
about 29.16 MiB versus 10.60 MiB for Cargo and had a private linker
database of about 52.57 MiB. Median Job reads and writes per wave
were 434 and 1,091 MiB for Skyforge versus 2,453 and 1,540 MiB
for Cargo. These include cached I/O.

The 324 timed edits passed a separate value check and all 54 final
test executables passed the same 187 tests. The 108 sccache requests
for the changed crate were uncacheable. These Windows 11 runs use
Rust 1.100.1, sccache 0.18.0 and the same development-only linker
tradeoffs as the [function comparison](#retained-objects-on-function-edits).

**Measurement quality.** The initial ten-way comparison missed a
linker after a 10.79 s sampling gap in the last sccache edit. The
report rejected that file. We repeated all three arms at width ten
after changing [the sampler](#reading-the-data) and kept every wave
of the repeat. Its longest gap during a timed edit was 88.4 ms.
The three- and five-way controls retain the original sampler and have
gaps up to 3.92 s. Their sampled memory peaks may be low. The Job
high-water marks and total CPU do not rely on catching the peak
in a sample.

## Retained objects on function edits

On Windows 11 with 24 logical CPUs and 32 GB RAM, the [retained
experiment](#retained-objects-and-stable-linker-filenames) finished
a median warm wave **1.54×, 1.66× and 1.79×** faster than unrestricted
incremental Cargo at 3, 5 and 10 worktrees. Each worktree changed a
function to return a different result. The [regular session](#updated-measurements)
has a separate comparison below.

These runs use Rust 1.100.1 and sccache 0.18.0. Only Skyforge uses
a custom rustc build, a complete checkpoint every sixth edit, persistent
object names and incremental MSVC linking. **Development linking changes
the output.** It disables dead-code removal and identical code folding
and roughly triples the test executable size. Use normal release builds
for production validation.

Median seconds and GiB per edited wave. CPU columns are measured process
times. Job CPU includes all descendants. Private WS is the sampled peak
of resident private pages. Commit is the sampled peak of private bytes.
Job peak is the Windows Job high-water mark across the entire arm,
including opening and unchanged requests.

| Trees | Mode | Wall | Job CPU | rustc CPU | Cargo CPU | Link CPU | Private WS | Commit | Job peak |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [3](results/windows/tuning/retained256-wide3.jsonl) | Cargo | 5.53 | 19.22 | 14.59 | 1.75 | 2.53 | 2.07 | 3.41 | 3.45 |
|  | sccache | 5.60 | 19.40 | 14.79 | 1.73 | 2.46 | 2.08 | 3.42 | 3.46 |
|  | Skyforge | 3.58 | 11.23 | 9.42 | 0.99 | 0.75 | 1.64 | 2.15 | 2.36 |
| [5](results/windows/tuning/retained256-wide5.jsonl) | Cargo | 7.64 | 37.59 | 28.95 | 3.27 | 4.82 | 3.35 | 5.57 | 5.62 |
|  | sccache | 7.76 | 38.07 | 29.02 | 3.23 | 4.90 | 3.36 | 5.59 | 5.67 |
|  | Skyforge | 4.61 | 23.84 | 20.00 | 1.95 | 1.49 | 2.79 | 3.64 | 3.85 |
| [10](results/windows/tuning/retained256-wide10.jsonl) | Cargo | 11.99 | 103.38 | 76.27 | 9.21 | 16.10 | 6.70 | 11.08 | 11.26 |
|  | sccache | 12.26 | 104.91 | 77.33 | 8.84 | 16.45 | 6.59 | 11.03 | 11.20 |
|  | Skyforge | 6.69 | 64.59 | 54.02 | 6.09 | 3.22 | 5.29 | 6.99 | 7.38 |

Opening is a separate edit on warm targets with new processes. Percentiles
pool individual commands in the next six edits. Unchanged is the median
wave immediately after an edit. Totals cover those six edits only, in
seconds. Retained is median private commitment between requests in MiB.

| Trees | Mode | Opening | p50 | p95 | p99 | Unchanged | Wall total | CPU total | rustc total | Retained |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | Cargo | 6.25 | 5.51 | 5.62 | 5.62 | 1.08 | 33.24 | 114.89 | 87.39 | 0.00 |
|  | sccache | 6.17 | 5.56 | 5.78 | 5.78 | 1.09 | 33.75 | 115.44 | 87.94 | 7.27 |
|  | Skyforge | 6.29 | 3.55 | 4.06 | 4.06 | 0.37 | 21.88 | 70.42 | 59.38 | 136.28 |
| 5 | Cargo | 8.28 | 7.46 | 7.92 | 7.92 | 1.60 | 46.13 | 226.58 | 173.84 | 0.00 |
|  | sccache | 8.18 | 7.50 | 7.90 | 7.91 | 1.60 | 46.32 | 228.78 | 174.20 | 7.69 |
|  | Skyforge | 8.40 | 4.57 | 5.27 | 5.28 | 0.45 | 28.40 | 148.94 | 126.30 | 226.25 |
| 10 | Cargo | 13.66 | 11.88 | 12.50 | 12.67 | 3.07 | 73.12 | 626.14 | 462.22 | 0.00 |
|  | sccache | 13.57 | 12.10 | 12.40 | 12.47 | 3.06 | 73.32 | 629.27 | 463.73 | 9.16 |
|  | Skyforge | 23.73 | 6.55 | 8.26 | 8.28 | 0.73 | 41.68 | 406.97 | 344.62 | 447.45 |

The ten-worktree Skyforge waves took 6.84, 6.57, 6.61, 6.65, 6.73 and
8.28 s. The last wave saved a full checkpoint. Total CPU fell **35%**
and median peak private resident memory fell **21%** versus Cargo.
Integrated private working set fell from 226.51 to 120.49 GiB·s over
the six waves. Windows Job logical reads and writes per median wave
fell from 1,049 and 1,438 MiB to 476 and 1,084 MiB. These counts
include cached I/O. See the [measurement details](#reading-the-data).

**Opening was slower.** At ten worktrees the first five links took
about nine to ten seconds while the next five compilers waited for
slots. The job used 0.48 CPU seconds in a 4.62 s interval inside this
stall. Its cause is unknown. Including that command plus all six
edits gives 86.78 s for Cargo, 86.88 s for sccache and 65.41 s for
Skyforge. After each wave the ten sessions kept about 447 MiB
committed until shutdown.

All 324 timed edits passed the separate value check. Each of the
54 final executables passed the same 187 tests. All 108 sccache
requests for the edited crate were uncacheable. The [storage
scan](results/windows/tuning/retained256-storage.jsonl) counted
10.36 GB logical and 10.16 GB unique for Cargo targets, and
11.38 GB logical and 11.12 GB unique for Skyforge targets. The
separate caches include earlier runs. Avoiding copies did not offset
the extra linker storage.

### How much is left after avoiding copies?

Across the 60 ten-way Skyforge edits, LINK reused 15,180 existing
object names. Of those, 5,940 needed a content comparison across
different file identities. On the 50 edits that deferred publication,
the backend used 12,750 [original ThinLTO inputs](tuning.md#using-the-original-thinlto-bitcode)
directly. These are input counts. They do not measure CPU savings.

The median object preparation span was **85 ms per compiler**.
The medians from parsing through expansion and from expansion through
analysis were 2.50 s and 1.45 s respectively. Combined, those two
intervals consumed a median **38.07 CPU seconds** per ten-way wave.
A 10× result here would allow 1.20 s for the whole wave, at most
28.8 CPU seconds even with all 24 threads busy. That requires avoiding
substantial compiler frontend work as well.

## Updated measurements

On Windows 11 with an i9-12900K, 24 logical CPUs and 32 GB RAM, the
prepared session finished a typical edited wave **16–18% sooner** than
unrestricted Cargo. **Two long stalls erased the gain at ten worktrees**
when summing all six waves. The warm-edit target of 10× remains far away.

All three modes used Rust 1.100.1. This run used the same Skyforge
executables across all widths. It includes the [scheduler, memory and
validation changes](tuning.md). The table gives medians over six edited
waves. Each CPU column uses seconds summed across the worktrees.
The peak is sampled private memory. The unchanged column times an
additional no-edit wave after each edit. Ratios compare edited wall time
with plain Cargo at the same width.

| Worktrees | Mode | Wall, s | CPU, s | rustc CPU, s | Cargo CPU, s | Link CPU, s | Peak, GiB | Unchanged, s | Speedup |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [3](results/windows/warm-3.jsonl) | Cargo | 6.44 | 20.29 | 14.21 | 2.23 | 3.50 | 3.40 | 1.29 | 1.00× |
| | sccache | 6.49 | 20.82 | 14.84 | 2.07 | 3.40 | 3.40 | 1.33 | 0.99× |
| | Skyforge | 5.38 | 18.53 | 13.85 | 1.01 | 3.39 | 3.20 | 0.40 | 1.20× |
| [5](results/windows/warm-5.jsonl) | Cargo | 8.92 | 42.91 | 30.70 | 3.94 | 7.57 | 5.65 | 1.98 | 1.00× |
| | sccache | 9.05 | 42.93 | 30.90 | 3.84 | 7.67 | 5.65 | 1.99 | 0.99× |
| | Skyforge | 7.33 | 40.98 | 31.01 | 2.00 | 7.77 | 5.26 | 0.58 | 1.22× |
| [10](results/windows/warm-10.jsonl) | Cargo | 15.77 | 112.89 | 79.54 | 10.26 | 20.92 | 11.04 | 3.84 | 1.00× |
| | sccache | 15.78 | 113.24 | 79.54 | 10.07 | 21.61 | 11.09 | 3.88 | 1.00× |
| | Skyforge | 13.20 | 108.40 | 80.91 | 5.61 | 20.21 | 10.34 | 1.34 | 1.19× |

All 324 timed edits invoked rustc exactly once per worktree. All 108
sccache edit requests were uncacheable. Skyforge retained the validated
406-unit graph on every repeat. In 90 of the 108 edited session requests,
a simultaneous peer checked the common registry inputs. The local inputs
and Cargo freshness checks still ran in every worktree. Every edit passed
the value check. All 54 final executables passed the same 186 upstream
tests and one added check outside timing.

### Variability and memory between requests

The first column of timings covers one edited wave on already primed
targets, including session startup. Percentiles pool individual worktree
commands across the next six edited waves. Wall totals sum those six wave
durations. Peak working set and retained private memory are medians across
those waves. Retained memory is measured before idle shutdown.

| Worktrees | Mode | First, s | p50, s | p95, s | p99, s | Wall total, s | Peak working set, GiB | Retained, MiB |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | Cargo | 6.99 | 6.41 | 6.77 | 6.77 | 38.81 | 2.51 | 0 |
| | sccache | 7.43 | 6.45 | 6.66 | 6.66 | 39.11 | 2.56 | 7 |
| | Skyforge | 6.92 | 5.32 | 5.54 | 5.54 | 32.39 | 2.34 | 136 |
| 5 | Cargo | 16.68 | 8.91 | 9.07 | 9.08 | 53.62 | 4.17 | 0 |
| | sccache | 13.13 | 8.99 | 9.47 | 9.53 | 54.67 | 4.23 | 7 |
| | Skyforge | 9.74 | 7.22 | 7.74 | 7.74 | 44.27 | 3.85 | 224 |
| 10 | Cargo | 24.43 | 15.05 | 16.92 | 17.83 | 96.13 | 8.02 | 0 |
| | sccache | 23.64 | 15.15 | 16.27 | 16.69 | 94.87 | 8.19 | 7 |
| | Skyforge | 17.93 | 12.25 | 24.49 | 24.53 | 99.19 | 7.38 | 428 |

Skyforge won all six matched rounds at three and five worktrees, and
four of six at ten. The slower ten-way Skyforge waves took 24.53 and
23.60 s. The host recorded over 330 idle CPU seconds in each. Even
including those waits, the six ten-worktree waves used 647.22 CPU seconds
in total, versus 678.81 for Cargo and 682.69 with sccache. Rustc alone
used 486.95 seconds with Skyforge and 475.81 with Cargo.

### Where the gain came from

At five worktrees the median first compiler start moved from 2.08 s
after dispatch to 0.43 s. From the first compiler start to the first
linker start took 5.32 s in Cargo and 5.33 s in Skyforge. At ten, the
first compiler start moved from 4.18 s to 0.63 s. From the first link
start through the last link exit took 2.96 s in Cargo and 4.58 s in
Skyforge. These intervals can overlap other work.

At three worktrees, a 10× result would allow only 0.64 s from dispatch
until the last executable is ready. The [compiler trace](tuning.md#cpu-inside-the-compiler)
already spent 1.63 s per compiler through expansion. Even removing the
entire Cargo startup and external link would leave too much work at the
current compiler speeds.

The [storage scan](results/windows/warm-storage.jsonl) after these runs
found 9.46 GiB of unique target files for Cargo, 9.46 GiB for sccache
and 9.45 GiB for Skyforge. The separate sccache and Skyforge caches
held another 1.65 and 0.71 GiB respectively. This setup keeps the
workspace's artifacts private. Reusing the prepared graph did little
to reduce target storage. The caches also include priming and earlier
experiments on these targets.

## Periodic checkpoints with compact links

This rerun uses the same single-function edits. In Skyforge, the
[isolated compiler](tuning.md#saving-a-complete-session-less-often)
batches the copies selected by LLVM and saves a full incremental
session every third edit. Rustc validates the last complete session,
compiles the change and links a new executable every time. Both
controls retain their normal job limits. These are experimental results.

Times are in seconds. Wall, CPU and peak private memory are medians
over six synchronized waves. The p95 covers individual commands.
The last column includes all six wave durations.

| Worktrees | Mode | Wall | Job CPU | rustc CPU | Linker CPU | Private GiB | p95 | Wall total |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| [3](results/windows/tuning/checkpoint256-wide3.jsonl) | Cargo | 5.97 | 20.32 | 15.24 | 2.58 | 3.41 | 6.10 | 35.89 |
| | sccache | 6.03 | 20.36 | 15.20 | 2.62 | 3.42 | 6.09 | 36.08 |
| | Skyforge | **4.56** | 14.88 | 11.09 | 2.50 | 3.13 | 4.88 | 27.63 |
| [5](results/windows/tuning/checkpoint256-wide5.jsonl) | Cargo | 7.85 | 39.67 | 30.03 | 5.12 | 5.66 | 16.89 | 56.02 |
| | sccache | 7.85 | 39.67 | 29.83 | 5.30 | 5.67 | 7.96 | 47.08 |
| | Skyforge | **5.65** | 30.25 | 22.83 | 5.01 | 5.18 | 6.18 | 34.92 |
| [10](results/windows/tuning/checkpoint256-wide10.jsonl) | Cargo | 13.27 | 105.17 | 76.96 | 15.80 | 10.99 | 13.75 | 80.31 |
| | sccache | 13.70 | 105.74 | 77.40 | 15.81 | 11.00 | 14.14 | 82.11 |
| | Skyforge | **9.60** | 84.62 | 64.34 | 11.98 | 10.12 | 10.23 | 57.87 |

The median speedups over Cargo were **1.31×, 1.39× and 1.38×**.
Skyforge finished first in all 18 edited waves. All 324 edits passed
the value check and each of 54 final executables passed all 187 tests.
All 108 sccache requests for the changed crate were uncacheable.
The 16.91 s third Cargo wave at five worktrees remains in the totals.

| Worktrees | Mode | Opening wall | Opening + six edits | Six edits CPU | Six edits rustc CPU | Peak working set, GiB | Retained, MiB |
|---:|---|---:|---:|---:|---:|---:|---:|
| 3 | Cargo | 6.25 | 42.14 | 120.98 | 90.97 | 2.52 | 0 |
| | sccache | 6.75 | 42.83 | 122.23 | 91.41 | 2.58 | 8 |
| | Skyforge | 6.41 | 34.05 | 92.59 | 69.61 | 2.25 | 135 |
| 5 | Cargo | 8.32 | 64.34 | 238.25 | 180.00 | 4.18 | 0 |
| | sccache | 8.83 | 55.90 | 238.58 | 178.53 | 4.26 | 7 |
| | Skyforge | 8.70 | 43.62 | 192.33 | 148.06 | 3.65 | 225 |
| 10 | Cargo | 14.39 | **94.70** | 630.41 | 461.53 | 8.00 | 0 |
| | sccache | 15.08 | 97.19 | 637.52 | 466.05 | 8.09 | 8 |
| | Skyforge | 36.98 | **94.85** | 532.72 | 416.19 | 7.13 | 428 |

Including entry erased the ten-way time advantage. During the slow
opening wave five LINK processes were alive throughout three intervals
of low activity between 15.47 and 35.85 s. The job used 1.08 CPU seconds
in those 19.87 s. The counters cannot identify the cause. Select
**First edit on entry** in the [report](#repeating-the-compiler-experiments)
to inspect the process lifetimes. The last two columns give median
sampled working set peaks and private memory retained after a repeat.

Skyforge saved on entry, deferred 72 of 108 saves and batched
254 of 256 objects per edited compilation. At ten worktrees the four
deferred waves used a median 63.89 s of rustc CPU, against 80.11 s
for the two full saves. The complete six-wave job used 15.5% less CPU
than Cargo. A 10× speedup on the median Cargo wave would allow 1.33 s
or at most 31.85 CPU seconds across 24 logical CPUs. Rustc alone still
used twice that budget. These measurements include no test execution.

## Experimental incremental links

This second comparison ran both controls again. Only the Skyforge arm
requested an incremental MSVC link with `--incremental-link`. This is a
development setting. It disables dead-code removal and identical-code
folding. The test image grew from 9.85 to 29.15 MiB. Each worktree also
kept a private 52–59 MiB link database. These timings exclude launching
the larger image. Keep the default link for production validation.

| Worktrees | Mode | Wall, s | CPU, s | rustc CPU, s | Cargo CPU, s | Link CPU, s | Peak, GiB | Unchanged, s | Speedup |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [3](results/windows/ilk-3.jsonl) | Cargo | 6.82 | 20.38 | 14.33 | 2.26 | 3.45 | 3.30 | 1.36 | 1.00× |
| | sccache | 6.80 | 20.08 | 14.16 | 2.14 | 3.39 | 3.35 | 1.34 | 1.00× |
| | Skyforge | 4.77 | 16.30 | 13.96 | 1.04 | 1.05 | 3.23 | 0.44 | 1.43× |
| [5](results/windows/ilk-5.jsonl) | Cargo | 9.69 | 44.06 | 31.02 | 4.12 | 7.80 | 5.55 | 2.06 | 1.00× |
| | sccache | 9.58 | 43.70 | 31.05 | 3.99 | 7.51 | 5.57 | 2.09 | 1.01× |
| | Skyforge | 6.41 | 36.48 | 31.41 | 2.02 | 2.74 | 5.33 | 0.59 | 1.51× |
| [10](results/windows/ilk-10.jsonl) | Cargo | 17.07 | 112.91 | 78.62 | 10.56 | 20.75 | 10.94 | 3.88 | 1.00× |
| | sccache | 15.85 | 113.19 | 79.56 | 10.17 | 20.66 | 11.04 | 3.84 | 1.08× |
| | Skyforge | 10.22 | 90.79 | 79.27 | 5.77 | 4.87 | 10.46 | 0.99 | 1.67× |

Skyforge finished first in all 18 matched edited waves. All 324 edits
passed the value check and all 54 final binaries passed 187 tests each.
All 108 edited sccache requests were uncacheable. The first command,
including opening the session on already warm targets, showed no
consistent advantage.

| Worktrees | Mode | First, s | p50, s | p95, s | p99, s | Wall total, s | Peak working set, GiB | Retained, MiB |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | Cargo | 14.80 | 6.75 | 7.23 | 7.23 | 41.40 | 2.38 | 0 |
| | sccache | 18.30 | 6.71 | 7.10 | 7.10 | 40.97 | 2.50 | 7 |
| | Skyforge | 14.52 | 4.76 | 5.30 | 5.30 | 29.07 | 2.37 | 136 |
| 5 | Cargo | 16.15 | 9.51 | 9.95 | 10.56 | 58.63 | 4.04 | 0 |
| | sccache | 11.99 | 9.51 | 13.83 | 13.91 | 61.76 | 4.11 | 7 |
| | Skyforge | 16.88 | 6.38 | 6.65 | 6.65 | 38.72 | 3.90 | 225 |
| 10 | Cargo | 14.72 | 16.51 | 21.43 | 22.06 | 108.00 | 7.91 | 0 |
| | sccache | 24.00 | 15.16 | 17.42 | 17.76 | 96.04 | 8.15 | 8 |
| | Skyforge | 15.08 | 9.85 | 10.91 | 11.22 | 62.18 | 7.60 | 428 |

The ten-way median first compiler start moved from 4.43 to 0.63 s.
Linker CPU fell 77%. Across six ten-way edits, Skyforge used 546.17 CPU
seconds, Cargo 664.08 and sccache 677.89. Compiler CPU alone rose from
465.69 with Cargo to 478.22 with Skyforge. Even if all 24 logical CPUs
were busy for the entire 1.71 s allowed by a 10× result, the wave could
consume only 41 CPU seconds. The median compiler demand alone was 79.
The [storage scan](results/windows/ilk-storage.jsonl) found 10.33 GiB
of unique target files for Skyforge versus 9.46 GiB for each control.

The first ten-way attempt ran out of space in the sccache arm. We
discarded that entire attempt. After cleaning the affected scratch
outputs, we compressed 2,130 inactive debug and dependency cache files
across the three modes on NTFS. The edited test crate's incremental files
were excluded. File hashes, sizes, identities and modification times were
unchanged. After re-priming, each of the 30 test directories contained
256 objects and 256 bitcode files. We restarted the entire width with new
edits. Use the paired controls in each table for comparisons. Free space
and background activity varied between runs.

### Combining incremental links with periodic checkpoints

This experiment repeats the single-function change at all three widths.
The compiler [names restored native objects during the copy](tuning.md#naming-objects-during-the-copy)
and defers two out of three incremental saves. Skyforge alone uses the
development linker settings above. Each width starts from ordinary warm
targets with 256 objects and 256 pre-LTO files, with no custom placement.
The table uses seconds and the same definitions as the compact-link
checkpoint study. The p95 covers individual worktree commands.

| Worktrees | Mode | Wall | Job CPU | rustc CPU | Linker CPU | Private GiB | p95 | Wall total |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| [3](results/windows/tuning/fused256-wide3.jsonl) | Cargo | 6.03 | 20.52 | 15.37 | 2.70 | 3.41 | 6.17 | 36.26 |
| | sccache | 6.06 | 20.34 | 15.40 | 2.52 | 3.42 | 6.10 | 36.24 |
| | Skyforge | 4.15 | 13.34 | 11.23 | 0.77 | 3.12 | 4.49 | 25.40 |
| [5](results/windows/tuning/fused256-wide5.jsonl) | Cargo | 7.90 | 40.17 | 30.20 | 5.24 | 5.64 | 7.92 | 47.33 |
| | sccache | 7.91 | 39.95 | 30.16 | 5.09 | 5.68 | 8.08 | 47.51 |
| | Skyforge | 5.26 | 27.85 | 23.70 | 1.62 | 5.21 | 5.70 | 32.20 |
| [10](results/windows/tuning/fused256-wide10.jsonl) | Cargo | 13.72 | 105.08 | 77.51 | 15.62 | 10.95 | 16.17 | 84.43 |
| | sccache | 13.86 | 104.43 | 76.46 | 15.13 | 11.08 | 22.37 | 90.27 |
| | Skyforge | 8.15 | 75.58 | 65.14 | 3.44 | 10.13 | 9.08 | 50.02 |

Skyforge finished first in all 18 matched waves. The median speedups
over Cargo were **1.45×, 1.50× and 1.68×**. Every one of the 324
edited commands ran the changed compiler unit and passed the independent
value check. All 54 final programs passed 187 tests each after timing.
All 108 edited sccache requests were uncacheable. The compiler reported
254 content-named and two fresh inputs in every Skyforge edit. These
counts describe staging. The separate diagnostic runs check what
LLVM and LINK actually reused.

Across six ten-way waves, measured job CPU fell from 631.47 to 482.05 s
(24%). Of the 149.42 s saved, 71.89 came from the linker, 45.15 from
rustc and 25.45 from Cargo. The four deferred waves took a median 7.94 s
versus 9.09 s for the two full saves. Median peak working set fell
from 7.90 to 7.13 GiB. The open sessions retained 434 MiB of private
memory between requests. The separate unchanged wave took a median
0.74 s versus 4.23 s for both controls.

| Worktrees | Cargo, first + six edits | sccache | Skyforge | Speedup vs Cargo |
|---|---:|---:|---:|---:|
| 3 | 42.38 | 42.63 | 31.90 | 1.33× |
| 5 | 55.36 | 55.97 | 41.40 | 1.34× |
| 10 | 98.82 | 106.19 | 66.71 | 1.48× |

The first command at ten took 16.69 s with Skyforge and 14.40 s with
Cargo. These totals include that cost. A 10× edited wave would need
to finish in 1.37 s, allowing at most 32.9 CPU seconds on this machine.
The compiler alone still consumed a median 65.14. The same-function
result also depends on keeping the set of freshly generated objects
stable. Moving between functions can trigger a full link.

## Adding or removing a module

Extracting code into a new submodule can make rustc rearrange unrelated
codegen units. That can invalidate many of the keys LLVM uses to reuse
native code. We tried [keeping the old groups](tuning.md#placing-a-new-helper-with-its-caller)
and placing an extracted helper with its caller. This experiment uses
the [feedback policy](tuning.md#deciding-when-to-separate-an-edited-module)
in a separate compiler. Each worktree alternated adding and removing a
helper in edit distance, duration parsing and URL normalization. Different
worktrees started at different functions and expected different answers.

All three modes kept the **default 256 units and compact links**. Every
width started with ordinary warm placement. As in the local edit study,
we report medians over six synchronized edits per mode. The last two
columns sum the same six waves.

| Worktrees | Mode | Wall, s | Job CPU, s | rustc CPU, s | Link CPU, s | Peak private, GiB | Wall total, s | CPU total, s |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [3](results/windows/tuning/module256-wide3.jsonl) | Cargo | 15.81 | 204.64 | 199.45 | 2.68 | 3.59 | 94.91 | 1,227.89 |
| | sccache | 15.80 | 204.09 | 198.92 | 2.70 | 3.62 | 94.67 | 1,226.98 |
| | Skyforge | 5.64 | 19.77 | 16.37 | 2.34 | 3.24 | 33.87 | 119.31 |
| [5](results/windows/tuning/module256-wide5.jsonl) | Cargo | 22.06 | 346.33 | 336.28 | 5.14 | 5.77 | 132.42 | 2,077.66 |
| | sccache | 22.25 | 347.58 | 337.80 | 5.30 | 5.94 | 133.49 | 2,083.77 |
| | Skyforge | 7.11 | 41.83 | 34.88 | 4.56 | 5.31 | 43.19 | 246.89 |
| [10](results/windows/tuning/module256-wide10.jsonl) | Cargo | 40.26 | 724.34 | 697.10 | 14.89 | 11.42 | 244.52 | 4,352.42 |
| | sccache | 40.34 | 726.10 | 697.22 | 15.71 | 11.47 | 241.73 | 4,354.20 |
| | Skyforge | 10.68 | 112.05 | 94.52 | 10.98 | 10.57 | 64.60 | 671.42 |

Skyforge won all 18 rounds. Median wall speedups were **2.80×, 3.10×
and 3.77×**. The ratios of total job CPU were **10.29×, 8.42× and
6.48×**. For compiler CPU alone they were 12.22×, 9.85× and 7.41×.
The three-worktree Cargo jobs used about 12.9 CPUs on average, versus
3.5 with Skyforge. Removing parallel LLVM work leaves a smaller fraction
of the remaining work that can run simultaneously.

### First use of the compiler

The opening command installs the three-site test on warm targets and
starts the session. Skyforge had no saved grouping at this point. LLVM
selected only 42 of 256 objects for copying per compiler. In the
following edits, all 108 compilers accepted their private layout, all
54 additions found a sole caller and LLVM selected 27,144 of 27,648
objects for copying. Those decisions come from the backend. The CPU
ratios above come from process measurements.

| Worktrees | First Cargo, s | First sccache, s | First Skyforge, s | Entry + six edits Cargo, s | sccache, s | Skyforge, s | Speedup with entry |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | 15.80 | 17.02 | 19.53 | 110.71 | 111.69 | 53.40 | 2.07× |
| 5 | 23.94 | 23.72 | 25.97 | 156.36 | 157.21 | 69.15 | 2.26× |
| 10 | 41.51 | 43.20 | 42.71 | 286.04 | 284.93 | 107.31 | 2.67× |

The first repeated edit recovered the cost at all three widths. At ten,
the opening Skyforge command alone used 727.94 CPU seconds, more than
all six later edits combined. Individual edit p95 latency at that width
was 42.47 s for Cargo, 40.40 s for sccache and 11.11 s for Skyforge.
Median peak working sets were 8.60, 8.76 and 7.70 GiB. Skyforge retained
427 MiB of private memory across the ten sessions between commands.

All 324 edited builds passed the three-site check and the final 54
binaries passed 187 tests each. None of the 108 sccache edit requests
was cacheable. We used the same executables across widths. As for the
linker experiment, ten worktrees used NTFS compression on 2,130 inactive
files across all three modes. We also compressed inactive Skyforge
registry files and temporarily limited the private sccache to 512 MiB
between warm-ups. Neither changed the edited crate's incremental files.

### Paying less for the first edit

Can a small shared hint help a warm checkout adopt the experimental
compiler? We recorded the original placement in one checkout as it
warmed up. The [layout file](tuning.md#sharing-a-layout-across-warm-checkouts)
was **12,836 bytes**. Two other checkouts could read it. At five and
ten worktrees, we started *every* checkout with a private incremental
history produced by ordinary placement and no local layout file.

All 17 receiving compilers validated the same published hint on entry.
The donor used its own private copy. The opening command still installed
the three-site check and compiled and linked a new test program in each
checkout. All 18 Skyforge compilers selected 221 of 256 objects for
copying. The six subsequent edits used private layouts in all 108
compilations. Four distinct shared files occupied 51,425 logical bytes
at the end of the study, in addition to each checkout's own history.

| Worktrees | Mode | First, s | First CPU, s | Median edit, s | Job CPU, s | rustc CPU, s | Peak private, GiB | Entry + six edits, s | CPU with entry, s |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [3](results/windows/tuning/pool256-wide3.jsonl) | Cargo | 15.04 | 199.80 | 15.00 | 199.75 | 194.70 | 3.61 | 105.00 | 1,401.45 |
| | sccache | 15.45 | 199.86 | 15.04 | 200.38 | 195.34 | 3.62 | 105.53 | 1,400.47 |
| | Skyforge | 10.07 | 51.56 | 5.56 | 19.84 | 16.44 | 3.24 | 43.38 | 170.56 |
| [5](results/windows/tuning/pool256-wide5.jsonl) | Cargo | 22.24 | 345.23 | 22.14 | 345.38 | 335.54 | 5.88 | 165.80 | 2,419.53 |
| | sccache | 22.68 | 348.45 | 22.04 | 345.68 | 335.15 | 5.96 | 155.29 | 2,426.02 |
| | Skyforge | 13.50 | 111.39 | 6.93 | 43.07 | 36.06 | 5.40 | 55.20 | 370.39 |
| [10](results/windows/tuning/pool256-wide10.jsonl) | Cargo | 49.39 | 723.36 | 40.27 | 723.66 | 695.41 | 11.52 | 291.28 | 5,072.58 |
| | sccache | 41.34 | 735.06 | 40.36 | 724.42 | 695.75 | 11.46 | 291.39 | 5,093.38 |
| | Skyforge | 22.84 | 278.77 | 10.80 | 116.92 | 97.83 | 10.50 | 87.93 | 979.78 |

The four columns beginning with median edit describe the six edited
waves after opening. Skyforge finished first on entry at each width
and in all 18 repeat waves. Median repeat speedups were **2.70×, 3.20×
and 3.73×**. Including the opening command gave **2.42×, 3.00× and
3.31×**. None of the 108 edited sccache requests was cacheable. All
324 edits and all 54 final test programs passed.

Compared with the [earlier compiler](#first-use-of-the-compiler), ten-way
Skyforge opening time fell from 42.71 to 22.84 s and opening CPU from
727.94 to 278.77 s. The six repeats took 65.09 s and 701.02 CPU seconds,
up from 64.60 s and 671.42 CPU seconds. The gain was concentrated on
entry. A first command is one observation per mode and width. The
separate runs used different driver builds and fresh edit values.
For example, the ten-way Cargo opening also varied from 41.51 to
49.39 s. Compare each Skyforge row with its paired controls.

In a [separate diagnostic run](results/windows/tuning/pool256-probe3.jsonl)
we held links to the previous objects and checked file identities after
each compilation. All three Skyforge worktrees started with ordinary
placement and no local layout hint. Each column counts retained native
objects out of 256 in one worktree. The two controls produced identical
counts. Adding and then removing the module gave the same counts on
both edits.

| Phase | Mode | Edit distance | Duration parsing | URL normalization |
| --- | --- | ---: | ---: | ---: |
| Entry | Cargo or sccache | 42 | 42 | 42 |
| Entry | Skyforge | 221 | 221 | 221 |
| Add or remove | Cargo or sccache | 41 | 42 | 57 |
| Add or remove | Skyforge | 252 | 250 | 252 |

The nine Skyforge identity counts matched LLVM's copy decisions.
For example, the edit distance change kept 255 group names and 254
ThinLTO keys, but only **252** object files. Use the three warm
checkouts after the pool study. Run `tools/scaling.py prime` with
`--count 3 --batch 1` and then `tools/scaling.py run` with
`--count 3 --rounds 2 --first-edit 7315 --edit-pattern module --cgu-groups pool --diagnose --cpu-profile`.
Pass the same `--root` to both. Diagnostic timings are separate.

### Keeping a link incremental across module edits

We repeated the full module experiment with the shared placement hint
and the experimental MSVC linker. The compiler now preserves
[the original object names for LINK](tuning.md#keeping-link-incremental-after-a-module-change)
when one group gains or loses a helper. Only the Skyforge runs changed
linker settings. The median test program grew from 10.60 to 29.16 MiB.
This setting is for development.

Each row covers six synchronized warm edits. Time and CPU values are
seconds. Wall and CPU columns are medians across waves. Memory is the
median peak private allocation in GiB across all worktrees. The p95
covers the individual build commands.

| Worktrees | Mode | Wall | Job CPU | rustc CPU | Linker CPU | Private GiB | p95 | Wall total |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| [3](results/windows/tuning/delta256-wide3.jsonl) | Cargo | 15.09 | 200.18 | 194.86 | 2.61 | 3.63 | 15.24 | 90.57 |
| | sccache | 15.13 | 202.25 | 196.92 | 2.62 | 3.62 | 16.47 | 91.98 |
| | Skyforge | **5.24** | 18.80 | 16.56 | 0.72 | 3.23 | 5.32 | 31.48 |
| [5](results/windows/tuning/delta256-wide5.jsonl) | Cargo | 22.55 | 347.28 | 337.54 | 5.02 | 5.88 | 22.72 | 139.14 |
| | sccache | 22.36 | 347.49 | 337.42 | 5.20 | 5.93 | 22.40 | 134.56 |
| | Skyforge | **6.59** | 40.34 | 36.30 | 1.62 | 5.38 | 6.68 | 39.75 |
| [10](results/windows/tuning/delta256-wide10.jsonl) | Cargo | 41.95 | 727.22 | 698.72 | 15.36 | 11.44 | 56.17 | 264.31 |
| | sccache | 41.28 | 730.22 | 699.71 | 15.93 | 11.43 | 42.77 | 250.49 |
| | Skyforge | **10.30** | 112.54 | 99.76 | 4.49 | 10.55 | 12.01 | 64.66 |

Relative to Cargo, median elapsed time improved **2.88×, 3.42× and
4.07×**. The 56.90 s Cargo wave remains in the ten-way total.
The ratios of total job CPU were **10.73×, 8.61× and 6.44×**. At
three worktrees the six waves used 1,205.28 CPU seconds in Cargo
and 112.34 in Skyforge. In that same comparison an individual
Skyforge command still took 5.07 seconds at p50.

The first command on each set of prepared targets is separate.

| Worktrees | Cargo, s | sccache, s | Skyforge, s | Speedup over Cargo including opening and six edits |
|---|---:|---:|---:|---:|
| 3 | 15.48 | 15.60 | 10.27 | 2.54× |
| 5 | 23.01 | 23.28 | 14.04 | 3.01× |
| 10 | 42.13 | 42.66 | 26.31 | 3.37× |

The compiler accepted the shared layout on entry in 17 checkouts.
One donor already had a private plan. All 108 later edits used their
own layouts. The profiler saw 18 nested LINK children on entry and
none in the edited waves. Only the separate diagnostic run checks
LINK's messages. Every changed executable passed its external check,
and all 54 final test programs passed all 187 tests outside the timer.
The 108 edited sccache requests were all uncacheable.

For the ten-way comparison, a tenfold improvement would allow about
4.19 seconds per wave. Even with all 24 logical CPUs working the entire
time that allows only 100.67 CPU seconds. The compiler processes alone
used 99.76 CPU seconds at the median, before allowing for Cargo, the
linker or work that runs serially. The [ordinary edit measurements](#updated-measurements)
have a much smaller time budget.

### Resource cost with ten simultaneous requests

All ten worktrees started together. The additional limit applies only
to Skyforge compiler admission. Each pair ran four matched module-edit
waves against a fresh measurement of unrestricted warm Cargo. The
Skyforge compiler combined the shared placement hint with incremental
MSVC links and delta staging. Each warm edit ran one compiler and one
top-level linker per worktree. All 240 edited commands passed the value
check and all 60 final programs passed the same 187 tests.

Wall, CPU and the two sampled memory columns are per-wave medians.
The [job peak](#reading-the-data) covers the whole run. All times are in
seconds and memory is in GiB. The links contain individual observations.

| Skyforge slots | Mode | Wall | Job CPU | rustc CPU | Link CPU | Private | Working set | Job peak |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| [Default](results/windows/tuning/delta256-stock10.jsonl) | Cargo | 39.94 | 725.95 | 698.57 | 15.00 | 11.67 | 8.92 | 11.86 |
| | Skyforge | 9.98 | 108.81 | 98.10 | 4.17 | 10.60 | 7.78 | 10.69 |
| [5](results/windows/tuning/delta256-bound10.jsonl) | Cargo | 40.02 | 724.81 | 697.49 | 15.20 | 11.64 | 8.85 | 12.01 |
| | Skyforge | 12.82 | 83.38 | 73.24 | 3.52 | 5.64 | 4.40 | 5.68 |
| [3](results/windows/tuning/delta256-lean10.jsonl) | Cargo | 39.81 | 726.80 | 699.30 | 14.34 | 11.69 | 8.93 | 11.93 |
| | Skyforge | 18.12 | 63.44 | 54.55 | 2.65 | 3.58 | 2.97 | 3.63 |

| Skyforge slots | Mode | Four edits, wall | Four edits, job CPU | Four edits, rustc CPU | Entry + four edits, wall |
|---|---|---:|---:|---:|---:|
| Default | Cargo | 159.47 | 2,904.83 | 2,794.22 | 199.07 |
| | Skyforge | 39.88 | 436.84 | 394.20 | 62.82 |
| 5 | Cargo | 160.06 | 2,899.00 | 2,789.34 | 173.65 |
| | Skyforge | 51.21 | 333.31 | 293.27 | 67.58 |
| 3 | Cargo | 160.77 | 2,908.17 | 2,797.64 | 174.41 |
| | Skyforge | 82.42 | 253.27 | 217.44 | 104.01 |

The default was fastest. Five slots halved peak memory and retained
a 3.12× median wall speedup. With three slots Cargo used **11.48×**
as much total CPU and **12.87×** as much compiler CPU. The median
wall speedup was **2.20×**. Total wall speedup was 1.95×. The fourth
Skyforge wave took 28.39 s. Between 2.61 and 13.32 s it used 0.64 CPU
seconds. All ten compiler processes were present throughout that interval
and none of the linkers were. The cause remains unknown.

LLVM selected 250 or 252 copies out of 256 units in all three pairs.
The CPU differences between the limits occurred with the same mix of
LLVM decisions. At three slots, Skyforge retained a median 410 MiB
between builds. The longest memory sampling gap in Cargo ranged from
4.38 to 6.85 s across the three runs. In Skyforge it stayed below 0.40 s.

To reproduce, run the following in order after the
[compiler setup](#repeating-the-compiler-experiments) and preparation of
all ten ordinary warm targets. Keep a compatible layout in the private
Cargo home as in the `delta` study. The first pair started from the
single-function fixture. Later pairs opened on the module fixture.

```powershell
$common = 'tools/scaling.py','run','--root','target/sf-scale','--modes','cargo','session',
          '--count','10','--rounds','4','--cpu-profile','--timeline',
          '--incremental-link','--stage-objects','delta','--cgu-groups','pool','--edit-pattern','module'
python @common --first-edit 7720 > delta256-stock10.jsonl
python @common --first-edit 7725 --jobs 5 > delta256-bound10.jsonl
python @common --first-edit 7730 --jobs 3 > delta256-lean10.jsonl
```

#### The same five slots on ordinary edits

Switching back to one function and running six waves with
[periodic checkpoints and content naming](results/windows/tuning/fused256-lean10.jsonl)
gave the following result. Both modes had to change back from the
module fixture on entry. Each edited command ran the changed compiler
unit and passed its oracle. All 20 final executables passed 187 tests.

| Mode | Wall | CPU | rustc CPU | Link CPU | Private GiB | Working set GiB | Job peak GiB | Wall total | CPU total |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Cargo | 12.64 | 103.72 | 76.92 | 15.34 | 11.05 | 8.06 | 11.83 | 75.89 | 621.03 |
| Skyforge | 10.33 | 60.52 | 46.94 | 3.41 | 5.47 | 4.09 | 5.74 | 62.60 | 365.55 |

The first edited wave launched ten nested LINK processes after the
opening build had generated 35 fresh objects per worktree. The next
five waves launched none. All six edits staged 254 restored and two
newly optimized objects per worktree. Total compiler CPU fell from
457.78 to 300.36 s. Including entry brought wall time to 115.76 s for
Cargo and 88.95 s for Skyforge. Five slots saved **41% of total edit
CPU** and halved sampled private memory. For faster completion, the
[default admission budget](#combining-incremental-links-with-periodic-checkpoints)
is a better starting point.

```powershell
python tools/scaling.py run --root target/sf-scale --count 10 --rounds 6 --first-edit 7740 --modes cargo session --timeline --cpu-profile --graph-writes checkpoint --incremental-link --object-batch fused --stage-objects digest --jobs 5 > fused256-lean10.jsonl
```

### Combining read-only metadata, checkpoints and incremental links

These three paired runs repeat unrestricted Cargo alongside Skyforge.
Both modes start with private, warm incremental targets. They run six
concurrent edited waves. The single-function study uses digest staging.
The module study adds shared codegen placement and
[retains a record of linker inputs](tuning.md#remembering-link-inputs-in-a-session)
so an earlier incremental checkpoint can still feed a fresh link.
All Skyforge arms use the [guarded rlib reader](tuning.md#reserving-less-memory-for-dependency-metadata)
and the development-only MSVC link. The extra compiler phase profiler
was off. These are separate comparisons from the three-way runs above.

Each time is in seconds. Wall, CPU and sampled peak private memory are
medians across waves. The p95 pools individual commands. The job peak
covers all waves and opening the session.

| Edits | Mode | Wall | p95 | Job CPU | rustc CPU | Link CPU | Private GiB | Job peak GiB |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| [Function, 10](results/windows/tuning/guarded256-single10.jsonl) | Cargo | 13.08 | 13.50 | 106.20 | 78.28 | 15.63 | 11.01 | 11.27 |
| | Skyforge | 8.40 | 13.67 | 76.76 | 66.40 | 3.29 | 7.42 | 7.79 |
| [Module, 3](results/windows/tuning/guarded256-module3.jsonl) | Cargo | 15.16 | 15.29 | 200.58 | 195.28 | 2.55 | 3.62 | 3.76 |
| | Skyforge | 4.97 | 5.39 | 18.05 | 15.98 | 0.87 | 2.34 | 2.52 |
| [Module, 10](results/windows/tuning/guarded256-module10.jsonl) | Cargo | 40.70 | 54.08 | 726.60 | 697.47 | 15.25 | 11.59 | 11.89 |
| | Skyforge | 9.65 | 10.38 | 109.66 | 98.47 | 3.94 | 7.75 | 8.03 |

| Edits | Mode | Total wall | Total CPU | Total rustc CPU | Opening + edits, wall |
|---|---|---:|---:|---:|---:|
| Function, 10 | Cargo | 79.15 | 640.38 | 469.81 | 92.71 |
| | Skyforge | 55.22 | 480.56 | 423.48 | 69.03 |
| Module, 3 | Cargo | 90.93 | 1,201.61 | 1,170.44 | 106.47 |
| | Skyforge | 29.37 | 105.64 | 93.73 | 39.76 |
| Module, 10 | Cargo | 256.84 | 4,356.50 | 4,186.25 | 290.06 |
| | Skyforge | 57.39 | 639.38 | 573.84 | 78.84 |

On the single-function edit, the median wall speedup was 1.56× and the
six-wave speedup was 1.43×. Individual p95 was slightly worse. All ten
compilers in the second Skyforge wave started within 37 ms of each other,
but the first linker started 12.68 seconds after dispatch. The full
13.70-second wave remains in the results. Median peak summed working set
fell from 8.01 to 7.10 GiB.

On the module change, the speedup at three worktrees was **3.05×**
for wall time and **11.37×** for aggregate CPU over six edits.
At ten worktrees the corresponding ratios were **4.22×** and **6.81×**.
LLVM selected 247–254 of 256 native copies in each Skyforge compilation
at both widths. In the ten-worktree run, Cargo had a 54.15 s third wave
and the longest gap between memory samples was 7.52 s. Skyforge's
longest gap was 0.62 s. The kernel job peak includes every phase and
remains available across sampling gaps. All 276 edited commands ran
the changed compiler unit and passed the edit check. All 46 final
executables passed 187 tests each after timing.

To reproduce with [primed targets](#repeating-the-compiler-experiments)
and a compatible pool hint, start on the single-function fixture and run
these commands in order. Edit ranges refer to distinct literal values.
The opening build covers transitions between fixtures.

```powershell
$common = 'tools/scaling.py','run','--root','target/sf-scale','--modes','cargo','session',
          '--cpu-profile','--timeline','--rounds','6','--graph-writes','checkpoint',
          '--incremental-link','--metadata-view','read'
python @common --count 10 --first-edit 7855 --object-batch fused --stage-objects digest > guarded256-single10.jsonl
$modules = '--object-batch','overlap','--stage-objects','journal','--cgu-groups','pool','--edit-pattern','module'
python @common @modules --count 3 --first-edit 7862 > guarded256-module3.jsonl
python @common @modules --count 10 --first-edit 7869 > guarded256-module10.jsonl
```

### One module change in ten worktrees

In the [mixed comparison](results/windows/tuning/mixed256-wide10.jsonl),
one worktree extracted or restored a helper while the other nine changed
conditions inside existing functions. The structural edit moved to
another worktree after each pair of waves. The compiler, placement
policy, links, settings and initial histories matched the ten-way
module study. Each mode rebuilt and checked all ten programs each time.

| Mode | Median wall, s | Job CPU, s | rustc CPU, s | Link CPU, s | Peak private, GiB | Individual p95, s | Wall total, s | CPU total, s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Cargo | 17.36 | 172.80 | 138.95 | 21.27 | 11.05 | 17.09 | 104.34 | 1,037.30 |
| sccache | 17.12 | 177.95 | 142.32 | 21.30 | 11.08 | 17.10 | 102.35 | 1,064.33 |
| Skyforge | 10.05 | 100.41 | 82.15 | 11.66 | 10.34 | 21.85 | 71.80 | 603.61 |

The session finished first in five of six waves. Median wall speedup
over Cargo was **1.73×**, falling to **1.45×** using all six durations
and **1.25×** including the opening command. Total job CPU fell 42%.
All 180 edits passed their checks and all 30 final binaries passed 187
tests. LLVM selected 15,188 of 15,360 objects for copying in Skyforge.

Tail latency got worse. The sixth Skyforge wave took 21.91 s. From 6.95
to 17.69 s the entire job used 0.81 CPU seconds and recorded about 1 MiB
of logical writes. The host recorded 241 idle CPU seconds and at least
10.96 GiB of memory was available at the sampled points in that wave.
The first linker started at 19.4 s. The wait happened during compilation.
The counters cannot attribute it to a particular operation.

## Isolating a function with 64 codegen units

All three modes used **64 units** for this comparison. This release
profile makes the same local change more expensive for stock rustc.
It shows what happens when a project already has that setting. The
[default results](#updated-measurements) remain the reference for projects
using ordinary incremental release settings.

The [experimental compiler](tuning.md#isolating-one-function-in-a-full-partition)
gave the edited function a separate unit and kept the total count at
64. Before each comparison we warmed all three modes using ordinary
placement. Every link used the compact settings. The first five values
per row are medians across six edited waves. The two totals sum those
six waves.

| Worktrees | Mode | Wall, s | Job CPU, s | rustc CPU, s | Link CPU, s | Peak private, GiB | Wall total, s | CPU total, s |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [3](results/windows/tuning/unit64-wide3.jsonl) | Cargo | 11.20 | 102.36 | 96.85 | 3.02 | 3.38 | 67.26 | 614.11 |
| | sccache | 11.30 | 103.09 | 97.45 | 3.09 | 3.40 | 67.57 | 618.83 |
| | Skyforge | 4.83 | 15.99 | 11.38 | 3.29 | 3.26 | 29.02 | 95.80 |
| [5](results/windows/tuning/unit64-wide5.jsonl) | Cargo | 16.57 | 186.12 | 175.23 | 6.47 | 5.54 | 100.25 | 1,121.11 |
| | sccache | 16.48 | 185.72 | 174.37 | 6.48 | 5.55 | 98.78 | 1,114.45 |
| | Skyforge | 6.95 | 36.15 | 24.55 | 9.07 | 5.22 | 45.35 | 209.97 |
| [10](results/windows/tuning/unit64-wide10.jsonl) | Cargo | 26.53 | 395.26 | 367.17 | 15.10 | 11.07 | 159.82 | 2,364.30 |
| | sccache | 26.74 | 394.65 | 366.10 | 15.34 | 11.11 | 164.91 | 2,367.70 |
| | Skyforge | 9.02 | 77.22 | 57.73 | 12.56 | 10.23 | 60.75 | 452.00 |

Skyforge finished first in all 18 edited waves. Median speedups were
**2.32×, 2.38× and 2.94×** over Cargo. The six-wave ratios for total
compiler CPU were **8.49×, 7.34× and 6.60×**. The session kept its
chosen placement on all 108 edited compiles. All 324 builds passed their
value checks, all 108 edited sccache requests were uncacheable and all
54 final executables passed 187 tests each.

At ten worktrees the opening command took 28.28 s for Cargo, 28.32 s
for sccache and 34.66 s for Skyforge. The next edit recovered the cost.
Including entry and all six edits, totals were 188.10, 193.22 and
95.42 s. The last Skyforge edit took 16.25 s. From 5.38 to 9.54 s
into that wave the job consumed only 0.38 CPU seconds, with at least
13.26 GiB of available RAM at the sampled points. The measurements
show a pause without identifying its cause.

We ran five worktrees first, then three and ten. Before ten, we
compressed 2,130 inactive files across the thirty targets, as in the
earlier link experiment. We also compressed inactive entries of the
private registry cache and used a temporary [sccache size limit](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Local.md)
on the disposable cache between runs to recover disk space. The timed
server used its usual settings. The ten-worktree run started each
wave with at least 4.44 GiB free.

### Choosing a compiler limit with development links

Two further ten-worktree trials kept the existing 64-unit placement
and used the experimental incremental link and stable temporary names
in Skyforge. Each trial ran its own unrestricted Cargo control. These
are medians across four edited waves. Each final image passed all 187
tests. Each Skyforge image was 27.94 MiB and the ten link databases
together used about 550 MiB.

| Mode | Wall, s | Job CPU, s | rustc CPU, s | Link CPU, s | Peak private, GiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Cargo](results/windows/tuning/unit64-link10.jsonl) | 24.10 | 381.95 | 355.28 | 15.98 | 11.13 |
| Skyforge, default limit | 7.05 | 66.06 | 56.67 | 3.44 | 10.52 |
| [Cargo](results/windows/tuning/unit64-limit10.jsonl) | 24.12 | 383.10 | 356.38 | 14.68 | 11.17 |
| Skyforge, five compilers | 9.47 | 53.05 | 44.12 | 2.67 | 5.57 |

The default limit finished **3.42× faster** at the median. Wall time
totaled 29.27 s against 96.49 s. With five compilers the median speedup
was **2.55×** and total job CPU fell from 1,532.34 to 212.12 s. One
14.73 s edit raised the total elapsed time to 43.00 s against 96.52 s.
All ten worktrees started together under either limit.

Use the 64-unit targets immediately after the ten-worktree study.
Run `tools/scaling.py run` with `--count 10 --rounds 4 --modes cargo
session --cpu-profile --timeline --codegen-units 64 --isolate-cgu one
--incremental-link --stage-objects tag`. Use `--first-edit 7130` and
then `--first-edit 7140 --jobs 5`. The latter starts with existing link
databases. The opening commands for both trials are excluded above.

## Initial measurements

Windows 11, i9-12900K, 24 logical CPUs, 32 GB RAM. Each row gives medians over six edited waves. Wall time ends when all worktrees have linked. CPU is summed across worktrees. Memory is peak sampled private memory. The final column gives the median time to repeat the command with **no further edits**.

| Worktrees | Mode | Wall, s | CPU, s | rustc CPU, s | Link CPU, s | Peak, GiB | Unchanged, s |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [3](results/windows/scale-3.jsonl) | Cargo | 6.35 | 19.49 | 14.01 | 3.27 | 3.32 | 1.12 |
| | sccache | 6.69 | 20.13 | 14.51 | 3.20 | 3.31 | 1.13 |
| | Skyforge | 6.17 | 19.20 | 14.79 | 2.84 | 3.39 | 0.58 |
| [5](results/windows/scale-5.jsonl) | Cargo | 9.45 | 42.14 | 29.86 | 7.20 | 5.48 | 2.06 |
| | sccache | 9.35 | 42.10 | 29.84 | 7.17 | 5.51 | 2.15 |
| | Skyforge | 9.29 | 40.07 | 31.50 | 5.45 | 5.63 | 0.92 |
| [10](results/windows/scale-10.jsonl) | Cargo | 15.94 | 117.92 | 82.53 | 22.20 | 11.03 | 3.90 |
| | sccache | 18.92 | 113.11 | 79.12 | 20.78 | 10.30 | 4.02 |
| | Skyforge | 17.30 | 106.66 | 83.00 | 12.76 | 11.14 | 1.64 |

All 108 sccache edit requests were uncacheable. The dependency graph was already warm. Each edit required just the local test crate. At ten worktrees the Skyforge sessions held about 823 MiB between commands, saved linker CPU and finished 8.5% later than plain Cargo. In a 17.30 s Skyforge wave, compilation started at about 1 s and the first two linkers started near 9.9 s. The last pair started after 15 s. The two-link budget became a queue.

These runs include outliers. For example, the three-way Skyforge p95 was 22.15 s and the ten-way sccache p95 was 35.28 s. Small differences between medians alone are weak evidence. The binaries were rebuilt between the first and second widths to add tracing and an inactive experimental registry mode. Each file records its own executable hashes.

## What rustc actually reused

In a [matched probe](results/windows/diag-matched-3.jsonl), **all three modes reused 254 out of 256 native objects on every edit**. Each mode compiled six times over two waves. Having many unchanged objects on disk is already the baseline.

In a [separate instrumented run](results/windows/diag-3.jsonl), two rounds of three concurrent edits gave the same outcome on every compiler invocation. Rustc loaded 256 prior work products, reported 256 green codegen units and reused **254 native object files** by file identity. The local type-check, borrow-check and optimized MIR providers each ran once per invocation. Each edit still required a compiler and a linker.

| Observed stage | Median per compiler |
| --- | ---: |
| Start of driver compilation through expansion | 1,740 ms |
| Macro expansion within that interval | 1,311 ms |
| After expansion through analysis | 1,328 ms |
| Codegen submission | 422 ms |
| LLVM ThinLTO | 563 ms |
| Persisting the incremental query cache | 326 ms |
| Copying codegen work products into the new session | 198 ms |
| Running the linker | 766 ms |

These are elapsed intervals from the driver and rustc's pass timers. Several nest or overlap. The longest wait for a link slot was another 798 ms. None of these durations should be added up as CPU savings. Counting only the two replaced objects would miss most of the measured work.

### Does writing fewer queries help?

A one-worktree experiment gave each invocation a fresh copy of the same completed incremental directory before timing. In an isolated copy of the pinned driver, one arm kept [normal saving](results/windows/q-save.jsonl) and the other [replaced the `save_dep_graph` hook](results/windows/q-drop.jsonl) with a no-op. Both arms discarded the resulting incremental directory. This experiment measures the cost of saving, including the overlap with LLVM. The modified driver cannot provide a usable next session.

| Three instrumented edits per arm | Wall | Job CPU | rustc CPU | Logical writes |
| --- | ---: | ---: | ---: | ---: |
| Normal save | 5.13 s | 5.23 s | 3.59 s | 148 MiB |
| Skip save | 5.26 s | 5.05 s | 3.38 s | 113 MiB |

Skipping the save reduced writes and showed no wall-time win. Both arms reused 254 objects per invocation. Copying the seed changes filesystem behavior and the sample is small. The shipping driver retains rustc's save hook.

## Reproduce

Use a disposable directory on a filesystem with room for 30 release targets, a Cargo home and a private sccache. Allow about 40 GiB of free space for this benchmark **after** installing and building Skyforge. Ten simultaneous compilers write about 1.4 GiB of new graphs and queries before retiring old sessions. Leave extra space for temporary objects, link outputs and other programs. Use a smaller `--widths 3 5` if needed. The Windows experiment uses the x86-64 MSVC host, Rust 1.100.1 and sccache 0.18.0. Run from the Skyforge checkout in PowerShell. Use a new root for a new experiment. Only run this on a trusted machine because building upstream code executes its build scripts and procedural macros.

```powershell
rustup toolchain install 1.100.1 --profile minimal --component rustc-dev,llvm-tools-preview
python tools/rustc.py --stable session-setup
python -m pip install --target target/profile-py psutil==7.1.3
$env:PYTHONPATH = (Resolve-Path target/profile-py).Path
python tools/bench_warm.py cargo --root target/sf-scale --worktrees-root "$HOME/.codex/worktrees" --first-edit 5000
```

The [runner](../tools/bench_warm.py) prepares ten checkouts and warms all three targets in each. It then launches the 3, 5 and 10 worktree waves with six rounds per mode and writes JSONL and a Windows HTML report in `target/sf-scale/results-5000`. For another measurement on those targets, pass `--prepared`, omit `--worktrees-root` and pick an unused range with `--first-edit`. On non-Windows hosts the script writes timings without the Windows Job counters or HTML report.

To repeat the experimental Windows comparison on these checkouts, prime
the new session link layout before measuring. Keep the Cargo and sccache
targets warm. The runner times them again for this comparison.

```powershell
python tools/scaling.py prime --root target/sf-scale --count 10 --batch 2 --modes session --incremental-link
if ($LASTEXITCODE) { throw 'Priming failed' }
python tools/bench_warm.py cargo --root target/sf-scale --prepared --first-edit 6000 --rounds 6 --incremental-link
```

The published experimental runs used first edits 6000 and 6007 at
widths three and five. To match the replacement ten-way run use
`--prepared --first-edit 6060 --rounds 6 --widths 10 --incremental-link`.
There is no need to reproduce the space pressure or compress any files.

To explore the recorded waves without running any builds, generate the
interactive report from the checked-in data. This needs only Python.

```powershell
$files = foreach ($layout in 'warm', 'ilk') {
    foreach ($count in 3, 5, 10) { "docs/results/windows/$layout-$count.jsonl" }
}
python tools/render_scaling.py @files --output comparison.html
```

The report includes a cumulative comparison. Choose how many edited
waves to count after the first command to see when the session recovers
its opening cost. Unchanged builds and test execution are excluded.

### Retained objects and stable linker filenames

Starting with the installation above, build the isolated Windows
experiment once. It checks the pinned compiler sources and adds
the [pre-LTO input hook](tuning.md#using-the-original-thinlto-bitcode)
to the experiment only. The regular installed compiler stays unchanged.

```powershell
python tools/build_experiment.py --development
if ($LASTEXITCODE) { throw 'Experiment build failed' }
python tools/check_experiment.py --development
if ($LASTEXITCODE) { throw 'Experiment checks failed' }
```

These studies keep Cargo and sccache unrestricted and run the same
release profile in all three arms. Only Skyforge uses the experimental
driver, read-only dependency metadata, compact syntax indices, early
graph release, incremental MSVC links and a six-edit checkpoint interval.
The compiler can borrow bitcode from its last checkpoint on deferred
waves. Every command still verifies inputs, compiles and links as needed.

* `--study retained` changes one existing function. Unchanged objects
  can reach LINK through a bounded directory of content-named hardlinks.
* `--study rotation` makes the same edits with the current development
  preset. It also enables [checkpoint rotation](tuning.md#keeping-validated-names-on-full-saves),
  guarded graph, query and sysroot reads, and streamed, batched driver
  validation. The benchmark forces incremental linking on its test target.
* `--study slots` adds or removes a helper module. It combines a validated
  layout with [per-session filenames](tuning.md#keeping-a-linker-filename-when-the-object-changes).
  For best results, put the temporary directory and build outputs
  on the same local NTFS volume.

On a new machine, run a study with a new `--root` and omit
`--prepared` to include setup. For an already primed root, use an
unused edit range. The commands below time six changes per worktree
so that every Skyforge target has an opportunity to save a complete
checkpoint. Fewer rounds are useful for debugging and can miss this
cost entirely.

To reproduce the rotation study from scratch, use the following command
after setup. Choose a short path on local NTFS. The drive counters cover
the entire logical drive. The object counters cover the native adapter
only. Both are optional. The storage report includes the allocation
of retired checkpoint files with no other links.

```powershell
python tools/bench_warm.py cargo --root target/rotate --study rotation --widths 3 5 10 --batch 3 --rounds 6 --first-edit 9300 --timeline --disk-profile --input-io
```

The recorded study used the existing `target/sf-scale` worktrees.
We primed ten sccache targets in pairs, then the first three Cargo and
session targets together per mode. We used `--prepared` and the flags
above. The runner primes all modes again before widths five and ten.
Batch size limits setup only. Repeat the two-way measurement on
ten worktrees with the same driver and prepared targets.

```powershell
python tools/scaling.py prime --root target/sf-scale --count 10 --batch 3 --modes cargo session --incremental-link
if ($LASTEXITCODE) { throw 'Priming failed' }
python tools/bench_warm.py cargo --root target/sf-scale --study rotation --prepared --widths 10 --control cargo --batch 3 --rounds 6 --first-edit 9321 --timeline --disk-profile --input-io
```

The earlier experiments used `--bitcode` for a smaller set of compiler
hooks. Use that build option for the commands below.

```powershell
$runner = 'tools/bench_warm.py','cargo','--root','target/sf-scale','--prepared',
          '--batch','2','--rounds','6','--widths','3','5','10','--timeline'
python tools/scaling.py prime --root target/sf-scale --count 3 --batch 2 --incremental-link
if ($LASTEXITCODE) { throw 'Function priming failed' }
python @runner --study retained --first-edit 8400
if ($LASTEXITCODE) { throw 'Function comparison failed' }
python tools/scaling.py prime --root target/sf-scale --count 3 --batch 2 --incremental-link
if ($LASTEXITCODE) { throw 'Module priming failed' }
python @runner --study slots --first-edit 8450
```

For the published module results, keep widths 3 and 5 from the
run above. After the [sampling fix](#reading-the-data) we primed all
ten worktrees again and used a new range for the entire ten-way run.

```powershell
python tools/scaling.py prime --root target/sf-scale --count 10 --batch 2 --incremental-link
if ($LASTEXITCODE) { throw 'Module priming failed' }
python tools/bench_warm.py cargo --root target/sf-scale --prepared --batch 2 --rounds 6 --widths 10 --timeline --study slots --first-edit 8471
```

If space is tight or sccache is unavailable, add `--control cargo`
to run only Cargo and Skyforge. Use `--control sccache` for just
sccache and Skyforge. The runner only primes and measures the selected
targets, appends the control name to the results directory and labels
the report with that control. Supply the same option when using
`tools/render_scaling.py` separately. By default both tools require
all three modes. Reports reject mixed control sets and mismatched
compiler settings.

### Repeating the compiler experiments

On x64 Windows MSVC, first build the isolated driver after session setup.
The following runs use fresh disposable roots. Pick short worktree paths
and reclaim old release outputs between studies if space is limited.
Only the Skyforge arm uses the experimental compiler.

```powershell
python tools/build_experiment.py
if ($LASTEXITCODE) { throw 'Experimental compiler build failed' }
python tools/check_experiment.py
if ($LASTEXITCODE) { throw 'Compiler checks failed' }
python tools/bench_warm.py cargo --root target/sf-cp --worktrees-root C:\sf-cp --study checkpoint --batch 1 --timeline --first-edit 7520
python tools/bench_warm.py cargo --root target/sf-ci --worktrees-root C:\sf-ci --study checkpoint --incremental-link --batch 1 --timeline --first-edit 7640
python tools/bench_warm.py cargo --root target/sf-mod --worktrees-root C:\sf-mod --study module --batch 1 --timeline --first-edit 7200
python tools/bench_warm.py cargo --root target/sf-pool --worktrees-root C:\sf-pool --study pool --batch 1 --timeline --first-edit 7290
python tools/bench_warm.py cargo --root target/sf-delta --worktrees-root C:\sf-delta --study delta --batch 1 --timeline --first-edit 7410
python tools/bench_warm.py cargo --root target/sf-mix --worktrees-root C:\sf-mix --study mixed --widths 10 --batch 1 --timeline --first-edit 7230
python tools/bench_warm.py cargo --root target/sf-fn --worktrees-root C:\sf-fn --study function64 --batch 1 --timeline --first-edit 7103
python tools/bench_warm.py cargo --root target/sf-fed --worktrees-root C:\sf-fed --study feedback64 --widths 3 --batch 1 --timeline --first-edit 7180
```

The `checkpoint` study repeats the original one-function change with
compact links. It [batches native object copies and defers up to two saves](tuning.md#saving-a-complete-session-less-often)
of the incremental session. Each edit still produces a new linked image.
Adding `--incremental-link` to this study also [names restored objects
during the copy](tuning.md#naming-objects-during-the-copy) and enables
the development MSVC link for Skyforge only.

The `module` study uses the default codegen count. It alternates adding
and removing a submodule and tries to keep its code with its caller.
Use `mixed` to make that change in just one worktree per wave. Both
studies use [the compiler feedback policy](tuning.md#deciding-when-to-separate-an-edited-module).
The `pool` study repeats the module workload with a
[shared layout](tuning.md#sharing-a-layout-across-warm-checkouts).
The first Skyforge worktree records the layout during priming. Later
widths start with ordinary private compiler histories in every worktree
and can consult the same original publication.
The `delta` study adds [stable object filenames](tuning.md#keeping-link-incremental-after-a-module-change)
and development-only incremental MSVC links to the Skyforge arm.
Use `feedback` or `feedback64` to test the same policy with ordinary
local edits at the default or 64 units, respectively. In these studies
the report also shows the observed LLVM decisions per edited wave.
The `function64` study sets **all modes** to 64 codegen units and
isolates one edited function in Skyforge. These studies start each
width with ordinary warm placement. With `--prepared`, the first width
uses the targets as supplied. Later widths re-prime the targets to
reset their placement. `--batch` controls priming only.

Use `--collection` on `tools/render_scaling.py` to open separate studies in
the same offline report. Each study must include the same three modes.
Each link setting in one study must cover the same widths. The viewer
checks project, command, test list, machine settings and toolchain
before presenting the studies separately.

This example uses the recorded data. It needs no Rust installation.

```powershell
$results = 'docs/results/windows'
$files = foreach ($n in 3, 5, 10) {
    "$results/warm-$n.jsonl"
    "$results/ilk-$n.jsonl"
    foreach ($name in 'checkpoint256', 'fused256', 'module256', 'pool256', 'delta256', 'unit64') {
        "$results/tuning/$name-wide$n.jsonl"
    }
}
foreach ($name in 'mixed256-wide10', 'feedback64-wide3', 'feedback256-wide10', 'feedback256-ilk10') {
    $files += "$results/tuning/$name.jsonl"
}
python tools/render_scaling.py @files --collection --output comparison.html
```

Expand **Compare wall time, CPU and memory across workloads** to compare
Skyforge against Cargo or sccache at a chosen width. The table uses
totals for time and the maximum sampled private memory across the selected
waves. It can include the first command on each warm target. Choose a
workload to inspect individual samples, latencies and median wave costs.

### Storage and individual commands

The final storage scan covers the private release target directories and each tool's extra cache. To repeat just that step, run `python tools/scaling.py storage --root target/sf-scale --count 10`. Logical bytes sum file lengths. Unique bytes count each file identity once within a group of targets or a cache. Block allocation, storage compression and filesystem metadata can make the actual free space change differ.

For the original interleaved priming order, use the individual commands below on a new scratch root instead.

```powershell
python tools/scaling.py prepare cargo --root target/sf-scale --worktrees-root "$HOME/.codex/worktrees" --count 10
if ($LASTEXITCODE) { throw 'Preparation failed' }
$start = 0
foreach ($width in 3, 5, 10) {
    python tools/scaling.py prime --root target/sf-scale --start $start --count $width --batch 3
    if ($LASTEXITCODE) { throw 'Prime failed' }
    python tools/scaling.py run --root target/sf-scale --count $width --rounds 6 --first-edit ($width * 16) --cpu-profile > "target/scale-$width.jsonl"
    if ($LASTEXITCODE) { throw 'Measurement failed' }
    $start = $width
}
python tools/scaling.py summarize target/scale-3.jsonl target/scale-5.jsonl target/scale-10.jsonl
python tools/render_scaling.py target/scale-3.jsonl target/scale-5.jsonl target/scale-10.jsonl --output target/scaling.html
```

The default creates the worktrees inside the scratch root. Use `--worktrees-root <short-path>` on `prepare` to put them in short, separate directories. Deep Windows paths can exceed the command-line limit when sccache launches rustc. The private sccache server uses a separate port, configuration and cache. No user server is stopped or flushed. To repeat a measurement on the same targets, change `--first-edit` to an unused contiguous range. The control command `prime` accepts a smaller batch size on machines with limited memory. This does not limit concurrency in `run`.

The same runner also accepts `itoa`, `regex` and `ripgrep` during preparation. Use a different scratch root for each fixture.

The HTML report runs offline. Switch between first commands, edits and unchanged builds, then select a time, memory or I/O metric. Hover over a dot to see an individual wave. For edited waves with complete process observations, select a worktree count and wave number to inspect the compilers and linkers. The chart orders processes by start time within each group. Their positions do not identify specific worktrees. The renderer checks the input matrices, tool versions and test outcomes before combining them.

Select a dot on an edited wave to see that wave's compiler and linker
lifetimes, elapsed time, CPU use and memory peaks. Average CPUs is the
measured job CPU time divided by wall time. When all three modes have
`--timeline` samples, the slider compares CPU use and memory at a given
elapsed time. CPU uses the difference between two counter samples divided
by the actual interval. The memory plots use the nearest sample and end
at the last observation. The peak memory table uses the finer sampling
interval described below.

Use the speedup selector under the process chart to check a target of
2×, 5× or 10× against the selected Cargo wave. The chart divides the
measured Cargo wall time by the target speedup, then multiplies by the
number of logical CPUs. This is an upper bound on CPU time available
within that deadline. Comparing it with measured compiler and job CPU
shows when more parallelism alone cannot be enough. It does not predict
the speed of a future compiler.

## What is timed

1. Preparation fetches the pinned revision and lockfile dependencies once. Priming builds each target, then runs an oracle against that exact executable. These steps are outside the comparison.
2. The first command on a warmed target includes a real edit and, for Skyforge, opening a session. This is the separate `open` row. The sccache server is already running. The harness extends the Skyforge idle timeout to one hour for the comparison. It closes all sessions at the end of the run.
3. Each round changes one branch in `src/util/edit_distance.rs`. The value differs by worktree and round. All modes receive identical source bytes for a given worktree and round. The order rotates. The timer starts after the edits, when one gate releases all waiting threads. It includes Cargo startup for ordinary commands and request dispatch for prepared sessions, compilation, linking, output and completion. A session ends the request at its ready message. Each edited wave is immediately followed by an unchanged wave with no source writes.
4. Outside timing the harness checks the emitted path, runs a test that compares the compiled value with a private file, and verifies unchanged image hashes. At the end it runs every emitted executable's full selected suite and compares test names and outcomes across modes. A missing compile, unexpected dependency rebuild, lost graph or stale result fails the comparison.

### Changing more than one function over time

The main matrix uses `--edit-pattern single`. For a separate experiment
on a primed Cargo fixture, use `--edit-pattern rotate --rounds 8` on
`scaling.py run`. The [fixture](../tools/rotating.py) installs three
branches during the opening build. Each worktree changes one function
twice, moves to the next and returns to its first function on round seven.
The first three worktrees start with edit distance, duration parsing and
URL normalization respectively. Every mode sees the same sequence and
each executable must return all three expected answers, including those
from previous edits.

With `--edit-pattern reshape`, the same edits add and remove conditions
that also affect a second input per function. Padding keeps downstream
source offsets fixed. With `--edit-pattern extract` the guarded version
also moves part of the original implementation into a private helper.
This changes the item set and moves the following source lines.
`--edit-pattern module` moves the same helper into a private submodule
on odd rounds and restores the original body on even rounds. Each
worktree changes a single source file on each timed edit.

With `--edit-pattern mixed`, one worktree extracts a helper into a
submodule and then restores its body on the next round. The other
worktrees edit a condition and a value within an existing function.
The module change moves to the next worktree every two rounds, starting
at the first. The JSONL records its zero-based index as `module_tree`.
Use `--study mixed` on the end-to-end runner for this workload with the
experimental caller placement and default release codegen count.

The checks run both inputs per function after each edited build. These
experiments restore the primed sources and expected values on normal exit
and on handled errors. They refuse to overwrite unexpected edits. Use a
disposable root and start again on a new root if an abrupt kill interrupts
restoration. The default HTML comparison excludes these variants. See the
[rotating probes](tuning.md#moving-between-functions) for measurements.

## Reading the data

When `sampler_above_normal` is true, Windows ran just the benchmark's
sampling thread [one priority level above normal](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-setthreadpriority).
It exits after each command wave. All builds keep their normal priorities
and compiler limits. Under high contention a linker could exit while
the sampler reopened its PID. The sampler now asks for the
[process image name](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-queryfullprocessimagenamew)
through the handle it already uses for CPU accounting. It still rejects
incomplete attribution for this target. Check `max_sample_gap_us`
before interpreting sampled memory peaks.

The experimental checkpoint writer reports `checkpoint_steps` for
each edited worktree. Zero selects ordinary publication and positive
steps below the selected interval defer it. On a deferred build the diagnostic checks that the
previous baseline remains in place. It leaves `same_object` absent
because there is no new session to compare. The summary counts
`deferred_saves`. See [checkpoint policy](tuning.md#saving-a-complete-session-less-often).

With digest staging, `digest_inputs` counts objects named by their bytes
and newly generated objects whose timestamps permit a stable temporary
name. A null entry means the compiler reported no staging decision.
These counts describe linker inputs. Only LINK's own diagnostic confirms
whether it updated an existing image.

Recent experimental builds can also record `link_inputs` for group
and delta staging. A plan with `planned=0` needed no renames. A null
entry gives no evidence of a plan. Compare `anchors` with `planned`
for actual and requested object moves. The initial timed delta runs
preceded this instrumentation. Only the separate diagnostic runs
establish LINK's decision.

The JSONL header records the command, revision, lockfile hash, tool versions, binary hashes, modes and trial range. Each subsequent row describes one wave. The summary uses medians across waves, with nearest-rank p50, p95 and p99 over all individual command durations in a group. These are small samples. Tail estimates can be the maximum observed value. The `total_` fields sum times across waves. The `max_` fields give the slowest wave and highest sampled memory peaks.

New runs include `min_volume_free_bytes_before`, the least available space on any participating target volume just before dispatch. This does not capture the lowest free space during a build. For Cargo, the harness also warns before timing if a volume has less than twice the size of the previous graphs and query caches of the edited crates. A failed build can leave a damaged incremental directory. Re-prime affected targets and repeat the entire width with an unused range of edits. The summary rejects partial runs.

On Windows a separate Job Object per mode measures aggregate user plus kernel CPU, including short-lived compilers, the metering worker and any active services it started. Read and write counts are logical transfer bytes, including cached and non-disk I/O. The harness samples summed private bytes and working sets of child processes, waiting 8 ms between passes. Shared mappings can appear in multiple working sets. Retained private bytes are the live children immediately after the wave, before validation and idle shutdown.

Scheduling delays and the time spent collecting process information can
make the interval much longer. Each edited wave records its longest gap.
Sampled peaks can miss spikes during these gaps. For a second check, the
report includes the largest [Windows job memory reading](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information)
through the last timed sample. Windows tracks the peak continuously.
The value covers the opening build, edits, unchanged commands, the worker
and any verification processes between timed waves. Read it as a
whole-run commitment figure, separate from per-wave private memory or
resident pages. Tests remain excluded from wall time and job CPU.

On Windows systems exposing [extended private working set counters](https://learn.microsoft.com/en-us/windows/win32/api/psapi/ns-psapi-process_memory_counters_ex2),
recent runs also report `peak_private_ws_gib` and `retained_private_ws_mib`.
These count resident pages private to the sampled processes. The full
working set can count pages shared by multiple processes repeatedly.
Private commitment can include pages that never become resident. The
sampler probes support before the run and omits the private working set
on older systems. All three sampled measures can miss a short peak.

New Windows records integrate each of these samples over time. The
`private_gib_seconds`, `working_set_gib_seconds` and, when supported,
`private_ws_gib_seconds` fields use linear interpolation between every
pair of observations. The time before the first observation uses its
value. The final sample follows sampler shutdown. `memory_window_s` covers
this measurement window, which includes a little time outside the wall
timer. Check the maximum sample gap, since a long pause can distort
the integral. The optional timeline contains fewer points.

| Ten worktrees | Mode | Longest edited sample gap, s | Whole job peak, GiB |
|---|---|---:|---:|
| [Single function](results/windows/tuning/fused256-wide10.jsonl) | Cargo | 0.13 | 11.16 |
| | sccache | 0.13 | 11.28 |
| | Skyforge | 0.07 | 10.64 |
| [Module change](results/windows/tuning/delta256-wide10.jsonl) | Cargo | 6.25 | 11.98 |
| | sccache | 9.75 | 11.74 |
| | Skyforge | 0.34 | 10.69 |

The interactive view breaks memory lines across intervals over 500 ms
and marks waves with long observation gaps. Job CPU changes cover the
full interval even if the sampling thread was delayed.

With `--cpu-profile`, process handles retain exit counters for every observed PID and creation time. Attribution to rustc, Cargo and linkers is a breakdown of measured CPU. Processes wholly between observations can be absent. A long-running process contributes only its CPU delta. The Job total is authoritative. On other systems omit this flag. The harness omits metrics it cannot measure for live sessions.

MSVC LINK can launch another LINK process during a full link. The
profiler records `link/child` only when the parent PID and process
lifetimes match. A child contributes to linker CPU. The count of
top-level compilations with a link uses the parent alone. The
[module experiment](tuning.md#keeping-link-incremental-after-a-module-change)
cross-checks these counts against LINK's diagnostic output.

For this Cargo fixture the summary checks that every edited worktree has
an observed compilation and link with CPU attribution. It allows extra
links during opening probes. New Cargo diagnostic runs also hold the
previous objects during the first command, so a layout change can be
checked separately from steady-state edits.

Later runs also record user and kernel CPU separately, the number of memory samples and the longest sampling gap. Host busy and idle time include all logical CPUs across the whole machine. These give context for noisy waves. Only the Job CPU is attributed to the benchmark.

Where recorded, each `process_spans_us` entry contains the process label, creation and exit offsets from the resource timer, and the process's CPU time. Spans cover processes that began and ended during that window. A compiler waits for its linker, so adding their wall times would double count part of the build. The `observed_io_bytes` entries give each label's read and write transfer bytes.

Use `--diagnose` in a separate run to trace compiler phases, query providers and native object identity. On the Cargo fixture this also compares object identity in the stock modes. The diagnostic holds temporary links to completed objects so file identifiers cannot be recycled. It requires exactly one newly finalized session per worktree. It counts a reused object only when the new session has the same file under the same name in the same incremental unit. This keeps unrelated profiles out of the count. It also counts stored bitcode files separately. A green query, an available session and an identical object describe different things. Diagnostic waves incur extra work and stay out of the speedup calculation.

Later probes include `common_names`, the number of object filenames
present both before and after compilation in the measured unit. Comparing
that with `same_object` distinguishes renamed units from names whose
objects were replaced. A filename alone gives no evidence of reuse.

With a single predecessor and a key map in both sessions, the probe
also counts LLVM modules, matching module names and unchanged ThinLTO
keys. The [pinned LLVM backend](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_llvm/src/back/lto.rs#L503-L526)
requires both eligible input and matching keys. The key comparison
and the object identity check run independently. The probe only reads
the compiler's files and publishes counts.

For a deeper local trace add `--self-profile` to a session run with `--diagnose`. This writes rustc profile data under each checkout's `target/skyforge-profile`. The runner disables the separate pass timer for this trace because its memory probes add overhead to individual profile events. Use `--self-profile both` to reproduce the original instrumentation. Inspect the data with [measureme's summarize tool](https://github.com/rust-lang/measureme/tree/12.0.1/summarize). Profiles can include paths and compiler arguments. Keep them local.

The driver can report user and kernel CPU at the start of compilation, after expansion, analysis, codegen submission and joining, before linking, and at compiler return. The summary reports differences between successive markers, summed over all worktrees per wave. These intervals include concurrent backend work. External linker CPU is separate. Use `--timeline --cpu-profile` for a 250 ms sequence of job and machine counters. See the [tuning report](tuning.md) for the experiments and limitations.

On Windows, new session traces also record the calling thread ID and
[logical processor number](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-getcurrentprocessornumber)
at each boundary. The number is relative to a processor group. Matching
thread IDs with different processor numbers on a single-group machine
show that a thread moved. These point samples cannot establish how
long a thread spent on each core.

Use `--jobs` and `--link-jobs` to vary Skyforge's admission budgets. The experimental `--frontend-jobs` selects the pinned compiler's frontend thread count for incremental test crates. `--backend-jobs` caps backend threads. On MSVC `--lld-jobs` selects rust-lld while preserving eligibility for the same split test runtime. An explicit project linker takes precedence. These options affect only Skyforge. The settings used for a run appear in the header.

For separate experiments, `--batch-validation 0` and `--batch-validation 1` control simultaneous registry checks. `--incremental-link` requests development-only MSVC incremental linking. Use it together with `--diagnose` in a separate trace to see whether LINK reported an update. A larger file or an ILK database alone cannot confirm an update.

On Windows x64, the following options select the
[isolated experimental compiler](tuning.md#rebuild-the-compiler-experiment)
for the session. Use `control` to measure the same compiler without the
corresponding hook.

* `--graph-writes control|compare|verify|checkpoint` selects the save policy.
  With checkpoint writes, `--checkpoint-interval 3|6|12` specifies the
  maximum spacing between complete saves. The default is three.
  Each session begins with a full save, and incompatible inputs, a missing
  reservation or a busy counter can trigger an earlier save.
* `--borrow-bitcode` uses [guarded ThinLTO inputs](tuning.md#using-the-original-thinlto-bitcode)
  during deferred saves. It requires a driver built with
  `python tools/build_experiment.py --bitcode`, checkpoint writes and a
  batched backend. `borrowed_bitcode` counts files used directly. A full
  save must report zero. An unbatched cold entry can have no sample.
* `--phase-profile` records [CPU and memory at compiler boundaries](tuning.md#separating-the-calling-thread-from-backend-work).
  Pass the resulting JSONL file to `python tools/phase_costs.py`. With the
  batched LLVM backend, add `--backend` to that command to see [worker
  CPU and the span of each task](tuning.md#how-much-do-object-copies-cost).
* `--phase-limit expansion|analysis|backend` lends the existing link slots to
  part of each warm compilation. The first two release that slot after
  expansion or analysis. The third holds it from codegen submission through
  the backend join. The normal compiler budget still applies throughout,
  and the linker requests its own slot. The runner rejects missing permits
  and reports median wait and hold times and maximum wait time in seconds.
* `--metadata-view read|verify|reuse|check-reuse` enables [read-only NTFS rlib mappings](tuning.md#reserving-less-memory-for-dependency-metadata).
  Verification compares the metadata bytes with the original loader.
  The last two choices also look up still-live mappings by file identity.
  `check-reuse` verifies each result against the original loader.
  The summary sums loads and logical byte counts over all worktrees and waves.
* `--release-graph` lets the [dependency graph](tuning.md#reusing-live-mappings-and-releasing-compiler-state-earlier)
  go when the type context exits. `early_graphs` counts opt-ins at this boundary.
* `--compact-resolver` detaches [empty syntax index entries](tuning.md#detaching-empty-syntax-index-entries)
  from the shared name resolution table. `resolver_slots` records the
  detached and total entries for each compilation.
* `--trait-candidates reuse|index|both|verify` selects the optional
  [late resolution experiment](tuning.md#can-rustc-reuse-the-traits-in-scope).
  Add `--candidates` to the compiler build and its checks.
* `--object-batch control|after|overlap|fused|scratch|retain|slots` selects the copy strategy.
  Fused and scratch require `--stage-objects digest`. Scratch creates private
  copies. [Retain](tuning.md#keeping-linker-inputs-across-commands)
  accepts digest or journal staging and keeps up to 512 hard links and
  64 MiB of inputs in the private target. For [module changes](tuning.md#retained-objects-across-module-changes)
  ordinary journal staging with overlap performed better.
  Each `object_batches` entry reports the objects supplied by that directory,
  including newly created links and objects verified across file ID changes.
  [Slots](tuning.md#keeping-a-linker-filename-when-the-object-changes) requires
  journal staging. It can keep the same LINK argument when a cached input
  becomes a freshly generated object. The directory belongs to one live
  launcher. It has the same limits as the persistent pool and needs the
  temporary directory and build outputs on the same local NTFS volume.
* `--stage-objects [directory|tag|group|delta|digest|journal]` requires
  `--incremental-link`. The default uses a directory. The
  [tag variant](tuning.md#changing-only-the-temporary-filename) keeps
  rustc's existing directory. The checkpoint writer requires digest or
  [journal staging](tuning.md#remembering-link-inputs-in-a-session)
  whenever incremental linking is enabled. Journal runs record
  `input_history` for each compiler. A null entry means the reservation
  was unavailable. Each entry counts comparisons, ordinary names retained
  by comparison and inputs given a digest name. A refreshed private
  input can also match the previous digest. New compilers record that
  overlap as `refreshed_matches` when present. Only a separate
  `--diagnose` run reports LINK's actual decision. English verbose logs
  can also identify an added object as the reason for a full link.

Keep the same layout for priming and measurement unless measuring a switch.

The optional `--host-opt-level`, `--codegen-units` and `--lto-off` settings change Cargo's release profile for **every** selected mode. Use matching arguments for `prime` and `run`. These settings can change build-script inputs, the generated machine code and the cost of cold builds. The default HTML comparison rejects these runs.

To test [function isolation](tuning.md#isolating-one-function-in-a-full-partition)
with the same experimental compiler in both arms, compare `--isolate-cgu
control` with `--isolate-cgu one`. Only the session uses this compiler.
`isolated_compiles` counts invocations that made a placement and
`retained_compiles` counts those that kept one from a previous session.
The trace records a null placement if the compiler used its usual layout.

The [module experiments](tuning.md#adding-or-removing-a-rust-module) use
`--cgu-groups` in place of `--isolate-cgu`. Select `record` for rustc's
ordinary merger or `keep` to preserve a grouping with the same inputs.
`adapt` adds support for a small number of new or removed modules.
`caller` tries to put a new module beside its only caller. `focus` can
isolate one changed module when the input set stays the same.
`feedback` waits for a repeated change and a high measured LLVM
optimization count before separating a module. `pool` also permits
the first layout to come from a compatible peer. All these settings
need the experimental compiler. `plans_reused` counts accepted placements.
`layout_shared` counts those taken from the shared directory and
`layout_published` counts successful publications. Use `--diagnose`
separately for object reuse.

For the [parallel lowering experiment](tuning.md#asking-rustc-to-lower-items-in-parallel),
use `--prefetch-hir --frontend-jobs 4` on the session run. Compare with
`--object-batch control --frontend-jobs 4` to keep the same experimental
compiler and frontend pool. The driver reports how many items it requested,
time through indexing and total time spent in the hook. These intervals
include work that the usual crate walk would have requested later.
