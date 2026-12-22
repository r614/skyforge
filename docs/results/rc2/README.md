# Skyforge 0.0.2 measurements

Start with the [Cargo baseline correction](probes.md) and the
[paired ripgrep results](dependencies.md). Some older Linux comparisons
charged Cargo for three avoidable compiler probes per command.

The [compiler experiments](compiler.md) cover Windows and Linux on WSL2.
The [range and operator checks](compiler.md#changing-the-range-without-recompiling-its-callers)
measure which edits kept every downstream native object.
[Reducing cross-crate inlining](compiler.md#keeping-larger-functions-out-of-their-callers)
improved arithmetic edit time but made the formatting loop slower.
[Isolating one integer operation](scalar.md) kept every test object
through arithmetic edits and measured the runtime cost of the extra call.
The [mask and comparison checks](scalar.md#masks-and-comparison-thresholds)
also cover changes in source positions and edits to two constants in one function.
[Reusing diagnostic paths](compiler.md#reusing-public-paths-in-diagnostics)
reduced frontend time and peak memory with mixed wall-time results.
The [ripgrep dependency results](dependencies.md) compare Cargo and
Skyforge from the first checkout through concurrent warm edits.
The [ripgrep archive experiment](archives.md) separates warm edits from
rebuilding a second checkout and resetting just one test history on Linux.
[Partial ELF links](elf.md) measure the validation and final link costs
of combining unchanged ripgrep objects. A [DWARF reuse probe](elf.md#reusing-the-debug-sections-in-a-private-test-image)
matched four full links byte for byte. Verifying the complete images
still requires the ordinary linker.
The [Windows memory report](windows-memory.md) measures private commit
at linker startup and the time spent reclaiming unused heap pages.
The [Linux memory report](linux-memory.md) separates page cache, live
compilers and idle retention. The [restart check](restart.md) covers
preserving and resetting incremental links on Windows. The
[session checks](sessions.md) measure the cost of restarting Cargo
in a third checkout and of retaining additional processes. The
[explicit shutdown checks](sessions.md#closing-idle-sessions) cover
a busy host, a racing client and a fresh start with two linker histories.
[Tests with procedural macro dependencies](macro-workers.md) measure the
cost of retaining a compiler that doesn't load the macro on ordinary edits.

## Combining shared history with persistent tests on Windows

The portable prepared component ran `skyforge share test` on two itoa
copies with the CPU limits, edits and paired controls described below.
Rustc loaded the first checkout's dependency graph even when the two
manifests produced different output directory names. On a separate
unchanged synthetic crate it reran zero type checks but regenerated all
16 native objects. With the [relative output directory](../../driver.md#shared-incremental-sessions),
15 of 16 objects survived a divergent edit on both Windows and Linux under
WSL. The remaining checks covered private edits, a moved target marker,
compile errors and the output of each test binary.

| Warm medians, Cargo → Skyforge | Wall ms | Job CPU ms | Compiler CPU ms | Linker CPU ms | Peak private WS MiB | Peak private commit MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Two workers per copy](copies-composed-copy.jsonl) | 481 → 320 | 945 → 641 | 508 → 461 | 172 → 148 | 132 → 90 | 368 → 393 |
| [One worker per copy](copies-shared-one.jsonl) | 487 → 352 | 914 → 688 | 492 → 469 | 180 → 141 | 132 → 78 | 376 → 382 |

The first row's serial setup took 909 ms for the producer and 571 ms for
the newcomer, versus 624 and 619 ms with Cargo. These are single samples.
The second copy retained ten of twelve original native objects. After
four warm edits the two copies still linked 20 of 24 to the baseline.
These runs used private copies of pre-LTO bitcode. Both modes ran all
11 tests outside each timed wave. Unchanged waves took 89 → 17 ms in
the first run. One idle worker per copy retained 30 MiB of private
resident memory in total, versus 44 MiB for two per copy. Cargo exited.

```sh
python tools/profile_processes.py --itoa target/probe-itoa --share --copies 2 --cpus 4 6 10 12
```

Add `--one` for the second row. Use the committed revision for the
corresponding component build. Job CPU has coarse resolution and may
read zero for a short command.

### Bitcode and idle memory

After linking finalized bitcode, the [portable component](copies-linked.jsonl)
kept 22 of 24 pre-LTO files and 20 of 24 objects linked to the baseline
after the fourth pair of edits. Median wall time was 480 → 318 ms. The
earlier 481 → 320 ms result gives no evidence of a warm latency win from
hard links. The second checkout wrote 4.84 vs 4.91 MiB during serial setup.
The late-checkout integration fixture retained 60 of 62 native objects and
60 of 62 bitcode files. Across the store its distinct file lengths fell from
14,437,395 to 13,849,931 bytes and allocated space from 14,811,536 to
14,045,576 bytes. This includes private metadata. Test both publication
and invalidation with `python tools/check_persistent.py --shared-only --race`.

A fresh [query-only control](copies-v3-frontend.jsonl) measured 485 → 304 ms.
The two Skyforge policies each read 20.5 MiB per edit wave, 12.4 MiB in
the linker. This differs from earlier runs and measures logical transfers.
The [MSVC experiment](copies-native-share.jsonl) before the bitcode change
measured 491 → 326 ms with shared histories.

These repeat runs compare returning free heap regions after each compiler
request. Use the same portable command above with and without `--trim`.

| Mode | Wall ms | Job CPU ms | Peak private WS MiB | Peak private commit MiB | Retained private WS MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Regular](copies-retained.jsonl) | 516 → 339 | 1008 → 695 | 138 → 91 | 374 → 388 | 0 → 45 |
| [Trim](copies-trimmed.jsonl) | 519 → 346 | 953 → 656 | 139 → 83 | 379 → 387 | 0 → 24 |

The retained memory improvement was clearer than the effect on elapsed time.
Both still used more peak private commit than their respective Cargo controls.

## Two simultaneous itoa edits with the prepared compiler

Two disposable copies, one Cargo job per copy, logical CPUs 4, 6, 10 and
12 on the Windows host. Both modes used Rust 1.100.1 MSVC and release
incremental builds. The Skyforge arm used the experimental native driver
and a shared frontend directory. Both arms had private Cargo output
directories. We primed serially, then launched different edits concurrently
in four alternating rounds. Each sample includes both CLI processes.
Each copy has its own expected result. Test commands ran all 11 tests on
one test thread per copy. For compile-only commands the harness verified
the same binaries outside the timed wave.

| Median, Cargo → Skyforge | Wall ms | Job CPU ms | Compiler CPU ms | Linker CPU ms | Peak private WS MiB | Peak private commit MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Compile only](copies-native.jsonl) | 546 → 316 | 969 → 594 | 531 → 438 | 195 → 102 | 130 → 92 | 369 → 385 |
| [With tests](copies-test.jsonl) | 627 → 368 | 1047 → 633 | 555 → 469 | 219 → 94 | 137 → 95 | 375 → 387 |
| [Compile only, one worker](copies-one.jsonl) | 511 → 325 | 977 → 648 | 508 → 508 | 219 → 70 | 137 → 77 | 378 → 363 |
| [Compile only, periodic saves](copies-checkpoint.jsonl) | 537 → 315 | 1031 → 586 | 586 → 445 | 188 → 94 | 137 → 90 | 373 → 377 |

Compile-only logical transfers were 43.0 → 8.4 MiB read and 8.3 → 4.1 MiB
written. The two-worker run retained 45 MiB of private resident pages after
an edit (one worker per copy retained 31 MiB). Summed peak working sets,
including potentially duplicated shared pages, increased from 281 to 379 MiB.
The controls vary between trials. These numbers measure the combined path.
They cannot isolate the effect of sharing individual queries. See below for
Job methodology, the fixture revision and the setup for LAUNCHER.

```sh
python tools/profile_processes.py --itoa target/probe-itoa --launcher LAUNCHER --frontend --copies 2 --cpus 4 6 10 12
```

Append `--run-tests`, `--one` or `--checkpoint` separately for the other rows.

## Handing off finalized frontend state before linking

Two cold compilers, 128 shared functions with closures, different function
bodies and compile-time environment variables. Each executable was run and
checked independently. A subsequent invalid edit had to fail with E0308.
Each row uses two alternating trials per policy. CPU is the sum of the
compiler process deltas around rustc, excluding linker children. The
experiment bypasses scheduler admission to isolate the handoff.

| Host | Control | Control → handoff wall ms | Control → handoff compiler CPU ms |
| --- | --- | ---: | ---: |
| [Windows, two CPUs](offer-early.jsonl) | Independent | 297.6 → 353.9 | 312.5 → 210.9 |
| [Windows, one CPU](offer-contended.jsonl) | Independent | 551.3 → 488.1 | 265.6 → 242.2 |
| [Windows, two CPUs](offer-late.jsonl) | Wait through link | 442.7 → 345.5 | 257.8 → 242.2 |
| [Linux WSL, two CPUs](offer-linux-early.jsonl) | Independent | 172.4 → 251.4 | 170.2 → 115.2 |
| [Linux WSL, two CPUs](offer-linux-late.jsonl) | Wait through link | 336.4 → 227.8 | 112.8 → 114.2 |

The independent arms ran 264 type-check and 264 borrow-check providers.
Both waiting policies ran 134 of each. Local optimized MIR providers
went from 14 to 9. The handoff reduced elapsed time compared with
waiting for the full link. On two CPUs it still delayed the wave compared
with immediate independent compilation. Waiting remains opt-in.

```sh
python tools/check_frontend_flight.py --link --rounds 2 --cpus 6 12
python tools/check_frontend_flight.py --link --rounds 2 --cpus 6 12 --late-control
python tools/check_frontend_flight.py --link --rounds 2 --cpus 6
```

## Repeated edits to a second generic function

The fixture first changes a function with two concrete instantiations.
It then edits a second function in the same original codegen unit five
times. The table compares keeping one isolated definition to keeping both.
Each cell shows median ms for four warm follow-up edits. All outputs ran
against independent oracles. Both arms use rustc's normal optimization
settings and the same prepared driver. These are direct compiler times.

| Platform | CGU cap | One slot | Automatic | Backend submit + join, one → automatic |
| --- | ---: | ---: | ---: | ---: |
| Windows MSVC | 8 | 204 | 153.5 | 61.4 → 19.4 |
| Windows MSVC | 32 | 202 | 166.5 | 61.3 → 25.6 |
| Linux GNU under WSL | 8 | 202.5 | 196.5 | 23.4 → 7.0 |
| Linux GNU under WSL | 32 | 193.5 | 174.5 | 23.1 → 6.5 |

Both platforms used logical CPUs 6 and 12 as reported by the guest or
host. The first split for the neighbor at cap 8 cost 235 vs 203 ms on
Windows. Later edits replaced one 462–465 byte object instead of roughly
18.5 KB. The first function's object survived with its original file
identity, timestamp and bytes. Renaming the first function removed its
old placement. An earlier unrestricted WSL run at cap 8 regressed from
179 to 256.5 ms despite shorter backend intervals. Treat the wall times
as sensitive to scheduling and link variance.

```sh
python tools/check_functions.py --units 8 --neighbors --cpus 6 12
python tools/check_functions.py --units 32 --neighbors --cpus 6 12
```

Use Python with `psutil==7.1.3` for `--cpus`. On Linux the measurements
used `taskset -c 6,12` before the command and omitted `--cpus`.

## Where a 296 ms edit went

Using the same itoa edit as below, we traced a new [296 ms
invocation](edit-performance.jsonl) (one worker, edit 2). The earlier
sample lacked the phase markers. Times in this table partition wall
time for a single invocation. They are rounded to the nearest tenth.

| Step | ms |
| --- | ---: |
| CLI and IPC outside the Cargo cycle | 14.4 |
| Cargo preparation | 2.1 |
| Other build work outside the two compiler requests | 24.4 |
| Library rustc request, including archiving | 60.5 |
| Test expansion and analysis | 30.5 |
| Test backend submission | 37.9 |
| Test backend join | 67.3 |
| Test link | 46.5 |
| Other test compilation work | 12.3 |

The test kept 10 of 11 pre-LTO files and 9 of 11 objects by identity,
mtime and bytes. The edited generic function has five instantiations.
Even eliminating the entire CLI, IPC and graph preparation would leave
about 280 ms. A 10× improvement on a 457 ms build gives the **whole**
command 45.7 ms, roughly the cost of linking alone in this sample.

### Matched process trees

Windows 11, Rust 1.100.1 MSVC, i9-12900K, one itoa checkout, one build
job. Both arms in each pair ran on logical CPUs 6 and 12. The benchmark
restricts its own affinity only when asked. Skyforge does not change
affinity or process priority. With the same tracing, the median two-worker
edit was [285.5 ms on those cores](edit-performance.jsonl) and
[524.5 ms on CPUs 20 and 22](edit-efficiency.jsonl). Absolute times
across trials are sensitive to placement.

Four alternating warm pairs per run, same release settings, test execution
outside the timed interval. Each row shows medians for Cargo → Skyforge.
The first row measures the portable driver before the driver file guard.
The other rows use an experimental MSVC compiler with the guard and direct
link inputs. Each comparison has its own Cargo control.

| Run | Edit ms | Unchanged ms | Tree CPU ms | Compiler CPU ms | Link CPU ms | Peak private resident MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Portable](session-performance.jsonl) | 457 → 285.5 | 81 → 14.5 | 406 → 281 | 219 → 211 | 78 → 47 | 67.8 → 46.9 |
| [Native, full saves](job-native-save.jsonl) | 495.5 → 279 | 84.5 → 14.5 | 484 → 289 | 297 → 219 | 78 → 39 | 67.1 → 46.5 |
| [Native, periodic saves](job-native-final.jsonl) | 473.5 → 279.5 | 83 → 20.5 | 430 → 258 | 258 → 188 | 78 → 39 | 67.3 → 41.0 |

These are small, single-checkout trials. The Job CPU counter includes the
observer. Compiler and linker CPU are sampled by process and can miss
short-lived processes. With full saves the native arm used 4.2 vs 21.5 MiB
logical reads and 2.1 vs 4.1 MiB logical writes. Peak private commit was
191.1 vs 192.3 MiB. Summed working sets were **higher** at 196.2 vs
143.2 MiB and may count shared pages repeatedly. Skyforge retained 22.4 MiB
private resident after an edit until idle shutdown. Cargo exited.

### Passing unchanged objects to the linker

A separate control changes just the input path policy in the same
experimental driver, with the same release and ThinLTO settings. Six warm
edits per arm. Counts below sum file links over the edits. Times are
medians. Each output ran all 11 tests. Both policies kept nine objects
and reoptimized two units on every edit.

| Save policy | Hard links | Materialization ms | Command ms |
| --- | ---: | ---: | ---: |
| [Every edit](borrow-final-save.jsonl) | 108 → 54 | 11.88 → 6.04 | 267.07 → 262.69 |
| [Every third edit](borrow-final-check.jsonl) | 72 → 18 | 7.68 → 0.38 | 263.56 → 253.26 |

The driver holds rustc's read lock through the link and pins the selected
local NTFS files. MSVC still creates a fresh executable. No changed object
is skipped and this does not enable MSVC `/INCREMENTAL`. Saving every edit
remains the default. Use the prepared setup and fixture below, select
appropriate logical CPU numbers for your host, then run these one at a time.

```sh
python tools/profile_edit.py --itoa target/probe-itoa --modes one auto --cpus 6 12
python tools/profile_processes.py --itoa target/probe-itoa --cpus 6 12
python tools/build_experiment.py --bitcode --host-units 1
```

Pass the path to the printed driver's sibling `skyforge.exe` in LAUNCHER.

```sh
python tools/profile_processes.py --itoa target/probe-itoa --launcher LAUNCHER --cpus 6 12
python tools/profile_processes.py --itoa target/probe-itoa --launcher LAUNCHER --cpus 6 12 --checkpoint
python tools/check_link_inputs.py --itoa target/probe-itoa --launcher LAUNCHER --cpus 6 12
python tools/check_link_inputs.py --itoa target/probe-itoa --launcher LAUNCHER --cpus 6 12 --checkpoint
```

## Automatic persistence and function isolation

Same itoa revision and single-job protocol as the earlier 296 ms result
below. The new arm used the prepared component with its defaults and no
session flags. All 11 tests ran outside each timed pair. Both arms now
use absolute executable paths. Compare within a run because the host's
absolute timings varied substantially.

| Warm command | Cargo ms | Skyforge ms | Ratio of medians |
| --- | --- | --- | ---: |
| Edit | 848, 870, 808, 943 | 542, 564, 556, 598 | 859 / 560 = 1.53× |
| Unchanged | 114, 147, 150, 121 | 37, 15, 28, 31 | 134 / 29.5 = 4.54× |

Separate Windows Job measurements include a sampler in each process tree.
All numbers below are medians for **edits**. CPU attribution uses observed
process handles and may miss short-lived processes. Total Job CPU covers
the full tree. Memory columns are sampled peaks in MiB. Private WS counts
resident pages private to the processes. Total WS can count shared compiler
and LLVM pages multiple times. Private commit includes non-resident pages.

| Launch path | Wall ms | Job CPU ms | rustc CPU ms | Link CPU ms | Private WS | Total WS | Private commit |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Direct Cargo](session-direct.jsonl) | 890 | 859 | 500 | 141 | 67.7 | 144.1 | 185.4 |
| [Direct Skyforge](session-direct.jsonl) | 567.5 | 547 | 414 | 86 | 41.9 | 189.8 | 195.7 |
| [Cargo via rustup](session-proxy.jsonl) | 987.5 | 938 | 516 | 141 | 69.7 | 154.5 | 187.5 |
| [Skyforge with rustup](session-proxy.jsonl) | 645.5 | 734 | 430 | 125 | 45.3 | 192.4 | 198.5 |

Direct Skyforge retained 19.7 MiB of private resident memory at the end
of an edit. Cargo exited. Median logical reads/writes were 11.1/2.1 MiB
for Skyforge and 21.5/4.1 MiB for Cargo. Unchanged commands took 136 and
27.5 ms on the direct path and 218 and 109.5 ms with rustup, respectively
for Cargo and Skyforge. Unchanged Skyforge commands read more data than
Cargo (1.7 vs 0.85 MiB). Logical transfers include cached and non-disk I/O.

In a separate traced run the median edit took 549.5 ms. Cargo reused its
graph and two workers. The library request took 99.4 ms and the integration
test request took 401.3 ms. Inside the test request, expansion plus analysis
took 62.4 ms, backend submission 83.8 ms, joining 136.3 ms and linking
82.8 ms. Graph preparation took 3.6 ms. Time outside the Cargo cycle was
23.8 ms. These are separate medians of wall intervals. Backend work can
overlap with other phases. The original 296 ms sample lacks these markers.

The changed generic body retained 10 of 11 pre-LTO files and 9 of 11 native
objects in the test crate. This requires unchanged file identity, mtime
and SHA-256. An explicit LTO-off control kept 10 objects and took 463.5 ms.
It changes optimization settings and is excluded from the comparisons.
The bundled LLD linker also regressed in a separate trial, from 86 to 479 ms
for the test link. Neither setting is enabled automatically.

### Focused codegen check

The direct driver fixture has 128 neighboring generic definitions and
two instances of the edited definition. Four alternating warm edits after
the first split give these medians in ms. Each binary ran against a fresh
oracle. A neighbor edit retained the dedicated object and a rename dropped
its old placement. Both arms used the same prepared driver and group policy.

| Host | CGU cap | Off | Automatic | Submit + join off | Submit + join automatic |
| --- | ---: | ---: | ---: | ---: | ---: |
| Windows MSVC | 8 | 357 | 245.5 | 137.0 | 33.7 |
| Windows MSVC | 32 | 361 | 258.5 | 136.8 | 47.7 |
| Linux GNU under WSL | 8 | 144.5 | 137.5 | 23.6 | 5.8 |
| Linux GNU under WSL | 32 | 156.5 | 131.5 | 24.0 | 6.2 |

On Windows the first split rebuilt four objects at cap 8 and two at cap
32. Subsequent edits rebuilt one object of 611 bytes instead of 18,881.
The automatic threshold leaves small groups alone. These are compiler
microbenchmarks, separate from the Cargo comparison. Earlier local
portable builds could silently skip applying the partition patch inside
the enclosing Git repository. Setup now checks for the hooks, and CI
requires actual split and reuse evidence.

Use the prepared launcher and a fresh fixture from the instructions below.

```sh
python tools/check_persistent.py --timing --itoa target/probe-itoa --auto
python tools/profile_edit.py --itoa target/probe-itoa --modes auto lto-off
python tools/profile_edit.py --itoa target/probe-itoa --modes auto --proxy
python tools/check_functions.py --units 8
python tools/check_functions.py --units 32
```

For the Windows counters, use Python with `psutil==7.1.3` installed.

```sh
python tools/profile_processes.py --itoa target/probe-itoa
python tools/profile_processes.py --itoa target/probe-itoa --proxy
```

## Separate CLI processes and shared frontend work

**Historical startup caveat.** The older timing script passed a modified
PATH to its children but invoked an unqualified `cargo`. Reproduction on
Windows observed both the rustup proxy and Cargo in that arm. The prepared
launcher was invoked by its absolute path. Treat the ratios in this
section as confounded. Use the matched comparisons above.

Windows, Rust 1.100.1, one build job, one checkout of itoa
at `e2766b868e4ac1ae2bf5bea1ac43d4c0da23b899`. Each invocation launched
a new CLI process for `test --release --frozen --test test --no-run` with
incremental compilation enabled and the pinned toolchain first on PATH.
After priming both target directories, four rounds alternated the order.
The harness ran the resulting 11 tests outside each timed pair.

| Wall time in ms | Cargo samples | Persistent Skyforge samples | Median speedup |
| --- | --- | --- | --- |
| Edited | 494, 516, 492, 507 | 310, 296, 296, 295 | 500.5 / 296 = 1.69× |
| Unchanged | 121, 124, 121, 121 | 26, 26, 25, 33 | 121 / 26 = 4.65× |

The prepared arm combines Cargo graph reuse, compiler workers and the
Windows test runtime. This measures the combination within the idle window.
It excludes the first launch and does not measure CPU, memory or scaling.

Separately, two independent Cargo projects with 120 identical functions
and different tests took 487 and 424 ms. The last compiler pass went from
123 type-check, 123 borrow-check and 4 local optimized MIR provider calls
to 1, 2 and 2. Both binaries passed. In a direct driver control with
identical edited input, cold and seeded runs took 153 and 149 ms despite
provider counts dropping from 124/124/5 to 2/2/2. These single observations
show rustc skipping work, with little change in total driver time.
The checkpoint contains only the dependency graph and query cache.

After preparing the pinned components, use a fresh scratch location.

```sh
python tools/check_persistent.py
python tools/scaling.py prepare itoa --root target/probe-itoa --count 1
python tools/scaling.py prime --root target/probe-itoa --count 1 --batch 1 --modes cargo
python tools/check_persistent.py --timing --itoa target/probe-itoa
```

## Scoped startup and mapping probes

On the same Windows host with one Cargo job, I alternated the previous
prepared launcher and a build overlapping Cargo and rustc version checks
against one warm itoa checkout. Each ran `session test --release --offline
--locked --test test --no-run` with `q` on stdin. Excluding the first launch
per binary, wall times in ms were 441, 384, 431, 354, 434 (median 431)
and 344, 384, 299, 376, 298 (median 344). These include process startup and
shutdown. Launcher directories differed. This small comparison cannot
isolate the cost of each probe.

[The reader probe](../../../tools/check_retention.rs) compared 100 guarded
opens of the installed Rust 1.100.1 libstd metadata on NTFS. Fresh mappings
took 7.28 and 7.06 ms, retained mappings took 4.48 and 3.67 ms. It checks
the initial bytes and requires every retained open to hit. This excludes
rustc decoding and compilation. For an experimental Windows worker built
with `--sysroot-view`, set `SKYFORGE_SYSROOT_VIEW=read` and
`SKYFORGE_SYSROOT_RETAIN=1` to try it. Mapping retention is limited to 32
files and 32 MiB per worker and can prevent replacement until that worker
exits. The standard prepared driver does not include this experiment.

## Three concurrent copies

Three simultaneous itoa worktrees, Windows 11, 24 logical CPUs, Rust 1.100.1.
Each row shows medians over three warm edit waves. Cargo used its normal
scheduler. Skyforge had three compiler slots. Test execution and the opening
wave are outside these numbers. Peak commit is the Windows Job peak, not RSS.
The small fixture and short trials limit generalization.

| [Final comparison](test151.jsonl) | Wall seconds | CPU seconds | Peak commit MiB |
|---|---:|---:|---:|
| Cargo | 0.871 | 2.469 | 592 |
| sccache | 0.907 | 2.656 | 602 |
| CLI | 0.945 | 2.828 | 597 |
| Share | 1.008 | 2.797 | 586 |
| Prepared one-shot | 0.873 | 2.672 | 623 |
| Prepared session | 0.591 | 1.734 | 617 |

The standard wrapper reserves a link slot for the entire test compilation.
With [two slots](test101.jsonl) the third build waited. Moving to
[three slots](test111.jsonl) cut median wall time from 1.359 to 0.951 s
while peak commit rose from 411 to 631 MiB. Cargo measured 0.844 and
0.865 s respectively. These were separate runs on the same binaries.
The [new default](test131.jsonl) measured 0.963 s against Cargo at 0.852 s.
The remaining one-shot overhead has not been isolated.

A [standard session](test121.jsonl) already managed 0.541 s. The
[combined driver](test141.jsonl) measured 0.536 s in another wave.
The difference is too small to attribute a speedup to combining the hooks.
The session advantage includes persistent Cargo and worker reuse.

Run from a checkout with a prepared compiler and sccache installed.
Prime with one build at a time. The prepared session flag selects the
partition driver instead of the unmodified session driver.

```sh
cargo build --release --locked -j1
python tools/scaling.py prepare itoa --root scratch --count 3
python tools/scaling.py prime --root scratch --count 3 --batch 1 --modes cargo sccache cli share prepared session --prepared-session
python tools/scaling.py run --root scratch --count 3 --first-edit 151 --rounds 3 --jobs 3 --modes cargo sccache cli share prepared session --prepared-session > final.jsonl
```

To isolate admission, run only `--modes cargo cli` with `--link-jobs 2`
and then `--link-jobs 3` using distinct first edits.

# Windows 0.0.2 development measurements

Three simultaneous itoa worktrees, Rust 1.100.1, Windows 11, 24 logical CPUs.
Each cell is a median across three warm edit waves. Test execution was outside
the timed interval. [Raw results](itoa.jsonl) include the exact compiler,
checkout, executable digests and per-wave counters. These early binaries
precede the final changes to admission and compiler routing.

| Mode | Wall seconds | Process tree CPU seconds |
| --- | ---: | ---: |
| Cargo | 1.068 | 2.781 |
| sccache | 1.172 | 3.156 |
| CLI | 1.556 | 3.297 |
| Share | 1.659 | 3.219 |
| Prepared | 1.504 | 3.141 |

All three Skyforge configurations regressed on this workload. The small sample
cannot isolate the cost of link admission from other overhead.

A single-worktree ripgrep pilot also regressed. Recorded median wall times were
2.124 s for Cargo, 2.181 s for sccache, 2.237 s for CLI and 2.550 s for share.
The raw ripgrep file was lost in an unexpected shutdown. Treat those numbers
as provisional until repeated.

## Repeat with current binaries

Prepare the [compiler component](../../usage.md#repeat-tests-in-a-session)
first and make sccache available on PATH. Use an unused scratch directory.
The CLI defaults to the release binary. Pass --cli PATH to both prime and
run to test an installed binary. The prepared arm uses the source build.

```sh
cargo build --release --locked
python tools/scaling.py prepare itoa --root scratch --count 3
python tools/scaling.py prime --root scratch --count 3 --batch 1 --modes cargo sccache cli share prepared
python tools/scaling.py run --root scratch --count 3 --first-edit 70 --rounds 3 --modes cargo sccache cli share prepared > trial.jsonl
python tools/scaling.py summarize trial.jsonl
```
