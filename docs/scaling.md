# Concurrent warm release builds

How long does it take for the **last linked test executable** to be ready after a source edit in every worktree? This benchmark runs the same command concurrently in 3, 5 and 10 detached Git worktrees of [Cargo at 3acc79c](https://github.com/rust-lang/cargo/tree/3acc79c0c841844675bc53a605922dbfc441e750).

```text
cargo test --release --offline --locked -p cargo --lib --no-run
```

The command selects Cargo's library test target. Each worktree has a private, fully warmed target directory for each of three modes. Plain Cargo and Cargo with sccache use the toolchain's normal job limits. Skyforge uses `skyforge session test` with the same flags. All three set `CARGO_BUILD_INCREMENTAL=true`. This enables incremental release builds and avoids sccache rejecting `CARGO_INCREMENTAL=1`. The project configuration, including its checkout-specific environment variable, is unchanged.

## Reproduce

Use a disposable directory on a filesystem with room for 30 release targets, a Cargo home and a private sccache. The Windows experiment uses the x86-64 MSVC host, Rust 1.100.1 and sccache 0.18.0. Run from the Skyforge checkout in PowerShell. Use a new root for a new experiment. Only run this on a trusted machine because building upstream code executes its build scripts and procedural macros.

```powershell
rustup toolchain install 1.100.1 --profile minimal --component rustc-dev,llvm-tools-preview
python tools/rustc.py --stable session-setup
python -m pip install --target target/profile-py psutil==7.1.3
$env:PYTHONPATH = (Resolve-Path target/profile-py).Path
python tools/scaling.py prepare cargo --root target/sf-scale --count 10
$start = 0
foreach ($width in 3, 5, 10) {
    python tools/scaling.py prime --root target/sf-scale --start $start --count $width --batch 3
    if ($LASTEXITCODE) { throw 'Prime failed' }
    python tools/scaling.py run --root target/sf-scale --count $width --rounds 6 --first-edit ($width * 16) --cpu-profile > "target/scale-$width.jsonl"
    if ($LASTEXITCODE) { throw 'Measurement failed' }
    $start = $width
}
python tools/scaling.py summarize target/scale-3.jsonl target/scale-5.jsonl target/scale-10.jsonl
```

The default creates the worktrees inside the scratch root. Use `--worktrees-root <short-path>` on `prepare` to put them in short, separate directories. Deep Windows paths can exceed the command-line limit when sccache launches rustc. The private sccache server uses a separate port, configuration and cache. No user server is stopped or flushed. To repeat a measurement on the same targets, change `--first-edit` to an unused contiguous range. The control command `prime` accepts a smaller batch size on machines with limited memory. This does not limit concurrency in `run`.

The same runner also accepts `itoa`, `regex` and `ripgrep` during preparation. Use a different scratch root for each fixture.

## What is timed

1. Preparation fetches the pinned revision and lockfile dependencies once. Priming builds each target, then runs an oracle against that exact executable. These steps are outside the comparison.
2. The first command on a warmed target includes a real edit and, for Skyforge, opening a session. This is the separate `open` row. The sccache server is already running. The harness extends the Skyforge idle timeout to one hour for the comparison. It closes all sessions at the end of the run.
3. Each round changes one branch in `src/util/edit_distance.rs`. The value differs by worktree and round. All modes receive identical source bytes for a given worktree and round. The order rotates. The timer starts after the edits, when one gate releases all waiting threads. It includes Cargo startup for ordinary commands and request dispatch for prepared sessions, compilation, linking, output and completion. A session ends the request at its ready message. Each edited wave is immediately followed by an unchanged wave with no source writes.
4. Outside timing the harness checks the emitted path, runs a test that compares the compiled value with a private file, and verifies unchanged image hashes. At the end it runs every emitted executable's full selected suite and compares test names and outcomes across modes. A missing compile, unexpected dependency rebuild, lost graph or stale result fails the comparison.

## Reading the data

The JSONL header records the command, revision, lockfile hash, tool versions, binary hashes, modes and trial range. Each subsequent row describes one wave. The summary uses medians across waves, with nearest-rank p50, p95 and p99 over all individual command durations in a group. These are small samples. Tail estimates can be the maximum observed value.

On Windows a separate Job Object per mode measures aggregate user plus kernel CPU, including short-lived compilers, the metering worker and any active services it started. Read and write counts are logical transfer bytes, including cached and non-disk I/O. The job's cumulative memory high-water mark is **not** a per-wave peak. The harness samples summed private bytes and working sets of child processes at roughly 8 ms intervals. Shared mappings can appear in multiple working sets. Sampling can miss brief peaks. Retained private bytes are the live children immediately after the wave, before validation and idle shutdown.

With `--cpu-profile`, process handles retain exit counters for every observed PID and creation time. Attribution to rustc, Cargo and linkers is a breakdown of measured CPU. Processes wholly between observations can be absent. A long-running process contributes only its CPU delta. The Job total is authoritative. On other systems omit this flag. The harness omits metrics it cannot measure for live sessions.

Where recorded, each `process_spans_us` entry contains the process label, creation and exit offsets from the resource timer, and the process's CPU time. Spans cover processes that began and ended during that window. A compiler waits for its linker, so adding their wall times would double count part of the build. The `observed_io_bytes` entries give each label's read and write transfer bytes.

Use `--modes session --diagnose` in a separate run to trace compiler phases, query providers and native object identity. The diagnostic holds temporary links to completed objects so file identifiers cannot be recycled. It counts a reused object only when the new session has the same file under the same name. A green query, an available session and an identical object describe different things. Diagnostic waves incur extra work and stay out of the speedup calculation.

For a deeper local trace add `--self-profile`. This writes rustc profile data under each checkout's `target/skyforge-profile`. Inspect it with [measureme's summarize tool](https://github.com/rust-lang/measureme/tree/12.0.1/summarize). Profiles can include paths and compiler arguments. Keep them local.

Use `--jobs` and `--link-jobs` to vary Skyforge's admission budgets. The experimental `--frontend-jobs` selects the pinned compiler's frontend thread count for incremental test crates. `--backend-jobs` caps backend threads. On MSVC `--lld-jobs` also selects rust-lld, which changes the linker and can change runtime linkage. These options affect only Skyforge. The settings used for a run appear in the header.
