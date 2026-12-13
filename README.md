# Skyforge

Run concurrent Cargo builds in separate worktrees under one machine-wide compiler budget. Skyforge starts on the first compilation and exits after ten idle seconds. No service installation, project dependency, or toolchain fork.

## Try it

Install once with Rust 1.85 or newer and Git access to this repo.

```sh
cargo install --git https://github.com/r614/skyforge.git --locked cargo-skyforge
```

In each worktree, put `skyforge` after `cargo`. Everything after it goes to Cargo.

```sh
cargo skyforge test --release
cargo skyforge check --workspace
cargo skyforge status
```

Ordinary Cargo commands remain unchanged. For a session where agents already run `cargo test`, opt in once in the parent shell **instead** of changing commands.

```sh
export RUSTC_WRAPPER=cargo-skyforge
cargo test --release
```

Or set this in the project's `.cargo/config.toml` for all its Cargo builds, including IDE checks. Anyone using that config needs the binary on PATH.

```toml
[build]
rustc-wrapper = "cargo-skyforge"
```

Remove the environment variable or config entry to opt out. Use one wrapper setup at a time. Keep a separate Cargo target directory per worktree. Skyforge leaves target paths alone.

## Already using sccache?

Keep `RUSTC_WRAPPER=sccache` and run `cargo skyforge test --release`. Skyforge chains the wrapper supplied by the environment. When configuring Skyforge itself as the wrapper, set `SKYFORGE_INNER_WRAPPER=sccache` explicitly. The subcommand cannot recover a previous wrapper set only in Cargo's config files.

PowerShell example for several agents started from the same shell:

```powershell
$env:RUSTC_WRAPPER = "cargo-skyforge"
$env:SKYFORGE_INNER_WRAPPER = "sccache"
$env:SKYFORGE_JOBS = "6"
$env:SKYFORGE_LINK_JOBS = "1"
cargo test --release
```

Omit the inner wrapper if sccache isn't installed. Skyforge doesn't manage sccache's own server lifetime.

Skyforge holds back simultaneous non-incremental library dependencies with the same scheduling key when sccache is in use. Each job still goes through sccache, which checks its own inputs. A match can turn a second cold compilation into a cache hit. A false match only delays a job. Without sccache, Skyforge schedules jobs but provides no artifact cache.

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
3. The wrapper runs the real compiler locally with the original arguments and standard streams. A live TCP connection holds its slot. Disconnecting releases it, including when a queued wrapper is cancelled.
4. The coordinator sleeps between events and exits after the last slot is released and the idle interval expires.

The protocol carries numeric scheduling hints and aggregate status. No command execution service, file transfer, or source upload. It assumes a trusted local machine. Other local users can occupy slots or interfere with the port. Use a separate port per scheduling group. A failed connection or handshake prints a warning and falls back to an ordinary compilation.

## Limits of v0.1

- This schedules rustc invocations. It does not limit LLVM's internal threads, subprocesses of build scripts, test execution, or RAM directly. The link budget covers whole eligible compiler invocations, not just the linker phase.
- A killed wrapper releases its slot even if an orphaned compiler survives. A coordinator restart loses live slot counts.
- No shared writable target tree, rustc query cache, MIR verification, or reuse of linked test binaries. A single build can get slower. Measure elapsed time for **all** worktrees and peak memory before tuning.
- The coordinator has no durable state. Its counters reset on restart. `waits` counts submissions arriving at a limit or with an occupied cache key, not cache hits.

## Development

```sh
cargo test --locked
cargo install --path . --locked
```

The integration tests use temporary projects, local ports, and offline Cargo. No registry dependencies.
