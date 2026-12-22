# Compiler experiments in 0.0.2

> **Benchmark correction.** Some early WSL2 runs disabled Cargo's compiler
> probe cache. See the [cache check](probes.md) and [updated comparisons](probes.md#two-warm-itoa-builds)
> before using the historical Cargo timings below.

These are scoped checks on one i9-12900K workstation. They use the prepared
Rust 1.100.1 driver on Windows x64 MSVC and x86-64 Linux under WSL2. The
Windows native build uses `python tools/build_experiment.py --bitcode --host-units 1`.
The Linux build uses `python3 tools/build_experiment.py --host-units 1`.
See [the build prerequisites](../../driver.md#isolated-compiler-experiments).
Use an equivalent pair of logical CPUs on another machine. For Windows
pass the path of the built launcher with `--launcher` or the driver with
`--driver` as appropriate. The production package does not contain
these hooks.

The itoa commands use a disposable [pinned source fixture](../../../tools/scaling.py).
Run the setup once per platform. Substitute `target/rc2-itoa` as the
root on Linux. No benchmark suite runs during setup.

```sh
python tools/scaling.py prepare itoa --root target/low-itoa --count 1
```

## Sharing results while the producer compiles

Two cold rustc processes start together in different directories. They
compile 128 functions, different edits and different compile-time
environment values. Only a dependency graph and query cache can cross
the boundary. Independent runs have an empty store and no wait. In
`prejoin`, the consumer waits up to two seconds for the producer to
close the query files. Each test and binary checks its own result.
Stock rustc links a separate consumer of each library. These checks
and a deliberately ill-typed warm edit are outside the timings.

Medians of two waves in alternating order. Wall time covers both compiler
invocations through the last link. CPU is the sum of compiler user and
kernel time, excluding child linkers. Provider counts are actual executions
measured in both processes. Each row shows independent → shared.

| Target | Wall ms | Compiler CPU ms | Type checks | Borrow checks | Local optimized MIR |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Windows optimized tests](front-thin-parallel.jsonl) | 838 → 906 | 1,313 → 1,156 | 264 → 134 | 264 → 134 | 776 → 390 |
| [Linux optimized tests](linux-prejoin.jsonl) | 482 → 538 | 727 → 663 | 264 → 134 | 264 → 134 | 776 → 390 |
| [Windows library](front-lib.jsonl) | 280 → 368 | 445 → 313 | 260 → 132 | 260 → 132 | 772 → 388 |
| [Linux library](linux-lib.jsonl) | 159 → 180 | 303 → 208 | 260 → 132 | 260 → 132 | 772 → 388 |
| [Windows binary](front-bin.jsonl) | 273 → 308 | 281 → 219 | 260 → 132 | 260 → 132 | 10 → 7 |

The [Windows timing control](front-thin.jsonl) moved the same handoff from
just before linking to just before waiting for LLVM. The median consumer
wait fell from 585 to 210 ms, wall time from 1,248 to 934 ms, and compiler
CPU rose from 1,141 to 1,234 ms. Waiting still lost to two independent
compilers on these cores. It remains opt-in. The optimized fixture uses
eight codegen units and at most two backend jobs per compiler.

```sh
python tools/check_frontend_flight.py --link --prejoin --optimized --cpus 6 12
python tools/check_frontend_flight.py --link --prejoin --optimized --prelink-control --cpus 6 12
python tools/check_frontend_flight.py --link --prejoin --kind lib --cpus 6 12
python tools/check_frontend_flight.py --link --prejoin --kind bin --cpus 6 12
```

On Windows add `--driver target/experiment/release/skyforge-rustc.exe`
to select the native build. On Linux the commands used `taskset -c 6,12`
instead of the Python affinity option.

With [one logical CPU](frontend-single.jsonl), the Windows optimized test
pair took 1,455 → 1,410 ms wall and 1,180 → 1,117 ms compiler CPU. The
[Windows](front-response.jsonl) and [Linux](linux-response.jsonl)
response-file checks cover a truncated checkpoint and a working repair.

## Letting followers start before the first link

The `share` path can send a **complete finalized rustc session** to a
second cold checkout. Two pinned rustc processes compile 48 live functions,
different edits and different environment strings. Each process uses one
backend job. The broker admits two compilers and one link. The control
holds back the follower until the producing compiler exits. The second
arm releases cold admission at the post-finalization link callback. Three
fresh pairs per arm, alternating order. Each pair ran 52 type checks in
the producer and 2 in the follower. At least seven of eight native objects
kept their original identity, timestamp and bytes.

| Cold pair | Wall ms | Follower wait ms | Compiler CPU ms |
| --- | ---: | ---: | ---: |
| [Windows](cold-native.jsonl) | 819 → 747 | 421 → 339 | 609 → 578 |
| [Linux with inherited WSL PATH](linux-cold.jsonl) | 559 → 549 | 331 → 174 | 288 → 290 |

The Linux follower overlapped the first link but still needed the only
link slot. Wait reductions do not add directly to wall savings. These
results predate metadata hard links. `SKYFORGE_EARLY_BASELINE=1` is
optional. The command below forces private metadata copies for this test.

```sh
python tools/check_cold_handoff.py --rounds 3 --cpus 6 12
python tools/check_persistent.py --shared-only --race --early --require-linked-metadata
```

### Sharing the finalized query files

A second A/B keeps early release on and changes only whether two
validated files can be hard linked. Each winning compiler and published
baseline shared the same ~1.4 MB of graph and query data. The consumer
starts with links and then writes its own graph. Byte counts describe
the two files only. Reflinks, OS caching and filesystem metadata can
change the actual I/O difference.

| Cold pair | Baseline publication µs | Wall ms | Compiler CPU ms |
| --- | ---: | ---: | ---: |
| [Windows, 3 pairs](cold-frames.jsonl) | 13,031 → 12,622 | 764 → 740 | 625 → 625 |
| [Linux, 3 pairs](linux-frames.jsonl) | 538 → 173 | 433 → 488 | 285 → 299 |
| [Linux, native PATH, 4 pairs](linux-frames-path.jsonl) | 634 → 182 | 362 → 363 | 313 → 313 |

The first Linux run regressed in wall time. With native tools on PATH,
publication was still faster and end-to-end latency was close. The reason
to use these links is to avoid duplicating data. The [Windows](cold-pair-linked.txt)
and [Linux](linux-race-linked.txt) Cargo races checked the graph, queries,
bitcode and native objects after both private edits and a failed build.
Both also exercised replacement of a copied Cargo target's owner marker.

```sh
python tools/check_cold_handoff.py --metadata --rounds 3 --cpus 6 12
```

## Reusing semantic decisions

[Windows](green-drop.jsonl) and [Linux](linux-drop.jsonl) use a 32-type
fixture. A clean producer writes an unmodified rustc graph and query cache.
Another process forks just those files, with a distinct source edit. A
separate audit recomputes every candidate with the original provider.

| Platform | Candidates verified by audit | Recovered answers on the peer | Original providers run on that peer |
| --- | ---: | ---: | ---: |
| Windows | 293 | 161 | 0 |
| Linux | 283 | 154 | 0 |

These counts cover only the five instrumented boolean queries. A recovered
`needs_drop_raw` result can eliminate an entire subtree of `is_copy_raw`
calls, so the peer encounters fewer candidates than the audit. Removing
and restoring a destructor forced fresh queries. Each binary checked
its drop count, including a zero-length array. Removing `Copy` produced
E0382 in both a fresh peer and a warm checkout. The published files
retained their SHA-256 digests through all ten cases.

```sh
python tools/check_green.py --parallel --cpus 6 12
python tools/profile_edit.py --itoa target/low-itoa --modes audit green --cpus 6 12
```

### Which methods can be instantiated?

A [Windows check](win-green-check.jsonl) added a sixth query,
`instantiate_and_check_impossible_clauses`. An argument type gains and
loses a `Copy` implementation. Its trait object has one unconditional
method and one method requiring that bound. The peer recovered **18**
clause decisions, including one impossible case. The audit matched all
18. Changing the implementation caused three fresh checks and 15 hits.
Calling the conditional method without the bound produced E0277. The
next valid edit compiled and the dynamic calls returned the right values.

This small correctness run used eight generated types, one CPU and a
debug driver linked with the pinned compiler. The producer had recovery
disabled. Another copy loaded only its finalized graph and query cache.
Use `python tools/check_green.py --types 8` after preparing the driver.
The earlier five-query table predates this additional fixture. Neither
table estimates CPU savings from counts.

The [Linux repeat](linux-clauses.jsonl) recovered 17 of these decisions,
including one impossible method, and rejected the invalid call.

### Typed method selections and associated types

The [pinned query extension](../../../driver/src/instances.rs) appends
successful method selections and normalized types to rustc's own
`query-cache.bin`. The receiving compiler uses its own type interner
and definition mapping. Only the existing graph and query cache cross
the project boundary. After rustc confirms that a query depends only on
unchanged inputs, Skyforge verifies its full typed result fingerprint.
An audit mode always calls the original provider and checks equality.

The fixture generates 32 local method specializations and 32 imported
ones with an associated type. Each fresh peer changes both source and
the value of an environment variable used by `env!`. Counts include
the test harness and standard library. The table reports calls into
rustc's uncached providers for an audit peer and a separate reuse peer.

| Host | Method calls | Normalization calls | Matches from other crates¹ | Producer payload bytes |
| --- | ---: | ---: | ---: | ---: |
| [Windows](win-typed.jsonl) | 324 → 191 | 71 → 8 | 99 | 6,177 |
| [Linux on WSL2](linux-typed.jsonl) | 303 → 178 | 66 → 8 | 91 | 5,619 |

¹ External definitions among the matched methods. The audit matched
all **196** typed values on Windows and **183** on Linux. The payload
excludes rustc's own index. Each arm runs a separate test binary.
The [initial method-only check](win-instances.jsonl) predates the
normalization provider.

Replacing the dependency at the same path changed a direct implementation
to a blanket one and its associated type from `u16` to `u64`. Both the
warm consumer and a new peer built from the original checkpoint returned
the new result. Deleting either a local or external implementation
produced E0277. Recovery succeeded. Stock rustc used the same private
incremental directory between driver builds. The first return to the
driver recovered zero extra results, then the following edit recovered
101 methods on each host. Three local native objects were retained
across both switches.

```sh
python tools/check_instances.py --types 32
python tools/check_instances.py --types 32 --timing
```

A [separate four-pair run](linux-typed-timing.jsonl) on WSL2 alternated
two independent sets of checkpoints, one with the feature off and one
with it on. Each invocation starts a compiler and includes the link.
New peers took 66.5 → 67.0 ms, with compiler process CPU of 33.66 →
32.93 ms. Warm edits took 56.5 → 56.5 ms and 27.10 → 26.92 ms CPU.
The producer's query-cache file grew from 157,485 to 164,035 bytes.
On [four warm itoa edits](typed-edit.jsonl), it recovered a median of
26 methods and 38 types. Wall time was 102.5 → 103.5 ms. These short
runs establish reuse without a consistent latency win. The feature
remains opt-in.

The optimized [Windows repeat](win-typed-timing.jsonl) on a single CPU
measured 227 → 220 ms for a new peer and 195.5 → 198.5 ms for a warm
edit. The first setup link took 2.62 seconds and is excluded from both
groups. The Windows correctness numbers above use a small debug driver
linked with optimized rustc. The optimized overlay separately passed
the [eight-type method test](win-overlay-typed.jsonl),
[clause check](win-overlay-green.jsonl) and
[Cargo mode-switch check](win-overlay-data.jsonl).

### Sharing a variance solution while both compilers run

This fixture has no rustc incremental directory. A live producer shares
762 strict refinements in 3,048 bytes. The peer checks each step against
its own 782 constraints and verifies convergence. The checks include
same-sized changed terms, torn files and malformed steps. An audit solves
the problem again from scratch. Medians below use the timed solver modes,
with three samples of a 256-declaration dependency chain.

| Algorithm | Constraint evaluations | [Windows µs](variance-live.jsonl) | [Linux µs](linux-live.jsonl) |
| --- | ---: | ---: | ---: |
| Original scan with counters | 200,974 | 1,119 | 852 |
| Local worklist | 3,382 | 30 | 22 |
| Checked shared result | 3,108 | 159 | 30 |

A local worklist won on this input. The Windows instrumented compiler took
70 ms with the worklist versus 57 ms in the stock mode. The solver timings
alone do not support a compiler speedup claim. Both hooks remain opt-in.

```sh
python tools/check_variance.py --handoff --cpus 6 12
```

### How much of that work appears in itoa?

A [Windows](predicates-itoa.jsonl) and [Linux](linux-predicates.jsonl)
four-edit run alternated audit with direct answers, with tracing enabled
in both cases. Each audit compared 23 trait decisions and three drop
decisions. Direct recovery answered 20 trait and three drop queries
without invoking the providers. Median command time was 286 → 284.5 ms
on Windows and 102.5 → 104 ms on Linux. This is evidence of actual query
reuse and little evidence of a latency benefit on this crate. The audit
includes checks and is a different control from stock Cargo.

## Function-level generation

Two functions in one large source module change together, followed by an
edit to just one function. They include three monomorphizations. Both
policies retain the same eight-unit budget. The single-slot control can
move one changed definition out of its home. The new policy can place both
during the same repartition. Timings exclude the first repartition and
cover the three subsequent two-function edits. Dirty bytes count the full
size of objects whose identity, mtime or contents changed.

| Platform | Two edits, median ms | Dirty bytes per edit | First split ms | Final one-function edit ms |
| --- | ---: | ---: | ---: | ---: |
| [Windows](family-deep-pair.txt) | 227 → 188 | 19,209 → 1,073 | 228 → 241 | 173 → 197 |
| [Linux](linux-pair8.txt) | 144 → 143 | 29,648 → 2,232 | 252 → 169 | 123 → 130 |

The final one-function edit kept the other dedicated native object on
both hosts. It also shows that less regenerated data can fail to reduce
wall time. This is reuse at the granularity of a definition's local
instances in one codegen unit. Rustc still decides which instantiations
and inline copies are needed. LLVM still validates ThinLTO imports.

Other scoped checks cover [trait methods](family-deep-trait.txt),
[primary libraries](family-deep-lib.txt), [binaries](family-deep-bin.txt),
[a peer fork](family-deep-peer.txt), [a direct seed](family-deep-seed.txt),
[linker inputs](family-deep-link.txt), and [eligibility](family-deep-limits.txt).
During [module growth](family-deep-growth.txt) and [removal on Linux](linux-growth.txt)
the two dedicated objects survived six changes in module count. Each step
linked a consumer with stock rustc to check the exported functions.

```sh
python tools/check_function_families.py --case pair --units 8 --cpus 6 12
python tools/check_function_families.py --case growth --units 8 --cpus 6 12
```

## One generic definition and one caller unit

On the [first Windows trace](observe-itoa.jsonl) the integration test
already put five instances of the edited itoa function in one unit.
Each edit generated that unit and made LLVM optimize the importing unit
again. Zero freshly generated bitcode buffers matched their previous
contents. [Forcing a separate unit](isolate-itoa.jsonl) left that work
intact and moved the median from 286 to 291 ms.

The prepared partitioner now waits for a change in the upstream optimized
MIR. If one small local unit is the only caller, it can take all five
instances. LLVM optimizes the combined unit once. This is enabled in the
prepared driver. The baseline uses the previous `caller` policy.

| Four warm edits | Previous ms | Adaptive ms | Change |
| --- | ---: | ---: | ---: |
| [Windows](windows-adaptive.jsonl) | 314.5 | 292.0 | −7.2% |
| [Linux](linux-default.jsonl) | 104.0 | 95.5 | −8.2% |

On Windows the median edit restored nine objects in both arms. Additional
reoptimizations fell from one to zero and dirty object bytes from 24,081
to 19,254. Windows includes the LLVM audit and Linux uses the portable
partition hook. The time includes the library build and test link with
tracing, excluding test execution. [Windows](adapt-probe.jsonl) and
[Linux](linux-adaptive-probe.jsonl) also checked eleven builds with
changes to the caller, the callee, the signature and the number of
callers, inline assembly, `inline(never)` and a reversion. Each program
checked its computed value. The earlier eager policy also reduced time
on [Windows](imports-itoa.jsonl) and [Linux](linux-imports.jsonl), but
moved the code before seeing which function changed.

```sh
python tools/check_function_imports.py --adaptive --cpus 6 12
python tools/profile_edit.py --itoa target/low-itoa --modes observe adaptive --cpus 6 12
taskset -c 6,12 python3 tools/profile_edit.py --itoa target/rc2-itoa --modes caller adaptive
```

The tool copies the fixture source into a temporary directory.

## Linux link cost

On WSL, repeated tool searches on the inherited PATH dominated this
small test. With a checked private GNU tool prefix, the static executable
had the same SHA-256 for every corresponding edit. The prefix avoids
repeated searches for GNU nm and strip. A separate option prelinks the
eligible Rust test runtime and reuses that ELF shared library.

| Four warm edits | Wall ms | Inside the linker call ms |
| --- | ---: | ---: |
| [Inherited PATH](linux-gnu.jsonl), static | 156.7 | 98.3 |
| Same, static with GNU prefix | 75.9 | 16.4 |
| Same, prelinked runtime | 181.0 | 117.6 |
| Same, runtime and prefix | 69.4 | 9.4 |
| [Linux-only PATH](linux-runtime-native-path.jsonl), static | 73.2 | 15.8 |
| Same, prelinked runtime | 69.3 | 9.7 |

Here the wall timer includes Cargo and test execution. On the
[earlier inherited PATH run](linux-runtime.jsonl) the runtime alone
also failed to reduce wall time. WSL PATH results depend on the host.
The static image used 1,082,152 bytes. The split image used 16,976 bytes
and needed a 2,088,264-byte shared object. The check verifies immediate
binding, RELRO, stack permissions, fallback for custom allocators and
unsupported dependencies, and recovery from a missing runtime. The
linker still builds the project ELF image on every edit. There is no
general in-place ELF updater here.

```sh
driver=target/experiment/release/skyforge-rustc
python3 tools/link_runtime.py --driver "$driver"
taskset -c 6,12 python3 tools/link_checks.py --driver "$driver" --gnu-tools --rounds 4
PATH="$CARGO_HOME/bin:/usr/local/bin:/usr/bin:/bin" taskset -c 6,12 python3 tools/link_checks.py --driver "$driver" --rounds 4
```

### Bounded runtime verification

Checking the installed ELF runtime used to load all 2,088,264 bytes of
the source library in a single allocation. The driver can now hash the
source while comparing it with the output using two 32 KiB buffers.
It still checks every byte before choosing the dynamic plan. Initial
installation keeps a private copy. [Link checks](linux-runtime-stream.jsonl)
include a conflicting last byte with preserved identity and timestamp,
a symlink, custom allocation and transitive dynamic dependencies.
A bad installation falls back to ordinary static linkage.

Four [alternating itoa edits](runtime-stream.jsonl) took 1.92 → 1.51 ms
inside the check with whole-file and streaming reads, respectively.
Median end-to-end time was 58.0 → 58.5 ms. The motivation for keeping
the new path is its bounded allocation. Neither run demonstrates a
material end-to-end advantage.

```sh
python3 tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --modes data-split-buffer data-split
python3 tools/link_checks.py --driver target/experiment/release/skyforge-rustc --rounds 1
```

## Incremental linking on Windows

These Windows measurements use the x64 MSVC development preset. It
enables `/INCREMENTAL /OPT:NOREF,NOICF` for eligible tests. The test
harness is still optimized, but the link options, image size and layout
differ from a normal release. Use ordinary Cargo for release validation.

With sixteen native objects and a 32-function test, giving LINK stable
names on the **first** build mattered. [Without it](link-slots-control.jsonl)
the first edit put 16 new modules in the link and triggered a full pass.
[With it](slots-restart.jsonl), LINK saw zero new modules and two changed
out of 46. Fifteen retained objects, a restored ILK or a matched input
record alone would not establish this.

In a [separate Windows Job comparison](link-slots-job.jsonl), median
command time for five warm edits went from 158 ms with compact linking
to 96 ms with `slots`. Job CPU went from 172 to 94 ms and sampled peak
private working set from 35 to 25 MiB. The image grew from 17,408 to
52,736 bytes, plus a separate ILK of roughly 620 KiB. Validity checks
execute the selected image outside each timer.

The [restart experiment](restart.md) can retain the LINK input history
through idle shutdown. After a verified handoff LINK saw zero new modules
and two changed. On a clean restart the Job read 4.12 MiB, down from
9.45 MiB, plus 0.68 MiB read during the preceding shutdown.

Two targets under [share](slots-targets.jsonl) and in [private
histories](private-targets.jsonl) used separate names in one host.
[Recovery checks](slot-recovery.jsonl) replaced the temporary aliases,
restored an older output pair, reverted code, removed the ILK and ran
a foreground fallback with a pre-existing staging directory.
[Compact](member-compact.txt) and [development](member-slots.txt) builds
also exercised a nested member, with a [Linux control](linux-member.txt).

```sh
python tools/check_persistent_link.py --preset slots --share --no-prime --cpus 6 12
python tools/check_persistent_link.py --preset slots --share --timing --rounds 5 --cpus 6 12
python tools/check_persistent_link.py --preset slots --share --recover --foreground --restart --assert-switch --cpus 6 12
python tools/check_link_targets.py --share --cpus 6 12
```

## Two concurrent warm builds

One Cargo job per copy on logical CPUs 4, 6, 10 and 12. The two copies
receive different edits. Each wave times the pair from launch through
the last `test --release --frozen --no-run`. The script alternates which
arm runs first, checks the resulting executables outside the timer and
counts setup separately. Both arms have warm incremental state. The
Windows arm uses the MSVC `slots` development preset with `share`.
The linker options differ from release validation. These small tests
measure a constrained workstation, with no extrapolation to more copies.

| Windows, Cargo → Skyforge | Wall ms | Job CPU ms | rustc CPU ms | LINK CPU ms | Peak private WS MiB | Peak private commit MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [itoa, 4 edits](copies-adaptive.jsonl) | 512 → 262 | 930 → 539 | 516 → 391 | 156 → 78 | 133 → 73 | 372 → 261 |
| [ripgrep, 3 edits](rg-slots-stable.jsonl) | 1,117 → 627 | 2,313 → 1,328 | 1,250 → 859 | 641 → 188 | 341 → 203 | 518 → 483 |

All figures are medians. Compiler and linker CPU and working sets
are sampled. Job CPU covers the full tree. Summing working sets counts
shared pages multiple times. That sum increased from 285 to 360 MiB
on itoa and fell from 574 to 413 MiB on ripgrep. The idle hosts retained
45 and 19 MiB of private working set respectively. Cargo exited.
Unchanged waves took 88 → 18 and 172 → 74 ms.

In the [first ripgrep trial](rg-slots.jsonl) the opening edit took
6,200 ms with Skyforge. It retained only 295 of 754 baseline-linked
objects by the last edit. Stable relative output directories brought
the opening edit to 917 ms and left 750 of 754 objects linked to the
baseline on the last edit, along with 752 pre-LTO files. On itoa the
last edit left 22 of 23 objects and 22 of 23 bitcode files linked.
These counts measure identical underlying files. Rustc can still spend
CPU checking a shared object and LLVM can reoptimize its importer.

Earlier itoa trials used [the original directories](copies-slots.jsonl),
[stable directories](copies-slots-final.jsonl) and [eager placement
with predicate recovery](copies-imports.jsonl). Eager placement brought
485 ms down to 244 ms and Job CPU from 969 to 461 ms. This short
result combines two changes and does not isolate their contributions.
The adaptive policy first identified a change in the input MIR. Its
four individual Skyforge waves took 396, 264, 260 and 252 ms.

```sh
python tools/profile_processes.py --itoa target/low-itoa --share --copies 2 --cpus 4 6 10 12 --development slots
python tools/scaling.py prepare ripgrep --root target/low-rg --count 1
python tools/profile_processes.py --fixture target/low-rg --rounds 3 --share --copies 2 --cpus 4 6 10 12 --development slots
```

Use `--launcher` to point at the prepared development build. The fixture
pins [ripgrep at 4649aa9](https://github.com/BurntSushi/ripgrep/tree/4649aa9700619f94cf9c66876e9549d83420e16c).
The ripgrep row predates the new automatic grouping of imported generics.

### Rechecking ripgrep on two CPUs

The [follow-up run](v2-rg-win.jsonl) includes the current automatic
grouping and Windows heap reclamation. This time both copies shared
just CPUs 6 and 12. The preparation, validation, one-job budget per copy
and MSVC development preset were the same as above. The scalar policy
and experimental frontend checkpoints were off.

| Median across three edits | Cargo | Skyforge |
| --- | ---: | ---: |
| Both copies finished, ms | 1,210 | 683 |
| Job CPU, ms | 2,125 | 1,219 |
| Sampled rustc CPU, ms | 1,125 | 797 |
| Sampled LINK CPU, ms | 625 | 188 |
| Peak private working set, MiB | 341 | 203 |
| Peak private commit, MiB | 517 | 473 |
| Retained private commit, MiB | 0 | 22 |
| Job read / write, MiB | 186 / 55 | 28 / 34 |

The timed edit waves were 1,579, 1,210 and 1,197 ms for Cargo and
993, 680 and 683 ms for Skyforge. That gives **1.77×** at the median.
Unchanged waves took 180 → 78 ms. The Job's I/O counters include
cached traffic. All three edits left 750 of 754 private objects and
752 of 754 pre-LTO files linked to the baseline. CPU and wall times
come from the measurements, independently of those file counts.
Different CPU limits prevent attributing the difference from the
four-CPU row to a particular change.

```sh
python tools/scaling.py prepare ripgrep --root target/rc2-rg --count 1
python tools/profile_processes.py --fixture target/rc2-rg --rounds 3 --share --copies 2 --cpus 6 12 --development slots --launcher target/experiment/release/skyforge.exe
```

## Returning constant data from generic code

The literal-only results in this section and the next use the
version 1 hook at `fab09ee`. The [version 2 comparison](#changing-the-range-without-recompiling-its-callers)
uses the same fixture and adds an arithmetic control.

The pinned itoa fixture adds a branch to `Buffer::format<I>`. On one
input the method returns six hexadecimal characters. The benchmark
changes those characters on every edit. Upstream itoa does not contain
this branch. This detail matters because the experiment moves a
directly returned literal into a private static in the library. It is
particularly favorable to this exact edit.

`SKYFORGE_LITERAL_DATA=1` enables the [compiler hook](../../../driver/src/literal.rs)
for eligible development builds. Cargo gives those libraries a separate
unit identity and passes a tracked metadata argument. Rustc still
constructs the static and compiles every consumer. No tool rewrites
the checkout, substitutes a test result or patches an executable.

[Four alternating single-copy edits](data-edit.jsonl) on WSL2 with
tracing, a Linux-only PATH, one Cargo job and a static test runtime.
The control uses the prepared compiler's default partitioning.

| Median per edit | Default | Literal data |
| --- | ---: | ---: |
| CLI wall ms | 106 | 66 |
| Library compiler CPU ms | 16.0 | 16.4 |
| Test frontend wall ms | 15.1 | 15.5 |
| Test backend submission wall ms | 28.6 | 3.9 |
| Test backend join wall ms | 14.6 | 0.1 |
| Test compiler CPU ms | 64.7 | 25.8 |
| Link child CPU ms | 13.6 | 13.8 |
| Test objects with the same identity, mtime and SHA-256 | 9 of 10 | 11 of 11 |

The library still produced new data. Separating that change let rustc
keep the downstream code. Process CPU comes from `getrusage` on the
compiler and separately on waited children between prelink and exit.
Submission and join are caller wall spans. They can overlap other work.
Their sum is not an LLVM CPU measurement.

With the same compiler change in both arms, [prelinking libtest](data-split-edit.jsonl)
brought the Linux link call from 14.3 to 8.5 ms. Link child CPU fell
from 12.9 to 7.4 ms. The median command went from 62 to 57.5 ms.
About 11 ms went to the library frontend, 17 ms to the test frontend
and 7 ms to build work outside the compiler requests. A faster linker
alone cannot remove that work.

### Two simultaneous copies

[Four warm waves](memory-data.jsonl) per arm, each with its own
incremental history. These commands disable tracing. The [memory
method](linux-memory.md#reproduce) applies. Values are Cargo → Skyforge.

| Prepared option | Wall ms | Tree CPU ms | Peak charge MiB | Retained anonymous MiB |
| --- | ---: | ---: | ---: | ---: |
| Literal data | 159.3 → 77.9 | 292.7 → 135.7 | 90.2 → 91.2 | 0 → 20.4 |
| Literal data and prelinked runtime | 148.4 → 64.0 | 270.9 → 114.7 | 89.4 → 84.4 | 0 → 20.3 |

The second comparison is **2.32×**. In an [earlier paired run](data-scopes.jsonl)
the default policy took 121.5 ms against Cargo's 151.5 ms. The
literal-only arm took 78.2 ms against Cargo's 149.1 ms. Its peak
charge was 85.7 MiB, below Cargo's 89.6 MiB, while the repeat
above went slightly over Cargo. Changing the data layout and linking
a shared runtime can both affect the generated program. Both features
are opt-in. Use unmodified Cargo for release validation.

In the last wave, 22 of 24 private native objects and 22 of 24 private
bitcode files still shared their underlying files with the baseline.
Those counts include both checkouts and the upstream library. They
measure physical sharing separately from CPU and wall time.

### Correctness controls

An [initial Linux check](data-valid.jsonl) linked a separate consumer
with stock rustc. It then switched the prepared Cargo build between
the ordinary and experimental modes. Both binaries passed their
independent oracles after edits. Two fresh requests called the
compiler zero times even though Cargo replayed the earlier diagnostics.
A bad edit produced E0308 and a repaired edit ran successfully. A
procedural macro received the original tokens.

The [extended Windows check](win-data-check.jsonl) used a separate
stock consumer and the same compiler hook with byte strings included.
Two equal-width edits, first to text and then to bytes, each kept all
17 consumer objects. Changing width, escaping or Unicode text kept 16.
Tests cover raw literals, empty data, embedded zero and non-UTF-8 bytes,
a colliding generic parameter name, file and source location macros,
borrowed inputs, const functions, fixed-size arrays and compiler errors.
Preserving source spans can invalidate work after a length change.

The [extended Linux check](data-extended.jsonl) also kept 17 of 17
objects for each equal-width edit. In Cargo sessions it verified that
the experimental and ordinary binaries stayed distinct. With optimization
or incremental compilation disabled, changing the flag produced no
additional binary. A procedural macro still saw its original tokens.

```sh
python3 tools/check_literal_data.py --cpus 6 12
python3 tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --modes auto data
python3 tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --modes data data-split
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --cases data data-split
```

## A change to executable code

The second itoa edit changes slice bounds inside the generic function
and holds a separate literal branch fixed. Every executable checks the
new substring and the unchanged branch. The [single-copy trace](body-check.jsonl)
shows nine of ten consumer objects retained. Backend submission and
join still cost about 46 ms. The constant-data experiment alone helped
little with this kind of edit.

[Two simultaneous builds](body-scopes.jsonl) on WSL2, four paired
edits per row, with one Cargo job per copy. Each row has a separate
control. Values are Cargo → Skyforge.

| Configuration | Wall ms | Tree CPU ms | Peak cgroup MiB |
| --- | ---: | ---: | ---: |
| Automatic | 153.9 → 126.4 | 285.1 → 221.1 | 89.5 → 83.9 |
| Literal data | 156.4 → 126.3 | 285.5 → 220.9 | 86.3 → 83.6 |
| Literal data and prelinked runtime | 149.0 → 116.8 | 283.1 → 212.5 | 91.6 → 85.9 |

```sh
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --cases body body-data body-split
```

## Changing the range without recompiling its callers

Version 2 of `SKYFORGE_LITERAL_DATA=1` also separates a pair of literal
bounds from a generic function that returns a borrowed slice. The
[driver](../../../driver/src/literal/bounds.rs) keeps the original range
for type inference. Only a matching typed expression can use the two
`usize` values from the library. This is a development option. It can
cost a load in the generated program. It does not predict which
branches or instructions are equivalent.

[Windows](bounds-win.jsonl) and [WSL2](bounds-linux.jsonl) used a
separate consumer built by unmodified rustc. Each of three changes to
text, byte and generic slice windows, including a reversion, kept all
18 consumer objects. Editing an `Index<Range<i32>>` implementation's
input instead retained 16. The programs checked the actual selected
elements, a short input, a panic location and a custom indexing
operation. The ordinary and modified compilers both rejected a bad
index type.

Four alternating edits per arm with tracing and one Cargo job.
The times include the library, consumer build and link. Both arms
use the static test runtime. Each row compares the prepared default
to the data option.

| Single copy | Wall ms | Test frontend ms | Submit ms | Join ms | Test compiler CPU ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Windows, range](bounds-win-body.jsonl) | 283 → 210 | 33.1 → 32.4 | 51.8 → 9.3 | 37.3 → 7.6 | 148.4 → 70.3 |
| [WSL2, range](bounds-body.jsonl) | 111 → 66.5 | 14.8 → 14.7 | 29.9 → 3.8 | 18.8 → 0.1 | 67.9 → 25.0 |
| [WSL2, arithmetic](logic-body.jsonl) | 109.5 → 114 | 15.2 → 15.7 | 30.3 → 30.9 | 18.1 → 18.5 | 69.7 → 69.7 |

The range edit went from nine of ten consumer objects retained to
eleven of eleven on both systems. The arithmetic control changes
addition to XOR to OR on bytes of the formatted string. It calculates
the bounds at runtime. Both arms kept nine of ten, and the data option
slowed down the single-copy build. Submission and join measure wall
time in the calling thread.

### Two copies with Cargo's default job count

[Range waves](bounds-scopes.jsonl) and [arithmetic waves](logic-scopes.jsonl)
on WSL2. Each row is the median of four warm `test --release --no-run`
waves per arm on the same two logical CPUs. Cargo chooses its own
parallelism within the CPU allocation. Both arms use independent
outputs and run the resulting executables outside the timer. See the
[cgroup method](linux-memory.md#reproduce). Each row has its own
Cargo control and reports Cargo → Skyforge.

| Edit and option | Wall ms | Tree CPU ms | Cgroup peak MiB | Sampled peak anonymous MiB |
| --- | ---: | ---: | ---: | ---: |
| Range, automatic | 151.5 → 119.9 | 277.8 → 215.7 | 88.1 → 83.6 | 68.1 → 56.9 |
| Range, data | 146.4 → 77.6 | 273.2 → 130.1 | 91.3 → 81.2 | 64.4 → 51.1 |
| Range, data and prelinked runtime | 148.9 → 66.2 | 274.7 → 118.6 | 91.7 → 82.3 | 66.0 → 51.2 |
| Range, data repeat | 144.7 → 73.3 | 271.9 → 128.1 | 90.6 → 86.2 | 62.2 → 51.3 |
| Arithmetic, automatic | 149.8 → 122.3 | 281.2 → 220.2 | 90.0 → 83.9 | 65.0 → 57.2 |
| Arithmetic, data | 148.2 → 118.2 | 279.7 → 218.0 | 90.8 → 83.7 | 65.1 → 57.2 |
| Arithmetic, data and prelinked runtime | 152.9 → 124.4 | 288.3 → 225.7 | 89.9 → 87.7 | 61.6 → 57.2 |

The best range result was **2.25×**. In that row summed peak RSS rose
from 333 to 407 MiB, including shared mappings. Retained anonymous
memory rose from zero to 20.5 MiB until idle shutdown. The arithmetic
control stayed near **1.22–1.25×** and the prelinked runtime did not
help in that run. Both edits are controlled changes to the pinned itoa
fixture. Neither measures all edits in a project.

Run the first two commands on either platform. For the paired Linux
commands prepare the [runtime](#linux-link-cost) and use the Linux-only
PATH from the [memory check](linux-memory.md#reproduce).

```sh
python3 tools/check_literal_data.py --cpus 6 12
python3 tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --body --modes auto data
python3 tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --logic --modes auto data
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --cases jobs-body jobs-bounds jobs-bounds-split jobs-bounds
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --cases jobs-logic jobs-logic-data jobs-logic-split
```

## Keeping larger functions out of their callers

An arithmetic edit still needed about 48 ms of backend submission and
join on WSL2. The edited generic function called several `#[inline]`
integer formatters. With `SKYFORGE_OUTLINE=1`, the [pinned compiler](../../../driver/src/library.rs)
can leave those definitions in the library. It can also keep the edited
function's own instances separate from the test code. This affects all
eligible functions in a selected workspace library. It needs no pattern
match on the arithmetic expression or the project.

Four alternating edits with one Cargo job. Both sides use the prepared
driver and a static runtime. Compare the usual policy to reduced inlining.

| One copy | CLI wall ms | Library wall ms | Test frontend ms | Submit ms | Join ms | Test link ms | Test compiler CPU ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [WSL2](outline-edit.jsonl) | 109.5 → 75.5 | 16.5 → 16.5 | 14.9 → 14.6 | 29.4 → 9.2 | 17.6 → 5.2 | 15.3 → 15.3 | 67.3 → 34.1 |
| [Windows](outline-win-edit.jsonl) | 288.5 → 225.5 | 66.2 → 62.3 | 32.4 → 33.4 | 54.2 → 18.5 | 39.6 → 17.9 | 51.2 → 50.5 | 156.3 → 93.8 |

The test compiler retained nine of ten objects under the usual policy
and ten of eleven with reduced inlining. Both needed a new object and
a link. The cost of generating the new object accounts for most of
the wall difference. Windows CPU counters have coarse resolution.

[Two-copy arithmetic edits on WSL2](outline-scopes.jsonl), with Cargo
choosing the job count, on the same CPUs as the range trials. Four
warm compile-only waves per arm. Values are Cargo → Skyforge. The
last column counts anonymous pages of live build processes. The
cgroup peak includes file cache, kernel and the measurement supervisor.

| Prepared compiler | Wall ms | Tree CPU ms | Peak charge MiB | Sampled peak anonymous MiB |
| --- | ---: | ---: | ---: | ---: |
| Automatic | 155.1 → 125.3 | 287.2 → 226.8 | 92.3 → 83.6 | 66.5 → 57.0 |
| Reduced inlining, Cargo set up first | 156.5 → 83.0 | 286.8 → 152.6 | 86.2 → 91.8 | 59.4 → 54.5 |
| Reduced inlining, Skyforge set up first | 148.7 → 82.3 | 276.5 → 149.3 | 90.8 → 81.5 | 64.0 → 54.1 |
| Reduced inlining and prelinked runtime | 145.2 → 79.5 | 274.8 → 141.5 | 91.3 → 88.8 | 64.4 → 54.5 |

The two reduced-inlining rows achieved **1.81–1.89×** wall speedup.
Each retained about 21 MiB of anonymous memory until idle shutdown.
Summed RSS rose from 289–314 to 416–423 MiB. The first row with
reduced inlining exceeded Cargo's peak charge. See the [memory
follow-up](linux-memory.md#memory-between-the-library-and-the-test) for
the diagnostics and control runs. These timings precede that follow-up.

### Checking the tradeoff

On [Windows](outline-win.jsonl) and [WSL2](outline-linux.jsonl) a
synthetic library was linked to a separate consumer built with stock
rustc. Changing an ordinary helper with an inline hint retained 11 of
13 consumer objects normally and all 13 with reduced inlining.
Changing generic logic retained 11 and 12 respectively. After each
change, the program checked all 256 byte values. A reversion and an
undefined name verified invalidation and diagnostics. On
[Windows](outline-select-win.jsonl) and [WSL2](outline-select.jsonl),
the Cargo checks switched between four separate sets of artifacts.
Returning to an unchanged mode invoked no compiler.

A second check timed 524,288 integer conversions per run, half `u64`
and half `i32`, with the original upstream itoa source. Each binary
checked 2,048 outputs against standard formatting outside the timer.
Eight alternating runs per arm after a warm-up pair took a median
**1.80 → 1.99 ms** on WSL2 and **1.80 → 2.09 ms** on Windows.
The added calls can hurt execution speed. This is why the option
requires explicit selection and is inappropriate for benchmarking
the final program.

Use the [pinned fixture and runtime](linux-memory.md#reproduce).
The last command requires the Linux ELF runtime.

```sh
python3 tools/check_outline.py --itoa target/rc2-itoa --cpus 6
python3 tools/check_literal_data.py --cpus 6 12
python3 tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --logic --modes auto outline
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --cases jobs-logic jobs-outline jobs-outline jobs-outline-split
```

## Reusing public paths in diagnostics

In the pinned itoa tests, a deprecation warning made rustc walk the
public exports of the dependency graph on every edit. The
[prepared compiler](../../driver.md#reusing-paths-in-diagnostics)
now restores the visible parent map for a green query and checks its
entire result fingerprint. A crate that never asks for this map pays
no serialization cost.

| One copy, four arithmetic edits | Test frontend ms | Wall ms | Lookup ms | Re-encode ms | Extra payload |
| --- | ---: | ---: | ---: | ---: | ---: |
| [WSL2](visible-profile-linux.jsonl) | 14.65 → 12.33 | 108 → 107 | 0.95 | 0.04 | 91,886 bytes |
| [Windows](visible-profile-win.jsonl) | 32.15 → 29.80 | 279 → 278.5 | 1.81 | 0.35 | 91,043 bytes |

The arrows compare Skyforge with path reuse disabled and enabled.
These are medians with tracing. They include a fresh lint decision on
every edit. The Linux map had 10,250 entries. Representing every key
and value as a separate 16-byte definition hash would take 328,000
bytes before framing. The payload groups children by parent and crate.
The initial construction costs extra. On the [Linux diagnostic fixture](visible-linux.jsonl)
it took 0.65 ms to group and write the first map. An unchanged map can
pass the verified groups to the encoder on the current compiler thread.

### Two warm copies

[Separate comparisons with Cargo](visible-paired.jsonl) used the
[Linux memory procedure](linux-memory.md#reproduce), two copies and
eight measured waves per configuration. All figures below are medians
for whole waves with Cargo's job count unset and two CPUs available.
Each build produced a linked test executable. Every executable ran
after timing.

| WSL2, arithmetic changes | Wall ms | Tree CPU ms | Peak cgroup MiB | Sampled peak anonymous MiB |
| --- | ---: | ---: | ---: | ---: |
| Cargo, matched with reuse off | 147.4 | 275.2 | 91.4 | 63.3 |
| Skyforge, reuse off | 119.0 | 218.3 | 83.6 | 56.9 |
| Cargo, matched with reuse on | 146.2 | 273.9 | 90.3 | 60.9 |
| Skyforge, reuse on | 124.7 | 213.4 | 80.5 | 53.4 |

The separate runs favored disabling reuse on wall time, even though
the frontend, CPU and memory measurements favored enabling it.
A direct comparison alternated both Skyforge configurations on identical
edits with [the default prepared first](visible-compare-1.jsonl) and
[the disabled setting prepared first](visible-compare-2.jsonl). Each
arm used separate source copies, Cargo homes, user session directories
and cgroups. An earlier trial shared a two-host budget, causing one
arm to restart Cargo on each edit. That trial was discarded. All four
measured groups had seven idle processes each at the end of timing and
none after the idle deadline.

| Direct comparison, eight waves per arm | Wall ms | Tree CPU ms | Peak cgroup MiB | Sampled peak anonymous MiB |
| --- | ---: | ---: | ---: | ---: |
| Reuse off (`skyforge`) | 124.2 | 216.8 | 83.9 | 57.1 |
| Reuse on (`control`) | 122.3 | 211.9 | 80.8 | 53.5 |

Peak charge fell in all eight direct pairs. Wall time differed by
−13 to +12 ms, too variable to establish a reliable end-to-end win.
Both modes retained about 21 MiB of anonymous pages until shutdown.
In the Cargo comparison, summed peak RSS increased from 320 to 425 MiB
with Skyforge. This metric counts common library mappings repeatedly.

### Diagnostic correctness

[Windows](visible-win.jsonl) and [Linux on WSL2](visible-linux.jsonl)
each include 17 cases. The checks compare JSON diagnostics to fresh
stock rustc, execute every successful test, change a re-export and an
upstream definition order, and switch between compilers. A peer reused
the producer's map after a source change. A second peer independently
recomputed and compared it. Swapping two real parent definitions in
a disposable private cache failed the fingerprint check. The next edit
used the repaired map. A failed lint never published a replacement.
The tests assume trusted local incremental files.

Run these separately with the [pinned itoa fixture](linux-memory.md#reproduce).
The last commands need Linux cgroup v2. The extra `profile_edit.py` run
primes the OS file cache outside the measured scopes.

```sh
python3 tools/check_visible.py --cpus 6 12
python3 tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --logic --modes no-paths auto
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --cases jobs-no-paths jobs-logic jobs-logic jobs-no-paths
python3 tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --modes auto
for first in control skyforge
do
    python3 tools/profile_processes.py --itoa target/rc2-itoa --cpus 6 12 --linux-cgroup --rounds 4 --share --copies 2 --cargo-default-jobs --compare-skyforge --logic --prime-first "$first" --no-visible-paths
done
```

## Earlier controls

An [early two-process run](cold-pair-early.txt) preceded the check for
physical sharing of the finalized files. The first predicate probes
on [Windows](green-peer.jsonl) and [Linux](linux-green.jsonl) preceded
the destructor and vtable tests. The initial single-caller checks on
[Windows](check-imports.jsonl) and [Linux](linux-import-probe.jsonl)
used eager placement. The [next check](linux-adapt-probe.jsonl) waited
for an upstream edit. In an [early Linux profile](linux-adaptive.jsonl)
the adaptive arm took 97.5 ms with 28.1 ms in submission, 14.9 ms
joining LLVM and 16.5 ms in the test link. These are medians of wall
spans. They explain why reducing link time alone had a limited effect.
