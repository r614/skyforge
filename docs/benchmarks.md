# Skyforge performance log

The [0.0.2 compiler experiments](results/rc2/compiler.md) cover shared
frontend results, edited functions and incremental links. See the
[Linux memory trials](results/rc2/linux-memory.md) for two concurrent
builds, idle costs, shutdown and raw cgroup measurements.

## Adaptive scheduling under memory pressure

Run `python tools/bench_pressure.py` on Windows after `cargo build --release --locked`.
Four independent synthetic projects shared a 12-job ceiling on a 24-thread,
32 GB machine while a Linux compiler build ran in WSL. Two runs per mode
gave these medians. CPU time covers direct rustc children only.

| Admission | Wall time | Compiler CPU |
| --- | ---: | ---: |
| Fixed | 4.31 s | 30.94 s |
| Adaptive | 4.88 s | 25.69 s |

With about 10% of physical memory available, the adaptive budget dropped
to six jobs. Builds took 13% longer despite 17% lower measured compiler CPU.
Background load varied and this small sample does not establish a memory
saving. Adaptive scheduling remains opt-in with `SKYFORGE_ADAPTIVE=1`.

## Holding codegen groups and linker names steady, 2026-12-15

Adding or removing a private helper module in each copy of Cargo
triggered much more compilation than changing an existing function.
The [three-way Windows comparison](scaling.md#stable-linker-filenames-on-module-edits)
measured six synchronized edits through `--no-run`. At 3, 5 and 10
worktrees unrestricted Cargo took 14.64, 21.91 and 39.31 s per median
wave. With sccache it took 14.63, 22.04 and 39.28 s. The experimental
development compiler took **4.73, 5.99 and 8.60 s**.

At ten worktrees total CPU fell from 4,335 to 510 s across the edits,
including 4,167 versus 441 s in rustc. Median peak private working
set fell from 7.23 to 5.44 GiB. The sessions kept about 433 MiB
committed between builds. Including the opening edit, Cargo took
274.46 s and Skyforge took 78.63 s. The slow first repeat spent
over six seconds in preparation before rustc started. This
development configuration changes MSVC linker optimizations and
uses more disk space.

## Avoiding repeated object and bitcode copies, 2026-12-15

On Cargo's library tests, the [Windows development compiler](scaling.md#retained-objects-on-function-edits)
took 3.58, 4.61 and 6.69 s to build one-function edits in 3, 5 and 10
worktrees concurrently. Unrestricted incremental Cargo took 5.53, 7.64
and 11.99 s. Adding sccache gave 5.60, 7.76 and 12.26 s. Medians cover
six warm edits through linking with `--no-run`. All programs were
checked separately.

At ten worktrees this saved 35% of CPU time across the six edits and
cut median peak private working set from 6.70 to 5.29 GiB. The opening
command on warm targets took 23.73 s versus Cargo's 13.66 s. Including
it yields 65.41 s versus 86.78 s. The ten sessions kept 447 MiB of
private commitment between builds. This experiment changes linker
optimizations and needs more disk space.

## Concurrent warm builds through linking, 2026-12-14

In the [three-way comparison](scaling.md#updated-measurements), each
worktree changed a different value in the Cargo library and built its
release test executable with `--no-run`. Skyforge sessions improved median
edited wall time by 16–18% across 3, 5 and 10 worktrees. Peak private
memory fell 6–7%. The ten-way median hides two slow waves. All six waves
together took 99.19 s with Skyforge, 96.13 s with Cargo and 94.87 s with
sccache. The [tuning log](tuning.md) includes unsuccessful experiments,
compiler CPU breakdowns and a lower-memory option.

With [experimental MSVC incremental links](scaling.md#experimental-incremental-links)
the session finished all 18 matched edit waves ahead of both controls.
Median speedups over unrestricted Cargo were 1.43×, 1.51× and 1.67×.
The threefold increase in test image size and different linker
optimizations keep this a development option.

## Upstream Cargo and sccache on Windows, 2026-12-14

In the [large project comparison](comparison.md), three fresh release
builds of Cargo's library tests took 244.36 s with unrestricted Cargo,
284.82 s with sccache and 278.69 s with Skyforge scheduling. Scheduling
reduced peak private memory from 11.37 to 4.65 GiB. All three modes took
about 33 s for another edit. A [separate cache probe](comparison.md#why-the-dependency-cache-missed)
isolates one source of duplicate compilation across copies.

## Cargo test sessions on Windows x64, 2026-12-14

The [session benchmark](oss.md#stable-cargo-test-sessions) uses Rust and Cargo 1.100.1 on Windows 11 with an i9-12900K, 24 logical CPUs and 32 GB of RAM. Each wave runs three independent copies of one upstream test binary. The workloads are itoa's 11 tests, regex's 65 tests plus one ignored, and ripgrep's 115 tests. Each includes a test that reads the checkout's expected answer from disk. Every command runs a fresh test process. No test outcomes are cached.

### Final paired comparison

The [six-round run](results/windows/session-final.jsonl) at `e534fe2` compares ordinary warm incremental Cargo, unrestricted sessions with the split runtime where eligible, and the prepared launcher with its default two-link budget. All 324 measured test invocations matched the test manifests and outcomes of the earlier run. All 216 repeated session requests hit the validated graph. Stock Cargo's compiler probe cache stayed unchanged. The table reports medians across waves. A ratio above 1 means lower latency than Cargo.

| Project | Mode | Edit, ms | Edit speedup | CPU, ms | Peak private, MiB | Peak working set, MiB | Unchanged, ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| itoa | Cargo | 596 | 1.00× | 1,789 | 562 | 441 | 120 |
| | Split | 336 | 1.78× | 1,094 | 557 | 428 | 25 |
| | Scheduled | 402 | 1.48× | 1,141 | 409 | 439 | 25 |
| regex | Cargo | 1,888 | 1.00× | 7,781 | 913 | 1,220 | 574 |
| | Split | 1,577 | 1.20× | 7,555 | 945 | 1,360 | 428 |
| | Scheduled | 1,712 | 1.10× | 6,766 | 802 | 1,058 | 433 |
| ripgrep | Cargo | 1,357 | 1.00× | 4,969 | 786 | 865 | 250 |
| | Split | 1,287 | 1.05× | 4,656 | 799 | 887 | 89 |
| | Scheduled | 1,502 | 0.90× | 4,477 | 802 | 705 | 99 |

**The default session reduced CPU time on all three workloads. It did not reach 10×.** The two-link budget cut peak private memory by 27% on itoa and 12% on regex. Ripgrep took 11% longer and used 2% more peak private memory, though its sampled working set fell. Removing the limit improved wall time on every project in this run. Each edit still invoked rustc for every dirty unit. On ripgrep both session modes kept ordinary linkage.

The prepared launcher took 214, 744 and 393 ms to open on warm targets, versus Cargo's 120, 576 and 255 ms. After an edit the three open sessions together retained a median 60, 77 and 38 MiB of private memory respectively. Ordinary Cargo exited. The session timeout bounds this cost. Working sets include repeated mappings of shared libraries and cannot establish physical memory savings. Sampling can miss brief peaks. See the [measurement notes](oss.md#stable-cargo-test-sessions) for CPU accounting and the raw per-command latencies.

| Edited command, ms | Cargo p50 | Scheduled p50 | Cargo p95 / p99 | Scheduled p95 / p99 |
| --- | ---: | ---: | ---: | ---: |
| itoa | 583 | 366 | 611 | 423 |
| regex | 1,884 | 1,488 | 1,932 | 1,753 |
| ripgrep | 1,349 | 1,274 | 1,430 | 1,517 |

Each row pools 18 individual commands per mode. Both nearest-rank tail percentiles select the maximum. Ripgrep's median individual command improved even as the last command delayed the wave. These small samples describe this machine and test selection.

### Ripgrep link budget

These follow-ups varied the global link slots and per-copy Cargo job count. Each used the prepared launcher, three copies and six measured rounds. Each cell shows unrestricted Cargo → scheduled session for the same run. The numbers are medians of edited waves. All 115 tests matched, including the changed result in each copy.

| Link slots | Scheduled jobs per copy | Wall time, ms | CPU time, ms | Peak private, MiB | Peak summed working sets, MiB |
| ---: | --- | ---: | ---: | ---: | ---: |
| 2 | [4](results/windows/session-rg-two-links-jobs4.jsonl) | 1,370 → 1,361 | 5,109 → 4,273 | 786 → 798 | 870 → 705 |
| 3 | [Default](results/windows/session-three-links.jsonl) | 1,375 → 1,301 | 4,922 → 4,852 | 786 → 798 | 868 → 901 |
| 3 | [4](results/windows/session-rg-jobs4.jsonl) | 1,378 → 1,161 | 5,078 → 4,484 | 791 → 799 | 862 → 902 |
| 3 | [2](results/windows/session-rg-jobs2.jsonl) | 1,371 → 1,182 | 4,781 → 4,180 | 789 → 796 | 867 → 901 |
| 3 | [1](results/windows/session-rg-jobs1.jsonl) | 1,369 → 1,201 | 4,977 → 4,008 | 788 → 794 | 863 → 897 |

With two link slots and four jobs per copy the wave finished within 1% of Cargo. Median individual latency fell from 1,364 to 1,121 ms. CPU time fell 16% and summed working sets fell 19%, while sampled peak private memory rose 1.5%. With three slots and four jobs the wave finished 16% sooner and used 12% less CPU time, while peak private memory rose 1%. These are separate runs with different controls. This workload still uses ordinary linkage and fresh compiler processes. The default stays at two link slots given the working set tradeoff.

**For a single cold copy of ripgrep, start with Cargo's default job count.** With three link slots, preparing a private target took a median 15.9 s with the default job count, 28.1 s with four jobs, 38.2 s with two and 64.0 s with one. The corresponding unrestricted Cargo times were 16.1, 16.1, 16.3 and 16.2 s. Trial −3 builds one copy at a time on a fresh target with dependencies already downloaded. Those times are separate from the warm waves.

In a [single-copy check](results/windows/ripgrep-reopen.jsonl) with three link slots, `skyforge session test --release --offline --locked --bin rg` took 16.3 s on a new target. After quitting and reopening with `-j 4`, the same tests ran in 377 ms with zero compiler invocations. Editing the version function and pressing Enter compiled one unit. All three runs passed 115 tests. Projects with build scripts sensitive to the job count can behave differently.

To reproduce, run `python tools/rustc.py --stable session-bench ripgrep --agents 3 --rounds 6 --links 3 --modes cargo scheduled`. Set `--links` to the first column and add `--cargo-jobs N` where the second column specifies a count. To try four jobs in a project, run `skyforge session test --frozen --release -j 4`. For three slots also set `SKYFORGE_LINK_JOBS=3` before starting the first session. A running coordinator keeps the limits it started with.

### What each change contributed

The [six-mode run](results/windows/session-stages.jsonl) used five measured edit waves and five unchanged waves per mode at `ac43513`. All 540 measured test runs agreed on names and outcomes within each project. Every retained graph passed its guard. Later changes added explicit target checks, reader locks, private workspace keys, stable worker slots and a fix for Rust DLL dependencies. Compare modes within a run.

| Median edited wave, ms | itoa | regex | ripgrep |
| --- | ---: | ---: | ---: |
| Unrestricted Cargo | 595 | 1,892 | 1,370 |
| Retained Cargo graph, stock rustc | 495 | 1,751 | 1,243 |
| Graph and rustc workers | 457 | 1,754 | 1,288 |
| Workers and split runtime when eligible | 329 | 1,572 | 1,303 |
| Prepared launcher with two link slots | 386 | 1,829 | 1,578 |
| Split mode plus forced incremental LINK | 336 | 1,573 | 1,321 |

The retained graph and a warm LLVM process each reduced itoa latency. Its split test runtime made the largest additional difference. Across 15 edits the split arm dispatched 30 commands to already-running workers for itoa, 15 for regex and zero for ripgrep. All 15 edited executions each of itoa and regex imported the same private runtime file as the preceding request in that checkout. Ripgrep used the static path. Its [Windows configuration](https://github.com/BurntSushi/ripgrep/blob/4649aa9700619f94cf9c66876e9549d83420e16c/.cargo/config.toml) requests a static C runtime and the selected target has a procedural macro dependency. The split runtime and worker exclusions preserve those requirements.

On a prepared target, the first scheduled invocation took 206, 764 and 399 ms for itoa, regex and ripgrep respectively. Unrestricted Cargo took 117, 635 and 253 ms. Each opening cost is one observation. This includes version checks and process launches, with the selected toolchain's bin directory already on PATH. Subsequent requests use the existing command. A new private target also incurs a cold build, excluded here.

### Compiler, linker and test execution

* The [compiler-only check](results/windows/session-worker.jsonl) measured four warm edits. Median stock rustc took 169 ms, the one-shot driver 147 ms and a persistent worker 129 ms. The worker retired after 32 requests in a separate lifecycle check. These times exclude Cargo and tests.
* The [MSVC check](results/windows/session-link.jsonl) ran five warm edits per mode. Moving test support into a 1,221,632-byte DLL shrank this fixture's executable from 721,408 to 14,848 bytes. Wall time fell from 441 to 309 ms. Forcing incremental linking grew the executable to 50,176 bytes. LINK confirmed five updates. Median backend link time dropped from 62 to 53 ms but end-to-end time rose to 316 ms. Forced incremental linking stays optional. The suite also exercises allocator, DLL dependency and invalidation cases.
* In the [unchanged regex thread sweep](results/windows/session-load.jsonl), six warm three-copy waves took a median 544 ms unrestricted, 538 ms with four test threads per copy, and 708 ms with one. Aggregate CPU time fell from 3,102 to 2,695 and 2,273 ms. Peak job commit fell from 180 to 162 and 110 MiB. This measures whole jobs. The session suite samples private memory per wave. For a resource-constrained run, try `-- --test-threads=4` while retaining the same tests.

The default and four-thread regex runs each spent roughly 310 ms between the libtest count and result line per copy. A 10× edited wave in the six-mode run would have to finish in 189 ms. Even eliminating compilation and launch would leave the measured test interval above that budget. This observation is specific to this workload and host.

```powershell
python tools/rustc.py --stable worker --rounds 4
python tools/link_checks.py --driver target/stable/release/skyforge-rustc.exe --incremental --rounds 5
python tools/rustc.py --stable oss regex --copies --agents 3 --rounds 6 --modes fresh fresh-threads-1 fresh-threads-4 fresh-threads-8
```

### Session compatibility with sccache

On Windows with sccache 0.18.0, `CARGO_INCREMENTAL=1` and a project `build.rustc-wrapper="sccache"`, two independent copies of the [offline fixture](../tools/check_session.py) ran `skyforge session test --release --frozen --lib` in succession. Both used the same Cargo home and sccache server, with separate default targets. The server reported one Rust miss followed by one Rust hit for the registry dependency. Each unchanged rerun reused the graph and executed its test again. Repeating with a single project and two explicit values of `CARGO_TARGET_DIR` yielded two misses. These are cache observations only. The automated test uses a recording wrapper to verify which invocations reach the cache without requiring a server.

## Compiler retention on Linux, 2026-12-14

On Ubuntu under WSL with Rust 1.100.1, the library and test compiler in the [session fixture](../tools/check_session.py) served 30 successive edits on four logical CPUs with no replacements. At request 31 their anonymous resident memory plus swap measured 11.8 and 23.9 MiB. The same test also succeeded with the old 128 MiB RSS policy. The earlier hosted Linux run that replaced one worker did not log a reason.

In a separate disposable build I touched one byte per 4 KiB page of a 96 MiB read-only static before the retention check. The worker had 149.2 MiB RSS and 6.9 MiB anonymous memory plus swap. It stayed available. Holding a 72 MiB heap buffer instead gave 125.2 MiB RSS and 78.9 MiB anonymous memory plus swap. The worker returned success and exited. The [64 MiB Linux policy](../driver/src/worker.rs) therefore distinguishes these cases in the opposite order to a 128 MiB RSS threshold. File-backed pages can still occupy RAM. This experiment measures retirement decisions only.

## Stable Rust on Windows x64

2026-12-13 · Rust and Cargo 1.100.1 · three concurrent itoa copies · warm incremental release builds · one divergent source change per copy. All 11 test names and outcomes matched, including each copy's runtime oracle. No result caching. The [six-wave comparison](results/windows/stable-native.jsonl) alternated mode order and used private build directories. Medians exclude priming and warmup.

| Mode | Wall | Aggregate CPU | Peak job commit |
| --- | ---: | ---: | ---: |
| Unrestricted Cargo | 911 ms | 2,727 ms | 577 MiB |
| Wrapper with driver, two links | 1,106 ms | 2,898 ms | 411 MiB |
| Native scheduling, two links | 1,045 ms | 2,766 ms | 410 MiB |
| Native scheduling, three links | 922 ms | 2,828 ms | 583 MiB |

Removing the Skyforge launcher and per-compiler wrapper saved 61 ms versus the wrapped driver. The wrapped launcher also sets a per-build job cap. The native path keeps Cargo's defaults. The two-link budget saved 29% peak job commit versus Cargo and cost 15% latency. The wider budget lost the memory benefit. CPU includes process creation and descendants in each wave's job, excluding a pre-existing coordinator. Commit measures virtual memory backed by the system, not RSS. The benchmark starts with the selected Cargo on PATH, excluding setup, Python driver builds and shell activation.

The [five-wave launcher comparison](results/windows/stable-compare.jsonl) measured unrestricted edits at 926 ms, scheduled direct invocation at 1,413 ms and the Cargo subcommand at 1,437 ms. Fresh tests took 199 ms and a fresh no-run command took 162 ms. The [version probes](results/windows/stable-start.jsonl) spent a median 94 ms inside Python's process launch for Cargo and 115 ms total. They include OS and Python overhead. Neither measurement isolates graph resolution.

### Where a 10× improvement would have to come from

A 91 ms target requires improvements across several stages. For each worker subtract one interval, then take the maximum remaining time in each wave and the median across waves. This optimistic model ignores worker start offsets and assumes all other intervals stay fixed. Removing all time before Cargo prints Compiling leaves 757 ms. Removing the entire Compiling to Running interval leaves 252 ms. Removing test launch, execution and shutdown leaves 812 ms. These are estimates, not measured speedups.

The [compiler trace](results/windows/stable-floor.jsonl) shows two serial rustc invocations per checkout. Across 15 traced edits, the library spent a median 1 ms waiting for codegen and 14 ms in the link callback. The integration test spent 131 ms waiting for codegen and 150 ms in the link callback. These wall intervals exclude work that overlapped other compiler phases. The trace run used an earlier driver build before native scheduling. The [synthetic checkpoint check](results/windows/stable-checkpoint.jsonl) went from 501 type-check executions to one, and from 408 ms to 146 ms median compiler time. It recovers a missing local history. A warm edit has much less redundant frontend work.

Keep Cargo in charge of dependency resolution. The larger opportunity is to reuse validated native code in the consuming test crate and reduce repeated executable linking. Even a free workspace graph lookup would leave most of this workload unchanged. No conclusion here covers large dependency graphs or long-running test bodies.

Run the following in PowerShell after installing the 1.100.1 toolchain and rustc-dev as described in the README. The PATH change is scoped to the current session.

```powershell
$root = rustc +1.100.1 --print sysroot
$env:PATH = "$root/bin;$env:PATH"
python tools/latency.py --probe 9
python tools/rustc.py --stable checkpoint
python tools/rustc.py --stable oss itoa --agents 3 --rounds 5 --modes cargo fresh no-run driver trace
python tools/rustc.py --stable oss itoa --agents 3 --rounds 5 --modes cargo direct phased subcommand fresh no-run | Out-File -Encoding ascii compare.jsonl
python tools/rustc.py --stable oss itoa --agents 3 --rounds 6 --modes cargo native native-wide phased | Out-File -Encoding ascii native.jsonl
python tools/latency.py compare.jsonl native.jsonl
```

## Standalone preview on Windows x64, 2026-12-13

The [installed toolchain comparison](results/windows/standalone-itoa.jsonl) used three independent copies of itoa per mode and six measured release edit waves. All 11 tests including the per-copy oracle matched. Every mode used warm incremental compilation and the same pinned nightly. The control had no Skyforge launcher, driver, scheduler or job caps. The [reproduction commands](standalone.md#cargo-measurements) use dedicated targets and check the compiler probe cache before and after each wave.

| Mode | Median wall | Median CPU | Median peak job commit |
| --- | ---: | ---: | ---: |
| Unrestricted Cargo | 941 ms | 2,898 ms | 584 MiB |
| Installed `skyforge cargo test` | 985 ms | 3,000 ms | 585 MiB |
| Installed `skyforge test` | 1,168 ms | 3,117 ms | 418 MiB |

The scheduler reduced measured median peak commit by 28% at a 24% wall-time cost versus unrestricted Cargo. Its two-link budget can queue one of three concurrent links. The direct command added 4.6% to wall time. Both used more CPU. These job measurements include Cargo descendants and the launcher. A coordinator already running outside the wave's Windows job is excluded. Peak commit is not resident memory. This is a distribution milestone with a latency regression, far from a 10× speedup.

### How much does parsing Cargo.lock cost?

The [ripgrep phase probe](results/windows/standalone-phases.jsonl) ran on the initial installer before adding shell activation. Cargo and rustc were the same builds as in the final installer. Eight warm no-run trials per mode gave a median of 468 µs for Cargo's ordinary lockfile parse and 424 µs for a validated snapshot hit including lookup. Median elapsed command time was 367 ms uncached and 382 ms cached. Cumulative uncached timestamps reached the start of resolution at 37 ms, feature resolution completion at 118 ms, unit planning completion at 121 ms and the start of queue execution at 178 ms. These boundaries cover multiple operations.

A separate [three-copy itoa comparison](results/windows/standalone-lock.jsonl) measured 1,158 ms scheduled versus 1,163 ms scheduled with the snapshot enabled. The snapshot stays off by default. Faster lockfile decoding alone cannot eliminate the cost of loading packages, resolving features or preparing Cargo's execution queue.

## Windows test startup and compact harnesses, 2026-12-13

The MSVC development opt-in now keeps rustc's original linker settings for test harnesses. The [startup diagnostic](results/windows/startup-probe.jsonl) measured the same pinned ripgrep test binary configuration across compact, forced incremental and compact blocks. Each block had one warmup and three edits. Other benchmark targets were seeding during this diagnostic. Direct artifact execution is for diagnosis only.

| Test link | Image bytes | First process launch | Launch return to libtest | Repeat launch |
| --- | ---: | ---: | ---: | ---: |
| Forced incremental | 7,030,272 | 267 ms | 5.8 ms | 38 ms |
| Compact | 1,667,072 | 151 ms | 7.3 ms | 27 ms |

Process launch covers the Python Popen call, including Windows process creation. The larger image came from enabling incremental LINK with dead-code removal and identical-code folding disabled. The measurements cannot identify which Windows component accounts for the extra time. Each launch executed all 115 tests. Cargo's own unchanged diagnostic runs recorded compiler information cache hits at 35–96 ms, feature resolution messages at 118–285 ms and first fingerprint messages at 141–331 ms. These are cumulative timestamps with logging enabled.

### Unrestricted parallel warm release tests

The [end-to-end waves](results/windows/startup-wave.jsonl) used three independent copies per mode, six measured rounds and the same edits. All test manifests and checkout-specific oracles matched. For this comparison every mode kept a dedicated compiler and target. We removed a redundant untimed Cargo invocation before each edit and verified the compiler probe cache stayed unchanged. Compare within this run because the host load and preflight differ from previous runs.

| Mode | Median wave | CPU per wave | Median peak job commit | Running to harness |
| --- | ---: | ---: | ---: | ---: |
| Unrestricted Cargo | 2,434 ms | 7,453 ms | 779.3 MiB | 140 ms |
| Isolation + forced incremental | 2,545 ms | 7,086 ms | 758.7 MiB | 290 ms |
| Isolation + compact tests | 2,458 ms | 7,477 ms | 774.3 MiB | 151 ms |

The compact test policy recovered 88 ms per wave against forced incremental links but gave back their CPU and memory savings. Against Cargo it was 1.0% slower and used 0.3% more CPU. The median peak commit was 5 MiB lower. This measures Windows Job Object commit, not RSS. Individual Cargo runs reached the first compile message in a median 428 ms, took 1,827 ms from there to the run message and spent 17 ms executing tests after harness startup. Even eliminating the whole test launch and execution interval would leave compilation and Cargo startup above the 243 ms target. No tests or freshness checks are skipped. See the [reproduction commands](oss.md#focused-native-code-experiments).

### Prepared Windows launcher

On an existing unchanged ripgrep checkout, the [paired PowerShell measurements](results/windows/launcher-pairs.jsonl) gave median 493 ms for scheduled Cargo subcommand dispatch and 458.5 ms for direct dispatch with `-ScheduledArgs`. The prepared unscheduled driver took 410 ms. The Python launcher including setup took 1,313.5 ms. These are single-checkout wall times, with six rounds after warmup. The runner groups modes by wrapper to avoid charging one arm for compiler probe eviction. It checks the probe file hash outside each measured command. Saving outer subcommand dispatch applies only to scheduled invocations. Plain Cargo already runs without it.

## Function-level codegen and incremental LINK on Windows 11, 2026-12-13

**The native experiments reduced CPU in combination but did not speed up ripgrep.** Both remain disabled by default. The [focused commands](oss.md#focused-native-code-experiments) compare three concurrent, unrestricted Cargo release test builds with incremental compilation enabled. Each mode has three separate clones and targets. The benchmark alternates order, runs the same edit in each arm, primes compiler probes outside timing and checks all 115 test outcomes per checkout including the edit-specific oracle. The [raw ripgrep waves](results/windows/ripgrep-codegen.jsonl) include the pin, driver digest and all warmups. Only ripgrep was rerun for this change.

| Mode | Median wave | Median aggregate CPU | Median peak job commit | Maximum job commit |
| --- | ---: | ---: | ---: | ---: |
| Cargo | 1,450 ms | 5,898 ms | 778.5 MiB | 782.2 MiB |
| Function isolation | 1,472 ms | 6,055 ms | 776.5 MiB | 782.1 MiB |
| Isolation + development LINK | 1,549 ms | 4,859 ms | 753.8 MiB | 755.2 MiB |

Six measured waves per mode. The combined mode used 17.6% less measured process-tree CPU and 3.2% less median peak committed memory. It took 6.8% longer at the median. The first two combined waves took 4.666 and 6.570 seconds and remain in the results. Windows Job Object commit is distinct from resident memory. The combined mode disables dead-code elimination and identical-code folding at link time, so use ordinary Cargo for production validation. These data do not isolate a benefit from the linker alone.

For individual invocations the median interval from Cargo's first compilation message to its run message fell from 1,086 to 1,055 ms in combined mode. The median from that run message to libtest's first harness message grew from 122 to 294 ms. Test execution through the result message took 6 and 9 ms respectively. These are observed boundaries, not attribution to any specific OS service. Time to the first compilation message alone was about 198 ms for Cargo. A 10× end-to-end target here would allow only 145 ms total.

The initial diagnostic pilot rejected ripgrep's private `generate_digits` dependency and skipped LINK because of manifest flags. The revised driver keeps the callee at home with hidden external linkage and permits the manifest arguments. A separate trace reported 4 changed modules out of 418 with no full-link fallback. In the timed run each experimental checkout had one isolated function object at warmup. Tracing was off, so no per-wave LINK hit rate is claimed.

### Native reuse check

The [direct compiler probe](results/windows/function-probe.jsonl) puts 402 arithmetic functions in one module. After alternating between two edited functions, six of seven objects kept their filesystem identities, including the unchanged isolated function. Old objects were hard-linked outside rustc's garbage collector to prevent file ID recycling. Every executable was run. A separate caller test exercised ABI changes, a failed build, missing ILK state, disabling partitioning, custom link arguments and one codegen unit.

On steps 2, 4 and 5, repeated edits to already isolated functions, median compilation took 354 ms with stock rustc, 189 ms with isolation and 177 ms with both experiments. LINK reported incremental updates on all three. The first splits on steps 1 and 3 forced full links and took 351 and 358 ms combined. This small sequential probe establishes a reuse mechanism. Its timings exclude Cargo, use a fixed order and include diagnostic tracing in the driver arms.

## Cargo startup and test execution on Windows 11, 2026-12-13

**Correction to earlier warm numbers.** The benchmark environment used empty strings for the two rustc wrapper variables. With the pinned Cargo, `CARGO_LOG=cargo::util::rustc=trace` showed that fingerprinting an empty path failed and disabled the compiler information cache. Removing the variables restored hits. Changing the RUSTC path between arms can also evict the previous compiler's probes. The measurements below supersede earlier warm Cargo comparisons. They prime the current compiler before edits and verify that Cargo's probe file stays unchanged.

The [reproduction commands](oss.md#unrestricted-warm-cargo-vs-the-pinned-driver) use three warm checkouts, the same nightly and four measured rounds per mode. These runs reused the existing disposable fixtures. The public runner recreates them. Timings are median wave milliseconds. Test names and outcomes matched throughout, including the checkout-specific oracle. itoa ran 11 tests, regex ran 65 with one ignored, and ripgrep ran 115.

### Where time went

| Project | Unchanged no-run | List only | Unchanged tests | Edited Cargo | Edited driver | Edited Cargo, 4 test threads |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| itoa | 102 | 125 | 130 | 646 | 710 | 648 |
| regex | 201 | 237 | 524 | 2,114 | 2,154 | 2,161 |
| ripgrep | 203 | 227 | 234 | 2,573 | 2,609 | 2,077 |

The [unchanged controls](results/windows/test-phases.jsonl) are separate commands. No-run includes freshness checks and list includes test process startup. The [edited waves](results/windows/test-edits.jsonl) also record per-checkout event times from the command's output. The intervals below are medians across individual stock Cargo invocations. They need not add up to wave medians.

| Project | Launch to first compile | Compile through Cargo's Running message | Running to test count | Test count to result |
| --- | ---: | ---: | ---: | ---: |
| itoa | 96 | 452 | 73 | 4 |
| regex | 203 | 1,456 | 158 | 269 |
| ripgrep | 410 | 1,967 | 145 | 16 |

Compilation and linking still dominate. Even an unchanged test run exceeded a tenth of edited Cargo time for itoa and regex. Reducing test concurrency did not reliably improve test execution. For example, serial regex tests lowered the median unchanged peak job commit from 170 to 108 MiB, but increased wall time from 524 to 685 ms. The ripgrep difference in the edited table was much larger than the observed test execution interval. It cannot be attributed to the test thread count alone.

### Parallelism and memory

The [Cargo job sweep](results/windows/cargo-jobs.jsonl) limited Cargo jobs per checkout while leaving libtest alone. Four jobs reduced median wave time by about 14% on all three projects in this run. Memory values are median peak Windows Job Object commit in MiB for unrestricted Cargo and four jobs. They cover the simultaneous process tree, not resident memory.

| Project | Unrestricted | 1 job | 4 jobs | 8 jobs | Peak commit, unrestricted / 4 |
| --- | ---: | ---: | ---: | ---: | ---: |
| itoa | 767 | 763 | 660 | 812 | 587 / 583 |
| regex | 2,188 | 2,006 | 1,875 | 1,947 | 952 / 937 |
| ripgrep | 1,777 | 1,578 | 1,534 | 1,555 | 776 / 774 |

The [repeat](results/windows/cargo-repeat.jsonl) also tested the driver with four jobs. Each cell shows wall milliseconds, aggregate CPU milliseconds and peak commit MiB.

| Project | Unrestricted Cargo | Cargo, 4 jobs | Driver, 4 jobs |
| --- | ---: | ---: | ---: |
| itoa | 658 / 2,289 / 581 | 675 / 2,359 / 577 | 707 / 2,305 / 580 |
| regex | 2,463 / 9,141 / 914 | 1,959 / 8,859 / 927 | 1,891 / 8,406 / 928 |
| ripgrep | 1,536 / 6,641 / 774 | 1,487 / 6,078 / 776 | 1,602 / 6,312 / 773 |

The host was busy. All samples are retained, including a 10.26 s regex control wave. Four jobs did not consistently improve latency without increasing memory, so the defaults remain unchanged. These runs did not achieve 10× end to end.

### Removing repeated toolchain setup

The [PowerShell comparison](results/windows/launchers.jsonl) timed unchanged tests from a running shell on one checkout, alternating order for four rounds. Preparing the binaries once avoided calling Python, rebuilding Skyforge, and repeating the launcher's compiler and sysroot checks each time. These numbers compare two Skyforge launchers, separate from the parallel Cargo results. This comparison recorded wall time only.

| Project | Python launcher | Prepared launcher |
| --- | ---: | ---: |
| itoa | 703 | 151 |
| regex | 929 | 380 |
| ripgrep | 766 | 208 |

## Windows 11 · 2026-12-13

The target is 10× lower wall time than concurrent **warm** incremental builds with the same edits, tests and compiler settings. Cold-start wins alone cannot meet it.

### Method

* Intel Core i9-12900K, 24 hardware threads, 32 GB RAM, Windows MSVC, rustc 1.99.0 (b940084d7), Cargo 1.99.0. Skyforge revision `15947fe`. One local run of `python tools/benchmark.py`. See [reproduction instructions](oss.md).
* Three concurrent copies. Both modes built a separate seed, then ran the first wave with fresh Cargo targets, then three localized edits retaining the targets. Scheduling alone used independent incremental histories. Sharing used private histories forked from a previously compiled baseline. The seed cost is separate. Scheduling ran first. OS file caches were not flushed.
* Wall time includes Cargo, linking and tests. Warm values are medians over three waves. CPU is summed Windows user and kernel time for the immediate compiler children in each wave, excluding descendant linkers and tests. The recorded peak working set is the largest single process peak. It cannot establish a change in simultaneous RAM use.
* Synthetic tests use 48 modules and 1,536 arithmetic functions. Each run checks the expected value from a separate file. The divergent workload checks which module changed and that no other copy's edit leaked. The pinned public suites run real upstream tests plus a per-copy runtime assertion.

### Results

| Workload | Copies | Mode | Seed (s) | First (s) | Warm (s) | First CPU (s) | Warm CPU (s) |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| same | 3 | scheduled | 1.990 | 2.170 | 0.864 | 14.812 | 1.672 |
| same | 3 | share | 2.032 | 1.447 | 1.002 | 1.875 | 1.703 |
| divergent | 3 | scheduled | 1.931 | 2.125 | 0.945 | 14.859 | 1.547 |
| divergent | 3 | share | 2.215 | 1.473 | 1.065 | 2.031 | 1.625 |
| itoa | 3 | scheduled | 1.259 | 1.142 | 1.066 | 1.750 | 1.000 |
| itoa | 3 | share | 1.860 | 1.903 | 1.744 | 1.641 | 1.453 |
| regex | 3 | scheduled | 30.613 | 69.601 | 2.465 | 502.125 | 2.656 |
| regex | 3 | share | 21.746 | 32.265 | 2.765 | 275.000 | 2.859 |
| ripgrep | 3 | scheduled | 21.311 | 60.946 | 3.844 | 406.109 | 3.641 |
| ripgrep | 3 | share | 22.704 | 39.640 | 4.247 | 289.938 | 3.688 |

See the [raw wave measurements](results/windows) including per-copy percentiles, admission time, process I/O and the diagnostic traces.

### Interpretation

Sharing reduced the first wave on regex by 54% and ripgrep by 35%. On itoa, the smallest project, it was slower by 0.76 seconds. The median warm wave regressed for all five workloads in this run. For example, regex took 2.765 seconds after sharing versus 2.465 seconds with private incremental builds. This trial does not establish a general warm speedup. One run also cannot isolate OS caching or changes in machine load.

Total distinct file lengths, including all Cargo targets, increased from 1.65 to 1.72 GB for regex and from 1.07 to 1.15 GB for ripgrep. The latest private sessions still shared 1,092 of 1,101 native objects with the regex baseline and 1,128 of 1,134 with ripgrep. Saving object space did not offset the additional snapshot data.

In the same-function synthetic case the first shared wave used 1.875 CPU seconds across the three rustc processes, down from 14.8125 seconds. The largest individual peak working set was 124 MiB versus 142 MiB. The surviving baseline links numbered 183 out of 189 native objects in the newest private sessions. The accounting excludes untouched seed sessions from that ratio. The shared store still used 92.7 MB of allocated file space for 94.6 MB of logical data. Linking objects saves little space when private metadata and bitcode dominate.

Warm builds still pay for compiler startup, macro expansion, incremental validation, changed code generation, metadata serialization, linking and running the test executable. To resolve a 10× difference on the same-function benchmark, the entire warm wave would need to complete in about 86 ms. Profile those stages individually before changing the compiler or linker. Do not infer CPU savings from hard-link counts.

### What caused the original warm regression?

1. At `ffc0d5c`, the single-history implementation crashed on the first shared warm edit with Windows error 1224 while writing a mapped pre-LTO file. With `CARGO_PROFILE_RELEASE_LTO=off` on both sides, independent warm waves took 0.907, 0.903 and 0.950 seconds. Shared waves took 2.023, 2.468 and 1.904 seconds. This is a diagnostic comparison with different LTO settings from the table.
2. A separate instrumented run reported 66 files hard-linked in both cases. One compiler's codegen phase took 67 ms independently and 834 ms with the shared history. Its link phase took 212 and 181 ms respectively. These timings are from one process per mode and can overlap other stages.
3. [rustc's filesystem protocol](https://github.com/rust-lang/rust/blob/1.85.0/compiler/rustc_incremental/src/persist/fs.rs) selects a recently finalized session. [Pre-LTO codegen](https://github.com/rust-lang/rust/blob/1.99.0/compiler/rustc_codegen_ssa/src/back/write.rs#L845-L875) can write bitcode in place. The prototype copies bitcode, lock files and metadata across histories. It links only native objects, which rustc [installs through link or copy](https://github.com/rust-lang/rust/blob/1.99.0/compiler/rustc_incremental/src/persist/work_product.rs) with [replacement of an existing target](https://github.com/rust-lang/rust/blob/1.99.0/compiler/rustc_fs_util/src/lib.rs#L60-L84).
4. Changing the absolute output directory also invalidated code generation in a controlled test, even when the compiler accepted the graph. A Cargo test with 12 small modules retained 0/18 objects across copies with absolute paths and 16/18 with the same output location expressed relative to the compiler working directory. This helps explain why switching histories hurt. Recency alone is an incomplete explanation.

Run `python tools/probe.py` for the isolated compiler experiment. It generates its own Rust source, scopes unstable diagnostics to the probe crate and asserts loading on subsequent compilations. It tracks native object identities separately from session link counts. It disables LTO and does not benchmark Skyforge itself. Production commands require no unstable flags.


### Reducing the cost of returning to a warm checkout

After the table above, revision `8553a24` persisted a small path list per checkout and shortened Windows loopback connection attempts. The coordinator still exits on idle. Its lifetime does not determine how long compiler history survives.

[Startup trials](results/windows/startup.jsonl) used `python tools/startup.py OLD_BINARY NEW_BINARY` on a generated one-test project. Each pair of edits used a new port, then the same live coordinator. Excluding the initial seed and first fork, median admission after a restart fell from 553 ms to 97 ms over three trials. Median admission with the coordinator already running was 2.8 ms before and 2.6 ms after. Compiler times varied substantially between runs. The startup difference does not predict a 5.7× improvement in build time.

The [isolated rustc probe](results/windows/probe.jsonl) accepted the cache in both cross-directory runs. Changing the absolute output path retained 0 of 24 objects. With relative output paths it retained 22 of 24. A subsequent same-directory edit retained 23 of 24 under both configurations.

A follow-up synthetic run on `06d033f` used `python tools/benchmark.py --suite synthetic --agents 3 --edits 3`. The [same-function](results/windows/retained-same.txt) warm median was 1.410 seconds scheduled versus 1.535 seconds shared. The [divergent](results/windows/retained-divergent.txt) warm median was 1.321 versus 1.618 seconds. One scheduled edit took 5.438 seconds. Admission with the coordinator running was only a few milliseconds per process. Persisting the mapping removes one Git invocation, but the timings do not isolate its contribution. The next experiment should measure the gap between total Cargo latency and compiler elapsed time alongside warm linking and query serialization.

### Warm-path follow-up

`tools/warm.py` runs scheduling alone and two shared builds in rotating
order against retained targets. The comparison binary came from `503b7f1`.
The new build checks the existing mapping at a conventional Git checkout
root without starting Git. Both versions use the same on-disk format.
Each run below used three copies, two untimed rounds and six measured rounds.
See the [commands and scope](oss.md#comparing-warm-edits).

The [first run](results/windows/warm-pilot.jsonl) measured median waves of
889 ms scheduled, 1,037 ms shared before and 985 ms shared after. This was
before adding the trace message for cached discovery. Twelve standalone
Git lookups averaged 55 ms. Removing the subprocess accounts for part of
the gap. It cannot explain the extra time inside rustc.

Diagnostic runs with `--profile` showed that two concurrent linkers often
took about 350 ms while one took 140 ms. A test build copying objects
instead of hard-linking them still showed the pattern. An absolute output
directory for rustc reduced that skew in several waves but lost object
reuse during cross-checkout seeding. Overriding only the linker's output
name did not fix the skew. None of those experiments changed production
linking or snapshot semantics.

The [LLD run](results/windows/warm-lld.jsonl) used `--lld` for every mode.
Medians were 1,814 ms scheduled, 1,729 ms shared before and 1,724 ms shared
after. The new shared version beat scheduling alone in three of six rounds.
The result is inconclusive. The compiler retained 168 of 174 native object
links. LLD stays opt-in for benchmarking. Do not compare absolute times
across these runs as a controlled linker test. Machine load varied during
the experiments.

The [repeat with the default linker](results/windows/warm-default.jsonl)
measured 948 ms scheduled, 1,096 ms shared before and 1,010 ms shared
after. Median shared wall time fell 7.9%. The remaining gap was 6.5%
relative to the scheduled control. The latest sessions retained 168 of
174 native object links. These are warm measurements for a synthetic
crate. The public projects have not been rerun with this shortcut.

## Pinned rustc on Windows, 2026-12-13

The driver can defer the executable link budget until rustc enters the backend link method. This lets other jobs start their frontend work earlier while the broker still bounds the total compiler count.

Reproduce from the repository root after the [nightly setup](driver.md#nightly-setup).

```sh
python tools/rustc.py benchmark --links 1
python tools/rustc.py benchmark --links 2
python tools/rustc.py benchmark --links 1 --backend-jobs 1
```

Three checkouts edited the same function differently. Each release build ran 49 tests including an independent value check. Each run had two warmup waves per mode and six measured waves per mode in balanced order. The scheduler allowed eight compilers. All modes used the same nightly, incremental compilation and 64 codegen units.

- Scheduled uses ordinary rustc with a private Cargo target and whole-job link gating.
- Before and after use the same driver, shared baseline and retained private histories. Before holds the link permit throughout compilation. After acquires it at backend link entry. Only after receives the optional backend cap.
- Times below are medians in milliseconds. CPU sums Windows compiler process times per wave, excluding external linkers, Cargo and tests. The working set figure is the median of each wave's largest individual compiler peak. It cannot establish simultaneous memory usage.

| Run | Mode | Wave | Compiler CPU | Largest compiler peak (MiB) |
| --- | --- | ---: | ---: | ---: |
| [One link](results/windows/pinned.jsonl) | Scheduled | 1,587 | 1,172 | 117.5 |
| | Before | 1,794 | 1,266 | 118.1 |
| | After | 1,216 | 1,977 | 116.9 |
| [Two links](results/windows/pinned2.jsonl) | Scheduled | 2,008 | 2,141 | 116.8 |
| | Before | 2,264 | 2,320 | 117.5 |
| | After | 1,616 | 2,563 | 117.3 |
| [One link, capped](results/windows/capped.jsonl) | Scheduled | 2,950 | 2,367 | 117.0 |
| | Before | 3,631 | 2,516 | 117.2 |
| | After | 2,438 | 2,422 | 113.9 |

With one link slot, median wrapper admission across individual shared compilations fell from 484 ms to 1.5 ms. The median wait inside the driver was 150 ms. Overlapping work cut wave latency by 32%, but compiler CPU grew by 56%. In the capped run, the combined changes reduced median latency by 33% and compiler CPU by 3.7% versus before. Versus scheduled independent incremental builds in that run, latency fell 17% and compiler CPU rose 2.3%. More simultaneously resident compilers could still increase aggregate memory.

Machine load varied significantly. Scheduled waves reached 11.4 s in the two-link experiment and 15.2 s in the capped experiment. All samples are included. Compare within each run. These data do not isolate the effect of the backend cap by itself. The first run used an internal environment variable for phase handoff, replaced by a private driver argument for subsequent runs. The backend_jobs trace was added for the capped run.

All three final stores retained 168 of 174 native object links to the baseline. Warm incremental graphs reported 58 prior products and often 58 green codegen units even with edited code. Green nodes alone cannot identify skipped work. This experiment uses a synthetic workload with a scheduler-enforced link budget. It does not establish an advantage over unrestricted warm Cargo or a reduction in aggregate RAM. The driver remains opt-in.

## Persistent queries and unrestricted warm Cargo, Windows, 2026-12-13

**Semantic recovery improved. Warm release tests did not consistently improve.** The driver saves only a matched dependency graph and query cache. Existing private histories still take precedence. See the [reproduction instructions](oss.md#unrestricted-warm-cargo-vs-the-pinned-driver).

### Semantic recovery

The [checkpoint test](results/windows/checkpoint.json) measured six alternating pairs of fresh metadata-only compilations of 501 functions after one body changed. The 3,987,261-byte snapshot contained zero native work products. It required no resident compiler. Baseline construction is excluded from both medians.

| Median | Empty history | Semantic restore |
| --- | ---: | ---: |
| Wall time | 244.5 ms | 85.7 ms |
| Expansion complete through analysis | 175.3 ms | 17.6 ms |
| Type-check provider calls | 501 | 1 |
| Borrow-check provider calls | 501 | 1 |

Wall time improved 2.85×. An [earlier run](results/windows/checkpoint-pilot.json) measured 351.5 ms and 127.7 ms. These are traced synthetic builds. Provider executions cannot establish CPU savings. The test also checked concurrent readers, competing publishers, private history precedence, type errors and incomplete state.

### Three concurrent warm release tests

Each timed edit changed one function differently per checkout and ran the upstream test selection plus the runtime oracle. Stock Cargo ran unrestricted. The driver ran as RUSTC without scheduling. These builds already had local query caches.

The [unchanged-source experiment](results/windows/oss-fresh.jsonl) includes three measured rounds. Values are medians of whole waves. CPU is summed across the job. Memory is peak job commit. Pairs show Cargo followed by driver.

| Project | Cargo (s) | Driver (s) | Unchanged tests (s) | CPU (s) | Peak commit (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| itoa | 0.878 | 0.778 | 0.264 | 2.89 / 2.55 | 574 / 576 |
| regex | 2.406 | 2.551 | 0.672 | 9.80 / 10.61 | 928 / 946 |
| ripgrep | 1.873 | 1.953 | 0.405 | 6.95 / 7.16 | 780 / 780 |

The unchanged runs consumed 22–30% of edited Cargo time. At these medians, eliminating all compiler work while retaining those costs would allow roughly 3.3–4.6×. Reaching 10× requires reducing costs outside the compiler as well. The unchanged measurement includes Cargo startup and test execution and is specific to this machine and workload.

The [six-mode sweep](results/windows/oss-warm.jsonl) used three measured rounds per mode. The [linker follow-up](results/windows/oss-linkers.jsonl) used four. All figures below are median wave seconds. The two sweeps had separate controls because machine load changed.

| Project | Cargo | Driver | Backend 1 | Backend 2 | LLD | LLD + backend 1 | Follow-up Cargo | LLD 1 thread | LLD 4 threads |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| itoa | 0.756 | 0.857 | 0.971 | 0.874 | 1.092 | 1.212 | 0.904 | 1.351 | 1.258 |
| regex | 3.187 | 3.656 | 3.774 | 3.245 | 3.466 | 3.359 | 3.883 | 5.960 | 5.947 |
| ripgrep | 2.155 | 2.237 | 2.161 | 2.253 | 2.707 | 2.688 | 2.484 | 3.476 | 3.375 |

LLD lowered median peak commit from 590 to 382 MiB on itoa and 943 to 569 MiB on regex. On ripgrep it moved from 776 to 747 MiB. LLD was slower throughout, so it remains opt-in. The itoa driver ranking flipped between sweeps. These short runs on a busy host do not show a reliable warm speedup. The recorded runs reused prebuilt disposable targets across experiments. The reproduction script creates new targets and labels preparation records separately. Driver builds differ across sweeps as the linker controls were added.
