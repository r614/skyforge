# Skyforge

Skyforge coordinates concurrent Rust builds on one machine. It limits how many compiler and linker jobs run at once and can give new checkouts a warm incremental cache.

When coding agents explore changes in parallel, repeated cold builds compete for CPU and memory. Skyforge lets each checkout keep its own binaries, generated files and Cargo target lock while reusing compiler work from a trusted baseline. No changes to Cargo.toml are required.

## Use your existing Rust toolchain

Install both commands from this checkout with Rust 1.85 or newer. We tested Rust 1.100.1 on Windows x64.

```sh
cargo install --path . --locked
skyforge test --release
```

| Goal | Command |
| --- | --- |
| Limit contention across builds | `cargo skyforge test --release` |
| Also share incremental state | `cargo skyforge share test --release` |
| Repeat one test command in a [prepared session](#repeat-tests-in-a-session) | `skyforge session test --frozen --release` |
| See active builds, waits and limits | `cargo skyforge status` |
| Inspect the on-disk store | `cargo skyforge stats` |

`skyforge test` skips the outer Cargo subcommand lookup. Both forms leave dependency resolution, lockfiles, freshness checks and test selection with the project's Cargo. A Rust upgrade needs no Skyforge driver update for these commands. `skyforge enable` opens a scheduled child shell. Type `exit` to leave.

Use the same command in each checkout. Scheduling works in any Cargo project. The local coordinator starts on demand and exits after ten idle seconds. You can also schedule ordinary Cargo commands by setting `RUSTC_WRAPPER=cargo-skyforge`.

**Use scheduling alone for path-sensitive builds or production validation.** Sharing enables release incremental compilation and remaps source paths. This can change optimization decisions, debug paths, diagnostics and absolute paths returned by `file!()`. Run ordinary release validation before distributing a binary.

If dependencies include generated Rust files under checkout-specific paths, you can also opt into `cargo skyforge share --remap-dependencies test --release --no-run`. This applies the same prefix list to otherwise unmapped compiler invocations, including build scripts and procedural macros. It can change the paths those programs observe. The first run uses a separate target directory and rebuilds dependencies. Existing Cargo flags and custom path maps are preserved.

### Reduce copies in new checkouts on Windows

For a trusted local NTFS store and x64 MSVC rustc 1.100.1, try these
experimental settings in the shells running your builds.

```powershell
$env:SKYFORGE_BORROW_METADATA = "thin"
$env:SKYFORGE_QUEUE_SEEDS = "1"
cargo skyforge share test --release --no-run
```

Eligible test builds link unchanged inputs from the baseline. Only
setup using the same donor queues. Each checkout keeps its own history
for later edits. This needs no compiler patch or project configuration.
The settings last for the current shell. Closing it restores the regular
sharing behavior in a new shell.

In a [three-checkout trial](docs/tuning.md#queuing-setup-for-a-shared-donor)
with warm dependencies, six jobs per checkout and dependency remapping,
this cut first-build writes by about 450 MiB across the three builds.
Median wall time fell from 11.43 to 10.27 seconds. The next private
edit took about six seconds with either setup. [Borrowing without
queuing](docs/tuning.md#keeping-unchanged-bitcode-without-copying-it)
can increase peak memory.

## Repeat tests in a session

For quick edit and test cycles, the experimental Rust 1.100.1 build can keep Cargo's validated workspace and compilation units around. It also keeps up to two eligible rustc processes ready per session. Cargo still checks freshness and runs each selected test executable in a new process.

Prepare once from this repository with Git, Python and rustup. This builds a patched copy of the matching Cargo and a driver that uses private rustc APIs. The regular installation above needs neither.

```sh
rustup toolchain install 1.100.1 --profile minimal --component rustc-dev
python tools/rustc.py --stable session-setup
```

In a trusted project already using that toolchain, use the executable path printed by setup. Fetch dependencies first if needed.

```powershell
cargo fetch --locked
& C:/path/to/skyforge/target/stable/release/skyforge.exe session test --frozen --release
```

Press **Enter** after each edit. Type **q** to stop. EOF, a failed run or ten idle seconds also end the session. Set `SKYFORGE_SESSION_IDLE` to change the timeout. Restart after changing the command, toolchain or environment. The first run uses a private target directory, so it may build from scratch. Use `--frozen` or `--offline --locked` to allow graph reuse. Unsupported configurations go through fresh Cargo resolution.

Locked, offline sessions can also [reuse registry libraries](docs/driver.md#reusing-registry-libraries) between checkouts. Skyforge uses your configured sccache or keeps eligible release libraries in your Cargo home. It checks source and dependency contents and gives each checkout private outputs. Local builds, build scripts and tests still run under Cargo's control.

**Sessions are for development.** They enable incremental compilation by default. Eligible Windows x64 MSVC harnesses can load a prelinked test runtime. Set `SKYFORGE_TEST_RUNTIME=0` for ordinary linkage or `SKYFORGE_RUSTC_WORKERS=0` to release compiler memory between edits. Use ordinary `cargo test --release` for final validation. See [how sessions work](docs/driver.md#cargo-test-sessions).

In [three-copy Windows tests](docs/benchmarks.md#final-paired-comparison), the default session used 10–36% less CPU on warm edits. The wave finished 33% sooner for itoa and 9% sooner for regex. Ripgrep took 11% longer. Sessions retain memory between requests. Use `SKYFORGE_NATIVE_SCHEDULE=0` to try unrestricted compilation in a session.

For ripgrep, [three link slots and four Cargo jobs per copy](docs/benchmarks.md#ripgrep-link-budget) finished warm edits 16% sooner than Cargo and used 1% more peak private memory. Limiting jobs slowed the first build. Starting with Cargo's default job count and reopening the session with `-j 4` ran all 115 tests without recompiling.

## Optional native scheduling on Rust 1.100.1

To use the experimental driver with regular Cargo, install the same Rust components and run `python tools/rustc.py --stable setup`. On Windows run `& ./tools/skyforge.ps1 -StableNative { cargo test --release }`. On Unix run `sh tools/skyforge.sh --stable-native cargo test --release`. These launchers explicitly select Rust 1.100.1. Run setup again after rebuilding the driver or replacing the toolchain.

This takes scheduling slots inside rustc. In a [three-copy itoa test](docs/benchmarks.md#stable-rust-on-windows-x64), this mode reduced peak job commit by 29% and increased wall time by 15% versus unrestricted Cargo.

See the [driver notes](docs/driver.md) for semantic checkpoints, function-level reuse and the [nightly experiments](docs/driver.md#nightly-setup). The separate [Windows standalone preview](docs/standalone.md) bundles a pinned nightly compiler.

## Choose which checkouts can share

**Git worktrees** are discovered automatically. Create them before the first shared build. Skyforge remembers the initial mapping for each checkout so adding a worktree does not invalidate existing warm histories. A new path absent from that mapping may need a new baseline. To reserve future paths, set `SKYFORGE_WORKTREES` to the same absolute path list in every shell before starting.

**Separate clones and plain directories** can share without Git. Set one environment variable in the parent shell. The sorted paths form the project key, so no registration or project file is needed. You can include future directories.

```powershell
$env:SKYFORGE_COPIES = 'D:\work\app;D:\work\copy-a;D:\work\copy-b'
cargo skyforge share test --release
```

```sh
export SKYFORGE_COPIES="$HOME/work/app:$HOME/work/copy-a:$HOME/work/copy-b"
cargo skyforge share test --release
```

Run inside a listed root. Use absolute, non-overlapping UTF-8 paths without equals signs. **Only group trusted copies of one project** on a local filesystem with reliable locking. Don't use absolute source references between copies. Skyforge does not authenticate local clients or sandbox build scripts.

## Tune contention

| Variable | Default | What it controls |
| --- | --- | --- |
| `SKYFORGE_JOBS` | Half the logical CPUs, rounded up | Total active compiler wrappers |
| `SKYFORGE_LINK_JOBS` | 2, or 2–5 for a [prepared Windows session](docs/driver.md#execution), capped at the total | Concurrent jobs building executable or test binaries |
| `SKYFORGE_IDLE_SECS` | 10 | Time before idle shutdown |
| `SKYFORGE_PORT` | 39627 | Loopback scheduling group |

The first successful build supplies the baseline automatically. Compiler state stays on disk after the coordinator exits. For frequent edits with longer pauses, set `SKYFORGE_IDLE_SECS=60` to keep the small scheduler available between commands.

The first build sets the limits until shutdown. Check `status` before comparing runs. Lower the job limits if memory is tight. These limits cover whole compiler invocations. LLVM threads, test processes, build-script subprocesses and system RAM remain outside the scheduler's control. If the coordinator cannot be reached, the wrapper warns and compiles locally.

The subcommand defaults Cargo's per-build job count to `SKYFORGE_JOBS`. An explicit `-j` or `CARGO_BUILD_JOBS` overrides that default. With a direct wrapper, Cargo retains its own job and target settings.

### Existing sccache installations

The subcommand checks `RUSTC_WRAPPER`, `CARGO_BUILD_RUSTC_WRAPPER` and simple Cargo settings such as

```toml
[build]
rustc-wrapper = "sccache"
```

Skyforge sends incremental jobs directly to rustc. Other compilations can use sccache. Cargo's incremental environment switches set to 1 are removed for the sccache child because sccache 0.18 rejects them. The rustc arguments still come from Cargo. No sccache installation is required.

In `skyforge session`, Cargo resolves the configured wrapper itself. A `rustc-wrapper` named `sccache` can cache registry dependencies while the session keeps eligible local compiler processes ready for edits. Run `python tools/rustc.py --stable session-setup` again after updating Skyforge.

Set `SKYFORGE_INNER_WRAPPER` explicitly for complex TOML, relative wrapper paths, command-line configuration or direct wrapper use. To opt into sharing with plain Cargo, also set `SKYFORGE_SHARE=1`, `CARGO_INCREMENTAL=1` and a dedicated checkout-local `CARGO_TARGET_DIR`. The `share` subcommand sets up `target/skyforge` for you.

## How reuse works

1. One cold producer compiles into a private directory. After success, Skyforge publishes the complete directory with an atomic rename. Queued builds wait without occupying compiler slots.
2. Each checkout forks the baseline once per compatible compilation unit. Skyforge hard-links native objects when possible and copies metadata and bitcode. Subsequent edits use that checkout's private history.
3. [rustc's incremental engine](https://github.com/rust-lang/rust/blob/1.85.0/compiler/rustc_incremental/src/persist/fs.rs) validates the candidate and manages subsequent sessions. Skyforge never substitutes another checkout's binary. Cargo still decides freshness, links changed executables and runs tests.

Publication needs no additional Skyforge file lock. Cargo and rustc retain their own locks. Build scripts, procedural macro targets and external packages keep their normal incremental locations.

If your project already supplies path remaps, Skyforge leaves them alone. A local target can still share when those flags exactly match the complete, ordered list Skyforge would supply. Other mappings keep their own history. [The dependency experiment](docs/tuning.md#why-dependency-paths-affect-reuse) shows how paths affect reuse and why Skyforge leaves dependency paths unchanged by default.

### Inspect and reset

`stats` prints the store path. Git uses `<git-common-dir>/skyforge/v3`. Plain copies use `<Cargo home>/skyforge/v3/copies-…`. Working directories are excluded. `unique_bytes` counts hard-linked files once. `baseline_links` counts native objects in the latest private sessions still linked to baseline files. Neither counter measures CPU time.

Set `SKYFORGE_TRACE=1` to see candidate selection and timing. Cargo can replay old diagnostics. A candidate does not establish that rustc loaded or reused it.

There is no global disk quota yet. Rustc collects old sessions within each history. Stale histories and interrupted staging directories can accumulate. After stopping all builds using a store, remove only the directory shown by `stats` to reset it. `cargo clean` leaves the shared store intact. Version 2 stores are ignored.

## Benchmarks and development

```sh
cargo test --locked
cargo skyforge benchmark
python tools/benchmark.py --quick
```

The Python runner pins the compiler and public projects, records raw measurements and checks each edited program. See the [reproduction guide](docs/oss.md) and [benchmark report](docs/benchmarks.md) for cold starts, warm edits, CPU measurements and regressions.

### Concurrent warm builds

The [worktree benchmark](docs/scaling.md) starts 3, 5 or 10 warm builds
of Cargo's own codebase together. It times `cargo test --release --no-run`
through the last link, then checks the test programs separately.

These are median seconds for ten worktrees over six edits on Windows 11.
Each row has its own unrestricted Cargo and sccache controls.

| Change | Skyforge configuration | Cargo | sccache | Skyforge |
| --- | --- | ---: | ---: | ---: |
| One function | [Prepared session](docs/scaling.md#updated-measurements) | 15.77 | 15.78 | 13.20 |
| One function | [Retained objects and checkpoint rotation](docs/scaling.md#keeping-checkpoint-files-in-place-on-function-edits) | 12.11 | 12.20 | 6.74 |
| Add or remove a module | [Stable codegen groups and linker filenames](docs/scaling.md#stable-linker-filenames-on-module-edits) | 39.31 | 39.28 | 8.60 |

Only the first row uses the regular prepared session. Two stalls made
its six-wave total slower than Cargo. To try either of the other rows,
[build the Windows development compiler](docs/driver.md#trying-development-links-on-windows).
**Incremental MSVC linking is for development.**
It changes linker optimizations and roughly triples the test executable's size.

On function edits Skyforge used **36% less CPU** than Cargo. Median
peak private resident memory fell from 6.68 to 5.26 GiB. Opening the ten
sessions and building the first change took 14.22 s versus 13.39 s for
Cargo. The sessions kept about 446 MiB committed between commands.
On module edits the separate experiment cut CPU time by 88% and
median peak private resident memory fell from 7.23 to 5.44 GiB.

Across the six function edits the native adapter copied zero object
bytes. It still hashed 838 MiB, and the compiler spent most of its
CPU time on expansion and analysis. The [full comparison](docs/scaling.md#keeping-checkpoint-files-in-place-on-function-edits)
includes the cost of saving the next checkpoint and a long pause
during one Cargo build.

In a [follow-up on module edits](docs/tuning.md#keeping-the-first-cached-object-in-place),
keeping the first cached object in place cut private object copies
from 90 to 30 across six ten-worktree builds. That saved 86.5% of
the copied bytes. It had little effect on total CPU or elapsed time.

After [setting up the benchmark](docs/scaling.md#reproduce), run
`python tools/bench_warm.py cargo --root target/sf-scale`.
