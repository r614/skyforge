# Skyforge

Share incremental Rust compilation across Git worktrees. Each agent keeps its own binaries, Cargo fingerprints, build-script outputs, and target lock. The shared coordinator starts on demand and exits after ten idle seconds.

## Quick start

Install once with Rust 1.85+ and Git access to this repository.

```sh
cargo install --git https://github.com/r614/skyforge.git --locked cargo-skyforge
```

Create the Git worktrees first, then run the same command in each checkout. A cold cohort can start together.

```sh
cargo skyforge share test --release
cargo skyforge stats
cargo skyforge status
```

`share` supports build, check, test, run, bench and rustc. It enables Cargo incremental compilation even in release mode. It reserves `<worktree>/target/skyforge` for Cargo outputs and overrides the target and build directory environment settings. If your repository overrides these via higher-priority flags, keep them worktree-local. Use a normal release build for distribution and final performance measurements. Incremental codegen changes optimization tradeoffs.

### Agents that already run plain Cargo

Set these in the parent shell before launching agents. This direct-wrapper mode leaves job counts, target layout and incremental mode up to Cargo, so set them explicitly. Relative target paths resolve from the current directory. Use the same workspace-relative invocation directory in each worktree.

```powershell
$env:RUSTC_WRAPPER = "cargo-skyforge"
$env:SKYFORGE_SHARE = "1"
$env:CARGO_INCREMENTAL = "1"
$env:CARGO_TARGET_DIR = "target/skyforge"
$env:SKYFORGE_JOBS = "6"
$env:SKYFORGE_LINK_JOBS = "2"
# If you already have sccache installed
$env:SKYFORGE_INNER_WRAPPER = "sccache"
cargo test --release
```

For POSIX shells:

```sh
export RUSTC_WRAPPER=cargo-skyforge SKYFORGE_SHARE=1 CARGO_INCREMENTAL=1
export CARGO_TARGET_DIR=target/skyforge
cargo test --release
```

For one command, `cargo skyforge share test --release` handles setup without shell changes. If you already use `RUSTC_WRAPPER=sccache`, the subcommand preserves that environment wrapper for eligible dependencies. Configure `SKYFORGE_INNER_WRAPPER` explicitly for wrappers previously configured via Cargo config only. Skyforge routes shared incremental invocations directly to rustc instead of sccache. It doesn't manage sccache's own lifetime.

### A stable set of agent paths

rustc fingerprints its complete path mapping. Skyforge discovers the sorted set of Git worktrees and maps all those roots to `/skyforge/src`. Adding or removing a root can invalidate a warm history. Reuse checkout locations, or reserve future locations **before the first build**. Set the same absolute path list in every process. Separate paths using the platform PATH separator.

```powershell
$env:SKYFORGE_WORKTREES = 'D:\work\agent1;D:\work\agent2;D:\work\agent3'
```

This reserves names only. It doesn't create worktrees. Avoid overlapping projects, absolute source references to sibling worktrees, non-UTF-8 paths, and paths containing equals signs. Very large lists can hit OS argument limits. A remapped path can be observable in diagnostics, debug information and source-location macros. Keep sharing opt-in for path-sensitive builds. Never share state between untrusted checkouts or over filesystems without reliable locking.

## What gets shared

