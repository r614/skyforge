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
| See active builds, waits and limits | `cargo skyforge status` |
| Inspect the on-disk store | `cargo skyforge stats` |

`skyforge test` skips the outer Cargo subcommand lookup. Both forms leave dependency resolution, lockfiles, freshness checks and test selection with the project's Cargo. A Rust upgrade needs no Skyforge driver update for these commands. `skyforge enable` opens a scheduled child shell. Type `exit` to leave.

Use the same command in each checkout. Scheduling works in any Cargo project. The local coordinator starts on demand and exits after ten idle seconds. You can also schedule ordinary Cargo commands by setting `RUSTC_WRAPPER=cargo-skyforge`.

**Use scheduling alone for path-sensitive builds or production validation.** Sharing enables release incremental compilation and remaps source paths. This can change optimization decisions, debug paths, diagnostics and absolute paths returned by `file!()`. Run ordinary release validation before distributing a binary.

## Optional native scheduling on Rust 1.100.1

The experimental driver takes compiler and link slots inside rustc, saving one wrapper process per compilation. Use this only when you explicitly want Rust 1.100.1. The developer build requires `rustc-dev` and scopes `RUSTC_BOOTSTRAP` to the driver crate for private compiler APIs. The regular installation needs neither.

```sh
rustup toolchain install 1.100.1 --profile minimal --component rustc-dev
python tools/rustc.py --stable setup
```

On Windows run `& ./tools/skyforge.ps1 -StableNative { cargo test --release }`. The Unix launcher is `sh tools/skyforge.sh --stable-native cargo test --release`. Run setup again after rebuilding the driver or replacing the toolchain. These launchers explicitly set Cargo and rustc for the command. Keep the standard installation for projects with different toolchains or custom compilers.

On three concurrent warm itoa edits, native scheduling reduced peak job commit by 29% and increased wall time by 15% versus unrestricted Cargo. See [measurements and reproduction](docs/benchmarks.md#stable-rust-on-windows-x64).

## Experimental nightly toolchain

The separate [Windows standalone preview](docs/standalone.md) bundles a patched nightly Cargo and compiler. Its `skyforge enable` shell uses that pinned toolchain. Keep this installer separate from the regular installation.

For the compiler experiment, install the pinned toolchain once. Run the Python launcher from your project using its path in this repository.

```sh
rustup toolchain install nightly-2026-09-28 --profile minimal --component rustc-dev,llvm-tools-preview
python tools/rustc.py share test --release
python tools/rustc.py checkpoint
python tools/rustc.py oss itoa regex ripgrep
```

For repeated commands, run `python tools/rustc.py setup` once from Skyforge. It builds and checks the pinned binaries, then prints the launcher path. Use that path from your project. Rerun setup after changing Skyforge or replacing the toolchain.

```powershell
& C:\path\to\skyforge\tools\skyforge.ps1 { cargo test --release }
& C:\path\to\skyforge\tools\skyforge.ps1 -ScheduledArgs @('share', 'test', '--release')
```

```sh
sh /path/to/skyforge/tools/skyforge.sh cargo test --release
sh /path/to/skyforge/tools/skyforge.sh share test --release
```

The prepared launcher runs the installed binaries without rebuilding them or leaving Python resident. Cargo still checks freshness and runs tests. Plain `cargo test` inside the block uses the driver directly. The scheduled form calls the prepared wrapper directly, saving the outer Cargo subcommand lookup. The wrapper still runs Cargo for the build and tests.

This uses nightly rustc for the entire command. It lets parsing, analysis and code generation overlap across builds while limiting the actual link phase. More compilers can run simultaneously, increasing CPU or memory contention. Set `SKYFORGE_BACKEND_JOBS=1` to limit each compiler's code generation parallelism. The stable installation and ordinary builds are unchanged.

The driver also saves the dependency graph and query results on disk. When a local incremental directory is missing it can recover semantic state without keeping a compiler in memory. An existing warm history takes priority. Use `python tools/rustc.py cargo test` to run the driver without Skyforge scheduling. Set `CARGO_INCREMENTAL=1` for direct release builds if you want checkpoints.

The pinned LLVM driver can also isolate edited functions and request incremental MSVC links. Both experiments are off by default. The linker experiment changes release optimizations and is for development only. Its normal opt-in keeps test harnesses on the stock linker settings to reduce launch latency. Run `python tools/rustc.py codegen` for a focused check.

See the [driver notes](docs/driver.md) for compatibility limits and the [measurements](docs/benchmarks.md) for unrestricted warm Cargo comparisons.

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
| `SKYFORGE_LINK_JOBS` | 2, capped at the total | Concurrent jobs building executable or test binaries |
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

Set `SKYFORGE_INNER_WRAPPER` explicitly for complex TOML, relative wrapper paths, command-line configuration or direct wrapper use. To opt into sharing with plain Cargo, also set `SKYFORGE_SHARE=1`, `CARGO_INCREMENTAL=1` and a dedicated checkout-local `CARGO_TARGET_DIR`. The `share` subcommand sets up `target/skyforge` for you.

## How reuse works

1. One cold producer compiles into a private directory. After success, Skyforge publishes the complete directory with an atomic rename. Queued builds wait without occupying compiler slots.
2. Each checkout forks the baseline once per compatible compilation unit. Skyforge hard-links native objects when possible and copies metadata and bitcode. Subsequent edits use that checkout's private history.
3. [rustc's incremental engine](https://github.com/rust-lang/rust/blob/1.85.0/compiler/rustc_incremental/src/persist/fs.rs) validates the candidate and manages subsequent sessions. Skyforge never substitutes another checkout's binary. Cargo still decides freshness, links changed executables and runs tests.

Publication needs no additional Skyforge file lock. Cargo and rustc retain their own locks. Build scripts, procedural macro targets, external packages and invocations with existing path remaps keep their normal incremental locations.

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
