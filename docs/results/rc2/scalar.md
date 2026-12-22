# Isolating a changing integer operation in generic code

> **Benchmark correction.** Some early WSL2 runs disabled Cargo's compiler
> probe cache. See the [cache check](probes.md) and [updated comparisons](probes.md#two-warm-itoa-builds)
> before using the historical Cargo timings below.

An edit to one arithmetic operator in a generic library method used
to invalidate the test object's machine code as well. Keeping that
operation in a small private function let rustc retain **11 of 11**
test objects through each edit. The library still compiles and the
test still links. This is an opt-in [development experiment](../../driver.md#isolating-integer-operations).
A call can slow down the generated program. The [follow-up](#masks-and-comparison-thresholds)
extends the experiment to masks and thresholds, and shows where
source positions still cost a recompilation.

## Two simultaneous edits

The first version handled operations on pairs of integer locals.
Each row compares Cargo to a prepared `skyforge share test` session
on the same two logical CPUs (6 and 12 on an i9-12900K). Cargo chose
its own job count. Each copy had its own warm target. The harness
changed a branch in the pinned [itoa](https://github.com/dtolnay/itoa/tree/e2766b868e4ac1ae2bf5bea1ac43d4c0da23b899)
library to take two bytes from its output and choose a slice using
`(a + b) % 3`, `(a ^ b) % 3` or `(a | b) % 3`. The copies received
different edits. This is a deliberately small, favorable case.

The timer covers both `test --release --frozen --test test --no-run`
commands, with `CARGO_INCREMENTAL=1`. The harness executed the resulting
tests separately. These are medians across four edit waves per pair,
alternating which arm runs first. The Linux scalar row pools two
four-wave pairs with opposite setup order. Serial setup, unchanged
waves and verification are excluded. Speedup divides the Cargo median
by the paired Skyforge median. Compare each row to its own control.

### Windows 11 x64 MSVC

| Cargo → Skyforge | Wall ms | Speedup | Job CPU ms | rustc CPU ms | Link CPU ms | Peak private WS MiB | Peak private commit MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Automatic](scalar-ordinary-win.jsonl) | 544 → 348 | 1.56× | 914 → 617 | 508 → 438 | 172 → 117 | 138 → 93 | 375 → 389 |
| [Scalar](scalar-wave-win.jsonl) | 536 → 271 | 1.98× | 898 → 445 | 516 → 273 | 164 → 117 | 133 → 88 | 376 → 393 |
| [Scalar and development links](scalar-slots-win.jsonl) | 548 → 235 | 2.33× | 914 → 391 | 523 → 195 | 172 → 125 | 140 → 80 | 382 → 409 |

The last row uses a separate prepared build with [stable input slots](../../driver.md#trying-development-links-on-windows).
It saved wall time but its linker CPU was slightly above the scalar row.
Both memory columns are sampled. Private committed memory increased
despite the lower resident footprint. The last pair retained 54 MiB
of private commit and 44 MiB of private working set between edits.
Cargo retained zero. Job I/O counters went from 43 to 21 MiB read
and 8.4 to 4.0 MiB written. These include cached I/O.

### Linux under WSL2

| [Cargo → Skyforge](scalar-pair-linux.jsonl) | Wall ms | Speedup | Cgroup CPU ms | Peak charge MiB | Peak anonymous MiB | Retained anonymous MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Automatic | 164 → 132 | 1.24× | 278 → 215 | 89 → 80 | 63 → 54 | 0 → 21 |
| Scalar | 148 → 73 | 2.02× | 278 → 129 | 90 → 79 | 65 → 51 | 0 → 21 |
| Scalar and prelinked test runtime | 142 → 64 | 2.23× | 270 → 115 | 91 → 82 | 63 → 52 | 0 → 20 |

The [memory runner](linux-memory.md) isolates charges in delegated cgroup
v2 scopes. It resets `memory.peak` on the same descriptor per wave.
Anonymous memory is sampled. File charges depend on page ownership.
In the scalar pair summed peak RSS rose from 329 to 424 MiB. That
sum counts shared mappings for each process. Prepared processes
retain memory until idle shutdown. Results here are specific to
WSL2 and have not been reproduced on native Linux.

## Where the time went

Separate four-edit single-copy profiles used the same pinned test with
the ordinary prepared linker. Each column is a median in milliseconds.
The submit and join columns measure elapsed time around rustc's codegen
backend for the test. The CPU columns cover the compiler workers.

| Automatic → scalar | Wall | Library CPU | Test CPU | Test frontend | Submit | Join | Link |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Windows](scalar-profile-win.jsonl) | 274.5 → 209 | 54.7 → 31.2 | 171.9 → 78.1 | 28.7 → 28.4 | 54.9 → 12.2 | 41.8 → 12.7 | 49.8 → 52.4 |
| [WSL2](scalar-profile-linux.jsonl) | 105 → 63.5 | 16.1 → 18.0 | 62.8 → 21.7 | 12.4 → 12.0 | 29.7 → 3.9 | 17.9 → 0.1 | 14.8 → 14.6 |

Test object retention went from 9/10 to 11/11 on both platforms.
The original expression still went through rustc's checks. The largest
change was in code generation for the consumer. Library CPU went up
slightly on WSL2. The ordinary link and test frontend still cost about
the same. Object identity measures reuse of native files only.

## Runtime and correctness

An ordinary rustc consumer called the edited library 524,288 times
per path. The first pair warmed the binaries. Each row gives the
median of eight more pairs with alternating order. The inner timer
excludes startup, reference checks and printing.

| Ordinary → scalar | Regular formatting ms | Edited branch every call ms |
| --- | ---: | ---: |
| [Windows](scalar-runtime-win.jsonl) | 2.662 → 2.632 | 4.063 → 4.470 |
| [WSL2](scalar-runtime-linux.jsonl) | 2.562 → 2.552 | 5.302 → 5.408 |

Regular formatting was close. Forcing the branch every time made
it about 10% slower on Windows and 2% slower on WSL2. Keep this
option off when measuring or validating production builds.

The same logs include a `no_std` library with three changed operations
and a stock consumer. Each of seven revisions exercised 49 pairs
including integer limits. All eight consumer objects were retained
on every subsequent edit, including the reversion. Other probes covered
operators with custom implementations, two operations in one block,
overflow checks, debug info, attributes and diagnostics. The
[Windows](scalar-modes-win.jsonl) and [WSL2](scalar-modes-linux.jsonl)
Cargo probes switched between policies in a live session and ran the
resulting programs.

## Reproduce

Use the [pinned fixture and prepared build](linux-memory.md#reproduce).
Run the commands individually. Install the prerequisites for
[Windows development links](../../driver.md#trying-development-links-on-windows)
and build with `python tools/build_experiment.py --bitcode --host-units 1`
before the last Windows command. The original run kept this build in
`target/rc2-scalar`. Use `target/experiment/release/skyforge.exe` if
building into the default location.
Replace `6 12` with two available CPUs.

```sh
python tools/check_scalar.py --cpus 6 --itoa target/rc2-itoa
python tools/check_literal_data.py --cpus 6 12
python tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --logic --modes auto scalar

# Linux
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --rounds 4 --cases jobs-logic jobs-scalar jobs-scalar jobs-scalar-split

# Windows
python tools/profile_processes.py --itoa target/rc2-itoa --logic --share --cpus 6 12 --rounds 4 --copies 2 --cargo-default-jobs --prime-first cargo
python tools/profile_processes.py --itoa target/rc2-itoa --logic --share --cpus 6 12 --rounds 4 --copies 2 --cargo-default-jobs --prime-first cargo --scalar
python tools/profile_processes.py --itoa target/rc2-itoa --logic --share --cpus 6 12 --rounds 4 --copies 2 --cargo-default-jobs --prime-first cargo --scalar --launcher target/rc2-scalar/skyforge.exe --development slots
```

## Masks and comparison thresholds

The second version of the opt-in policy accepts a literal right operand
and all six integer comparisons. It requires a typed reference to the
private function in rustc's list of mentioned items and checks the
constant value as well as the instruction and types. Changing the
policy version invalidates the old Cargo unit and rustc history.

### Changing a mask

The two copies used the same setup as above. Instead of changing the
operator, each edit changed the integer in `(a ^ 17) % 3` to one of 16,
19 or 17. The harness checks that the resulting slice changed as
expected. Each pair had four warm edit waves. These measurements use
the new [worker memory settings](windows-memory.md).

| System and policy | Wall ms, Cargo → Skyforge | Speedup | CPU ms | Peak MiB | Retained MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| [WSL2, automatic](v2-pair-linux.jsonl) | 147 → 119 | 1.23× | 279 → 209 | 92 → 81 | 0 → 21 |
| [WSL2, scalar](v2-pair-linux.jsonl) | 158 → 74 | 2.15× | 296 → 132 | 91 → 84 | 0 → 21 |
| [Windows, scalar](v2-pair-win.jsonl) | 523 → 258 | 2.02× | 914 → 445 | 380 → 361 | 0 → 34 |
| [Windows, scalar and development links](v2-slots-win.jsonl) | 535 → 245 | 2.18× | 945 → 414 | 372 → 382 | 0 → 33 |

Windows measures sampled private commit in the Job. Private working
set peaked at 138 → 63 MiB for scalar and 138 → 60 MiB with the
development linker. The second pair required 11 MiB more peak
commit than Cargo. These are separately primed runs.

WSL2 measures cgroup peak charge and
sampled retained anonymous memory. In the scalar arm peak anonymous
memory went from 70 to 52 MiB, while the peak sum of process RSS
rose from 320 to 426 MiB. Shared pages can appear in several processes.
The peak charge for scalar was 3 MiB higher than for automatic.

### Where the edit time went

Each cell compares the automatic prepared compiler with scalar in
one checkout, using four warm edits. These traces measure the test
compiler except for overall command wall time. Phase medians need
not sum to the median wall time.

| System | Wall ms | Frontend ms | Submit ms | Join ms | Link ms | Compiler CPU ms | Retained test objects |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Windows](v2-mask-win.jsonl) | 289 → 220 | 29.4 → 29.7 | 55.0 → 12.4 | 42.8 → 12.4 | 51.5 → 50.9 | 156 → 86 | 9/10 → 11/11 |
| [WSL2](v2-mask-linux.jsonl) | 106 → 63 | 12.1 → 12.2 | 29.6 → 3.8 | 17.6 → 0.1 | 15.2 → 14.5 | 62 → 22 | 9/10 → 11/11 |

Most of the savings came from downstream code generation. On WSL2
the library compiler's own CPU time rose from 16.3 to 17.7 ms.
Every edit still needed a link.

### Code and runtime checks

The [Windows](v2-shapes-win.jsonl) and [WSL2](v2-shapes-linux.jsonl)
probes compile a consumer with ordinary rustc, check two different
masks in the same block, compare values on either side of the
threshold and inspect the four actual calls in optimized MIR.
Same-width edits and a reversion retained all eight consumer objects.
Removing a space retained seven. Increasing `1_234` to `10_000`
also retained seven. Rustc can still invalidate work when source
positions move. [Windows](v2-modes-win.jsonl) and
[WSL2](v2-modes-linux.jsonl) also passed the mode-switching checks.

Repeating the original operator runtime loop with this version
(8 samples of 524,288 iterations each), the edited path slowed from
4.24 to 4.49 ms on Windows and from 5.38 to 5.48 ms on WSL2.
The ordinary formatting path went from 2.72 to 2.69 ms on Windows
and from 2.67 to 2.70 ms on WSL2. These execution measurements
apply to the operator fixture. They do not measure mask performance.

Use the same prerequisites as above. Run `check_scalar.py` and
`check_literal_data.py` again, then run the applicable commands separately.

```sh
python tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --mask --modes auto scalar
# Linux
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --rounds 4 --cases jobs-mask jobs-mask-scalar
# Windows
python tools/profile_processes.py --itoa target/rc2-itoa --mask --share --cpus 6 12 --rounds 4 --copies 2 --cargo-default-jobs --prime-first cargo --scalar
python tools/profile_processes.py --itoa target/rc2-itoa --mask --share --cpus 6 12 --rounds 4 --copies 2 --cargo-default-jobs --prime-first cargo --scalar --launcher target/experiment/release/skyforge.exe --development slots
```