1. Skyforge selects an incremental history under the Git common directory's `skyforge/v2` folder. The key covers the package's relative path, compiler identity hints, target, crate kind, Cargo metadata and codegen settings. It deliberately excludes the Git revision and function bodies.
2. On an empty history, the coordinator admits a first producer. Other jobs for that history queue without consuming compiler slots. Once the producer finishes, waiting compilers may proceed concurrently. A failed producer leaves them free to build cold.
3. Each compiler gets its own session inside the shared history via `-C incremental`. **rustc** validates inputs, tracks query dependencies, reuses codegen units, and decides when to rebuild. Its [session protocol](https://github.com/rust-lang/rust/blob/1.85.0/compiler/rustc_incremental/src/persist/fs.rs) hard-links or copies prior work into private staging directories and publishes finalized sessions. Skyforge never edits the compiler's serialized data or substitutes one agent's binary for another.
4. Cargo still links each changed executable and runs each test. Cargo freshness can skip work it already completed locally. The coordinator carries only numeric scheduling hints. Killing it does not destroy the on-disk cache.

Only eligible in-tree incremental packages are redirected. Build-script executables, proc-macro targets, dependencies outside the checkout, and preexisting source remaps keep their normal incremental paths. Local consumers of generated outputs can still share state. A matching history is a candidate, not a guarantee that rustc reused any given object. Highly divergent edits can displace one another. There is no custom compiler fork or independently addressable function cache.

## Inspection and cleanup

- `cargo skyforge stats` scans the repository store without launching the coordinator. Counts include finalized session contents and logical file lengths, which can double-count hard links. Working sessions are excluded.
- `cargo skyforge status` shows current concurrency limits, grants, waits and peak occupancy. The counters disappear when the coordinator exits.
- Set `SKYFORGE_TRACE=1` for the selected history and whether a seed was present at admission. Cargo can replay diagnostics for a fresh crate. Use fresh private targets when comparing runs.
- rustc collects old sessions within a history. Separate target, feature and profile histories can accumulate. There is no global disk quota. Once all builds are stopped, the exact store directory printed by `stats` can be removed to reset sharing. Ordinary `cargo clean` does not purge this shared store.

## Scheduling only

```sh
cargo skyforge test --release
cargo skyforge check --workspace
```

With SKYFORGE_SHARE unset, these commands only coordinate builds. For ordinary Cargo commands set `RUSTC_WRAPPER=cargo-skyforge` alone or configure `[build]` with `rustc-wrapper = "cargo-skyforge"` in Cargo config. All participants need the executable on PATH.

When using sccache, matching non-incremental library dependencies queue behind a potential first cache fill. The cache independently validates each request. A false match can delay a job but never authorizes artifact substitution.

## Tuning

| Variable | Default | Scope |
|---|---|---|
| SKYFORGE_JOBS | Half of available logical parallelism, rounded up | Active compiler wrappers, 1–256 |
| SKYFORGE_LINK_JOBS | 2, capped by the overall limit | Subset emitting linked test binaries and ordinary executables |
| SKYFORGE_IDLE_SECS | 10 | Idle shutdown, 1–3600 seconds |
| SKYFORGE_PORT | 39627 | Loopback port, 1–65535 |
| SKYFORGE_INNER_WRAPPER | Unset | Optional compiler wrapper executable |

The first client to start a coordinator sets the limits for that port until shutdown. Use the same settings in all worktrees. Check the effective settings with `cargo skyforge status`. Status neither starts the coordinator nor keeps it alive.

The subcommand also defaults Cargo's per-build job count to SKYFORGE_JOBS unless CARGO_BUILD_JOBS is set. An explicit Cargo `-j` wins for that build. Direct wrapper mode leaves Cargo's own job count alone.

## How it works

1. A rustc wrapper asks a loopback coordinator for a slot. Cargo probes pass through immediately.
2. The coordinator favors the build with the fewest running jobs, breaking ties by arrival time. Unrelated requests can pass a blocked dependency.
3. The wrapper runs the real compiler locally with the selected incremental flags and original standard streams. A live TCP connection holds its slot. Disconnecting releases it, including when a queued wrapper is cancelled.
4. The coordinator sleeps between events and exits after the last slot is released and the idle interval expires.

The protocol carries numeric scheduling hints and aggregate status. No command execution service, file transfer, or source upload. It assumes a trusted local machine. Other local users can occupy slots or interfere with the port. Use a separate port per scheduling group. A failed connection or handshake prints a warning and falls back to an ordinary compilation.

## Scheduling limits

- This schedules rustc invocations. It does not limit LLVM's internal threads, subprocesses of build scripts, test execution, or RAM directly. The link budget covers whole eligible compiler invocations, not just the linker phase.
- A killed wrapper releases its slot even if an orphaned compiler survives. A coordinator restart loses live slot counts.
- The coordinator has no durable state. Its counters reset on restart. `waits` counts submissions arriving at a limit or with an occupied cache key, not cache hits.

## Development

```sh
cargo test --locked
cargo install --path . --locked
```

The integration tests use temporary projects, local ports, and offline Cargo. No registry dependencies.

## Measure the change

```sh
cargo test --locked --test share -- --ignored --nocapture
```

The benchmark creates a temporary Git repo with 48 generated modules and 1,536 arithmetic functions. Each of three sibling worktrees changes a function and checks its own expected value. Both modes use incremental release compilation, 64 codegen units, the same scheduler limits, and fresh worktree targets for each wave. Shared mode has one prebuilt baseline and retains its history. The measured time covers the entire concurrent wave, including tests.

One Linux run on Rust 1.85.1 produced these wall times in seconds.

| Mode | First | Second | Third | Median |
|---|---:|---:|---:|---:|
| Independent targets | 2.283 | 2.386 | 2.222 | 2.283 |
| Shared history | 1.443 | 1.010 | 1.046 | 1.046 |

The initial shared baseline cost 1.905 seconds separately. The 2.18× ratio compares warm shared history against cold independent builds. It does not imply faster single builds, faster cold starts, or the same gains in another project. Compare against your own warm per-worktree caches as well.
