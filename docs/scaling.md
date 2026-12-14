# Concurrent warm release builds

How long does it take for the **last linked test executable** to be ready after a source edit in every worktree? This benchmark runs the same command concurrently in 3, 5 and 10 detached Git worktrees of [Cargo at 3acc79c](https://github.com/rust-lang/cargo/tree/3acc79c0c841844675bc53a605922dbfc441e750).

```text
cargo test --release --offline --locked -p cargo --lib --no-run
```

The command selects Cargo's library test target. Each worktree has a private, fully warmed target directory for each of three modes. Plain Cargo and Cargo with sccache use the toolchain's normal job limits. Skyforge uses `skyforge session test` with the same flags. All three set `CARGO_BUILD_INCREMENTAL=true`. This enables incremental release builds and avoids sccache rejecting `CARGO_INCREMENTAL=1`. The project configuration, including its checkout-specific environment variable, is unchanged.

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

Use a disposable directory on a filesystem with room for 30 release targets, a Cargo home and a private sccache. The Windows experiment uses the x86-64 MSVC host, Rust 1.100.1 and sccache 0.18.0. Run from the Skyforge checkout in PowerShell. Use a new root for a new experiment. Only run this on a trusted machine because building upstream code executes its build scripts and procedural macros.

```powershell
rustup toolchain install 1.100.1 --profile minimal --component rustc-dev,llvm-tools-preview
python tools/rustc.py --stable session-setup
python -m pip install --target target/profile-py psutil==7.1.3
$env:PYTHONPATH = (Resolve-Path target/profile-py).Path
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

The HTML report runs offline. Switch between first commands, edits and unchanged builds, then select a time, memory or I/O metric. Hover over a wall-time dot to see an individual wave. The renderer checks the input matrices, tool versions and test outcomes before combining them.

## What is timed

1. Preparation fetches the pinned revision and lockfile dependencies once. Priming builds each target, then runs an oracle against that exact executable. These steps are outside the comparison.
2. The first command on a warmed target includes a real edit and, for Skyforge, opening a session. This is the separate `open` row. The sccache server is already running. The harness extends the Skyforge idle timeout to one hour for the comparison. It closes all sessions at the end of the run.
3. Each round changes one branch in `src/util/edit_distance.rs`. The value differs by worktree and round. All modes receive identical source bytes for a given worktree and round. The order rotates. The timer starts after the edits, when one gate releases all waiting threads. It includes Cargo startup for ordinary commands and request dispatch for prepared sessions, compilation, linking, output and completion. A session ends the request at its ready message. Each edited wave is immediately followed by an unchanged wave with no source writes.
4. Outside timing the harness checks the emitted path, runs a test that compares the compiled value with a private file, and verifies unchanged image hashes. At the end it runs every emitted executable's full selected suite and compares test names and outcomes across modes. A missing compile, unexpected dependency rebuild, lost graph or stale result fails the comparison.

## Reading the data

The JSONL header records the command, revision, lockfile hash, tool versions, binary hashes, modes and trial range. Each subsequent row describes one wave. The summary uses medians across waves, with nearest-rank p50, p95 and p99 over all individual command durations in a group. These are small samples. Tail estimates can be the maximum observed value.

On Windows a separate Job Object per mode measures aggregate user plus kernel CPU, including short-lived compilers, the metering worker and any active services it started. Read and write counts are logical transfer bytes, including cached and non-disk I/O. The job's cumulative memory high-water mark is **not** a per-wave peak. The harness samples summed private bytes and working sets of child processes at roughly 8 ms intervals. Shared mappings can appear in multiple working sets. Sampling can miss brief peaks. Retained private bytes are the live children immediately after the wave, before validation and idle shutdown.

With `--cpu-profile`, process handles retain exit counters for every observed PID and creation time. Attribution to rustc, Cargo and linkers is a breakdown of measured CPU. Processes wholly between observations can be absent. A long-running process contributes only its CPU delta. The Job total is authoritative. On other systems omit this flag. The harness omits metrics it cannot measure for live sessions.

Later runs also record user and kernel CPU separately, the number of memory samples and the longest sampling gap. Host busy and idle time include all logical CPUs across the whole machine. These give context for noisy waves. Only the Job CPU is attributed to the benchmark.

Where recorded, each `process_spans_us` entry contains the process label, creation and exit offsets from the resource timer, and the process's CPU time. Spans cover processes that began and ended during that window. A compiler waits for its linker, so adding their wall times would double count part of the build. The `observed_io_bytes` entries give each label's read and write transfer bytes.

Use `--diagnose` in a separate run to trace compiler phases, query providers and native object identity. On the Cargo fixture this also compares object identity in the stock modes. The diagnostic holds temporary links to completed objects so file identifiers cannot be recycled. It counts a reused object only when the new session has the same file under the same name. A green query, an available session and an identical object describe different things. Diagnostic waves incur extra work and stay out of the speedup calculation.

For a deeper local trace add `--self-profile`. This writes rustc profile data under each checkout's `target/skyforge-profile`. Inspect it with [measureme's summarize tool](https://github.com/rust-lang/measureme/tree/12.0.1/summarize). Profiles can include paths and compiler arguments. Keep them local.

Use `--jobs` and `--link-jobs` to vary Skyforge's admission budgets. The experimental `--frontend-jobs` selects the pinned compiler's frontend thread count for incremental test crates. `--backend-jobs` caps backend threads. On MSVC `--lld-jobs` also selects rust-lld, which changes the linker and can change runtime linkage. These options affect only Skyforge. The settings used for a run appear in the header.
