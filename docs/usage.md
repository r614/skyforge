# Skyforge usage guide

[Back to Skyforge](../README.md)

Skyforge is a shared compilation engine for Rust. Use the scheduler to
limit contention across projects, `share` to reuse incremental state across
compatible checkouts, or a session to repeat a command after each edit.

## Use your existing Rust toolchain

Install both commands from this checkout with Rust 1.85 or newer.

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

## Inspect a build

Run `skyforge explain` for the local component and scheduler status.
`skyforge explain share test --no-run` measures one build. It reports wall
time, completed compiler wrappers, scheduling failures, prepared driver
selections and shared history requests. Admission and child durations are
summed across overlapping jobs. Direct child CPU is available on Windows.
These counters cannot establish how much work rustc reused.

## Reuse a prepared session across commands

With the [prepared 0.0.2 component](#repeat-tests-in-a-session) and a
matching Rust 1.100.1 toolchain, repeat a test command in a
trusted local project. No session flag or project changes are required.

```sh
skyforge test --release
# Edit the source, then invoke the same command from the same directory.
skyforge test --release
```

Both `skyforge` and `cargo skyforge` can resume Cargo and up to two eligible
compiler workers. Sessions enable incremental compilation by default and
use a private target directory. The first build can therefore be cold.
Use `SKYFORGE_PERSIST=0` to keep the ordinary one-shot behavior. The
standard installation without the component and plain `RUSTC_WRAPPER`
invocations keep their existing behavior.

* Eligible commands start with `test` and can use `--no-run`, `--no-fail-fast`,
  `--release`, `--lib`, `--tests`, `--test NAME`, `--bin NAME`,
  `-p NAME`, `--package NAME`, `--workspace`, `--locked`,
  `--offline` and `--frozen`. Other flags, compiler overrides and unfamiliar
  Cargo configuration defer to ordinary Cargo. Simple `build.jobs` and
  `build.rustc-wrapper` (sccache) settings are supported. Use `SKYFORGE_PERSIST=1` for explicit session selection.
* Use `skyforge share test --release` in [trusted checkouts](#choose-which-checkouts-can-share)
  to combine persistence with shared incremental history. The same applies
  to `SKYFORGE_SHARE=1`. Each checkout starts from a compatible snapshot
  when one exists and keeps its own history for later edits. Only the
  compiler can decide what remains valid. Cargo outputs and test binaries
  stay private. Absolute paths under the checkout may appear as
  `/skyforge/src` in diagnostics and `file!()` as in other shared builds.
  Explicit dependency remapping and the separate query-only experiment
  do not select the combined path.
* Cargo selects, orders and reports the tests as usual. Each test binary and
  rustdoc command starts in the requesting terminal with its current standard
  streams. Skyforge never caches test results. Add `--no-run` to skip execution.
  Build scripts run in the detached build process. Use `SKYFORGE_PERSIST=0`
  if the build itself needs the terminal.
* Cargo checks freshness on every request. A validated frozen graph or a
  graph with only local path dependencies can stay resident. Other
  commands let Cargo resolve dependencies again and can keep compatible
  compiler workers. Skyforge never adds lock or offline flags.
  Without a wrapper, the prepared compiler can [reuse registry libraries](driver.md#reusing-registry-libraries)
  after a fresh resolution. Cargo decides which units need building on
  every request. A lockfile rewrite bypasses this cache for that build.
* Arguments, environment, directory and toolchain must match. Diagnostics
  and status are returned after compilation, using a per-user directory
  for buffered output. A host exits after ten idle seconds, a failed
  build or 32 cycles. The [session budget](driver.md#worker-memory)
  adapts to available memory on Windows and Linux. With three or more
  active sessions, idle compilers can exit after two seconds while Cargo
  stays warm. A busy session or a full budget triggers a one-shot build.
  Set `SKYFORGE_SESSION_LIMIT=2` to cap retention at the old limit.
  Simultaneous starts can briefly exceed the budget.
  A dead host's idle ticket is ignored. If a host dies during handoff,
  Skyforge retries only when it can withdraw the unaccepted ticket.
  Once the host has claimed it, a lost response is reported as an error
  to avoid running build scripts or tests twice. See the
  [interruption checks](results/rc2/restart.md#session-interruption).
* Optional `SKYFORGE_FRONTEND=1` selects a project checkpoint store using Git or
  `SKYFORGE_COPIES`. To select an absolute trusted location directly, set
  `SKYFORGE_FRONTEND_DIR` instead. New incremental tests, primary libraries
  and binaries can start with rustc's saved dependency graph and query cache. Cargo uses
  a dedicated `frontend-v1` target namespace. This remaps the working directory
  to `/skyforge/src`, including absolute `file!()` paths. Custom mappings
  opt out. Existing private histories take precedence. No object files are
  imported by this mode. The checkpoint store is outside the snapshot quota.

Use `SKYFORGE_TRACE=1` to inspect checkpoint restores, query provider
executions and session selection. `SKYFORGE_SESSION_TRACE=1` reports graph
and worker reuse. Use the project's regular Cargo release build for final validation.

### Close idle sessions

```sh
skyforge session shutdown
```

This closes idle prepared sessions across **all projects in your user
profile** and waits for their compiler workers to exit. It reports how
many sessions were busy. A build that wins the race for an idle session
gets to finish. Close other builds first if you need all hosts gone.

The next test starts a fresh Cargo session. Incremental files, saved
link histories and project outputs stay on disk. The scheduling
coordinator still expires on its own. See the [shutdown checks](results/rc2/sessions.md#closing-idle-sessions).

### Reset a session

Run `skyforge session reset` after stopping builds if you want to
start over with fresh session state. It closes idle sessions **across
all projects in your user profile**. If it finds a busy session it
reports an error and leaves saved link records alone. A new invocation
can start a session during either command.

On Windows this also clears the saved records for the optional MSVC
incremental linker. The next edit may need a full link. Executables,
link databases and rustc histories stay on disk. Other platforms have
no saved MSVC records. See the [reset checks](results/rc2/sessions.md#resetting-saved-links).

To reset the build outputs for one checkout, stop its builds and run
`cargo clean` there. Cargo removes that project's target files. Any shared
target directory is also affected. A [live session rechecks ownership](results/rc2/sessions.md#cleaning-or-copying-a-target)
before using a recreated target. Shared histories outside the target
directory survive a clean.

## Try Cranelift for development

With a compatible nightly toolchain and its `rustc-codegen-cranelift`
component selected, `skyforge dev test`, `skyforge dev build` and
`skyforge dev run` request Cranelift via Cargo's unstable profile support.
These commands use development profiles and reject release and custom
profiles. Validate the final result with the project's normal release toolchain.

## Repeat tests in a session

Starting with the 0.0.2 registry package, `skyforge compiler install`
fetches the exact Git revision recorded by Cargo at publication and builds
the component locally. This explicit command requires Git, Python 3.11+,
the pinned Rust toolchain below and the [session build prerequisites](linux.md).
It limits Cargo to one job. Allow space for a full Cargo and compiler build.
The revision must already be on GitHub. For local development or an offline
install, use the prepared-directory form below.

Set `SKYFORGE_REPEAT=1` to enter a session automatically from an interactive
`skyforge test --frozen` with a compatible installation. The supported
additional flags are `--lib`, `--workspace`, `--release` and `--no-run`.
Pipes, redirected output and other arguments keep the single-run behavior.
There is no background session after the foreground process exits.

For quick edit and test cycles, the experimental Rust 1.100.1 build can keep Cargo's validated workspace and compilation units around. It also keeps up to two eligible rustc processes ready per session. Cargo still checks freshness and runs each selected test executable in a new process.

Prepare once from this repository with Git, Python and rustup. This builds a patched copy of the matching Cargo and a driver that uses private rustc APIs. The regular installation above needs neither.

```sh
rustup toolchain install 1.100.1 --profile minimal --component rustc-dev
python tools/rustc.py --stable session-setup
```

On x86-64 GNU/Linux and Windows MSVC this also prepares the [automatic partitioning driver](linux-codegen.md#try-it).
With the matching 0.0.2 CLI, run `skyforge compiler install <directory>`
using the directory containing the printed launcher. Python checks SHA-256
digests and the local toolchain identity before installing a versioned
component beside the CLI. Use only your own trusted build. The manifest
cannot authenticate an external publisher. No downloads occur during builds.

For eligible native incremental tests, libraries and binaries built with
`share` from the checkout root, this driver uses rustc's working-directory
mapping to seed a later checkout without reserving paths. The producer
keeps its own history. Successful builds can refresh the baseline every
24 hours and keep the previous generation. With two candidates, a new
checkout compares a sample of line hashes from the first 64 KiB of the
crate entry file. Missing samples and ties favor the newest generation.
Rustc still validates the selected history. Explicit remaps and dependency remapping use the
original path lists. Prepared executable builds schedule the actual link
phase separately unless `SKYFORGE_PHASE_LINK=0`.
Skyforge checks the compiler and arguments Cargo actually supplies. It leaves
explicit backend choices alone. Set `SKYFORGE_TRACE=1` to see when the driver
is selected or `SKYFORGE_CGU_GROUPS=off` to disable automatic grouping.
Use the printed launcher with `test` for ordinary Cargo toolchain selection.
The explicit `session test` command needs the matching Cargo and rustc versions.

In a trusted project using Rust 1.100.1, replace `/path/to/skyforge` below
with the full executable path printed by setup. On x86-64 GNU/Linux it ends
in `target/experiment/release/skyforge`. On x86-64 Windows MSVC it ends in
`target/partition/release/skyforge.exe`.

```sh
cargo fetch --locked
/path/to/skyforge session test --frozen --release
```

Press **Enter** after each edit. Type **q** to stop. EOF, a failed run or ten idle seconds also end the session. Set `SKYFORGE_SESSION_IDLE` to change the timeout. Restart after changing the command, toolchain or environment. The first run uses a private target directory, so it may build from scratch. Use `--frozen` or `--offline --locked` to allow graph reuse. Unsupported configurations go through fresh Cargo resolution.

Locked, offline sessions can also [reuse registry libraries](driver.md#reusing-registry-libraries) between checkouts. Skyforge uses your configured sccache or keeps eligible libraries in your Cargo home. It checks source and dependency contents and gives each checkout private outputs. Local builds, build scripts and tests still run under Cargo's control.

**Sessions are for development.** They enable incremental compilation by default.
Set `SKYFORGE_RUSTC_WORKERS=0` to keep Cargo warm while releasing compiler
memory after each invocation. On glibc Linux a single-job build keeps
at most one test worker. So does a two-job build on a two-CPU allocation.
The [memory policy](driver.md#worker-memory)
also releases free pages and retires workers when headroom shrinks.
Compare [Linux](results/rc2/linux-memory.md) and
[Windows measurements](results/rc2/compiler.md#two-concurrent-warm-builds). The [MSVC development linker](driver.md#trying-development-links-on-windows)
and [Linux test runtime](driver.md#reusable-test-runtime-on-linux) are optional.
Use ordinary `cargo test --release` for final validation.

See [how sessions work](driver.md#cargo-test-sessions), the
[session benchmarks](linux.md), and the [experimental codegen setup](linux-codegen.md#try-it).

## Optional native scheduling on Rust 1.100.1

To schedule compilation and linking separately with regular Cargo, run
this command from the Skyforge checkout with the components above installed.

```sh
python tools/rustc.py --stable native test --release
```

The launcher selects Rust 1.100.1. See the [driver notes](driver.md) for
details on native scheduling, semantic checkpoints and function-level reuse.

## Choose which checkouts can share

These settings apply to `share`. Unrelated projects already share scheduling
capacity without sharing their incremental histories.

Skyforge hard-links native objects where possible. The
[pinned driver](driver.md#shared-incremental-sessions) can also link
finalized bitcode, dependency graphs and query caches. Mutable incremental
files need separate inodes. On x86-64 and Arm64 Linux the first fork tries
a filesystem copy-on-write clone and falls back to private copies if the
filesystem lacks support. A warm checkout keeps using its own history.

**Git worktrees** are discovered automatically. Create them before the first shared build. Skyforge remembers the initial mapping for each checkout so adding a worktree does not invalidate existing warm histories. A new path absent from that mapping may need a new baseline. To reserve future paths, set `SKYFORGE_WORKTREES` to the same absolute path list in every shell before starting.

**Separate clones and plain directories** can share without Git. Set `SKYFORGE_COPIES` in the parent shell using your platform’s PATH separator. The sorted paths form the project key, so no registration or project file is needed. You can include future directories.

```sh
export SKYFORGE_COPIES="$HOME/work/app:$HOME/work/copy-a:$HOME/work/copy-b"
cargo skyforge share test --release
```

Run inside a listed root. Use absolute, non-overlapping UTF-8 paths without equals signs. **Only group trusted copies of one project** on a local filesystem with reliable locking. Don't use absolute source references between copies. Skyforge does not authenticate local clients or sandbox build scripts.

## Tune contention

All builds connected to the same local coordinator share one budget,
regardless of repository, directory or Cargo workspace. On a machine with
24 available logical CPUs, three projects using the default wrapper share
12 compiler slots in total. The wrapper normally allows two link-heavy jobs. On x64 Windows MSVC it allows three if the broker starts with at least 16 available logical CPUs and 16 GiB of available physical memory. Set `SKYFORGE_LINK_JOBS=2` for lower peak memory.
When several builds are waiting, Skyforge favors the build with fewer
running jobs.

Run `cargo skyforge status` from any project to see the coordinator’s
limits, active jobs and queue. To set a smaller budget, start the first
build with these settings after the previous coordinator exits.

```sh
SKYFORGE_JOBS=8 SKYFORGE_LINK_JOBS=2 cargo skyforge test --release
```

Other builds using the same port join that budget automatically. Different
ports create independent budgets. Plain Cargo builds participate only if
they use Skyforge, for example through `RUSTC_WRAPPER=cargo-skyforge`.

| Variable | Default | What it controls |
| --- | --- | --- |
| `SKYFORGE_JOBS` | Half the logical CPUs, rounded up | Total active compiler wrappers |
| `SKYFORGE_LINK_JOBS` | 2 or 3 for the wrapper, [session defaults vary](driver.md#execution) | Concurrent jobs building executable or test binaries |
| `SKYFORGE_IDLE_SECS` | 10 | Time before idle shutdown |
| `SKYFORGE_PORT` | 39627 | Loopback scheduling group |
| `SKYFORGE_ADAPTIVE` | Off | Set to `1` to reduce admission under pressure on Windows or Linux |

Shared compiler state stays on disk after the coordinator exits. For frequent edits with longer pauses, set `SKYFORGE_IDLE_SECS=60` to keep the small scheduler available between commands.

The first build sets the limits until shutdown. Check `status` before comparing runs. Lower the job limits if memory is tight. These limits cover whole compiler invocations. LLVM threads, test processes, build-script subprocesses and system RAM remain outside the scheduler's control. If the coordinator cannot be reached, the wrapper warns and compiles locally.

Cargo controls per-build parallelism, including `build.jobs`. Skyforge applies
its global budget separately. With unsupported wrapper settings or ambiguous
configuration the subcommand warns and runs ordinary Cargo without sharing
or scheduling. Set `SKYFORGE_STRICT=1` to fail on broker admission errors.
`dropped_clients` counts connections refused by an overloaded broker.

### Adaptive scheduling

Start the coordinator with `SKYFORGE_ADAPTIVE=1` to try host-wide feedback.
The coordinator samples CPU and available physical memory every half second
while jobs run. The job settings remain upper bounds. Existing compilers
finish normally. Only admission of new work changes.

On Linux the broker also checks its cgroup v2 memory limits on standard
mounts. On Windows, add `SKYFORGE_COSTS=1` to charge extra slots for
expensive crates based on the last observed direct compiler CPU and peak
working set. The broker retains at most 256 entries until shutdown.

* Two consecutive samples at 95% CPU or above reduce capacity by one slot,
  down to half the configured limit.
* Below 10% available memory, at most half the compiler slots and one link
  slot are available. Below 5%, only one compiler can start at a time.
* At 15% or more available memory and below 85% CPU, capacity recovers by
  one slot per sample. Unavailable system counters restore the fixed limits.

Check `cargo skyforge status` for `effective_jobs`, `effective_link_jobs`,
`cpu_pct` and `available_mem_pct`. These are host readings, including other
applications. They do not enforce a memory limit or account for container
quotas. Fixed limits are the default. To compare on your machine, build
with `cargo build --release --locked` and run `python tools/bench_pressure.py`.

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
2. Each checkout forks the baseline once per compatible compilation unit. The regular wrapper links native objects where possible and gives rustc private metadata and bitcode. Subsequent edits use that checkout's private history.
3. [rustc's incremental engine](https://github.com/rust-lang/rust/blob/1.85.0/compiler/rustc_incremental/src/persist/fs.rs) validates the candidate and manages subsequent sessions. Skyforge never substitutes another checkout's binary. Cargo still decides freshness, links changed executables and runs tests.

Publication needs no additional Skyforge file lock. Cargo and rustc retain their own locks. Build scripts, procedural macro targets and external packages keep their normal incremental locations.

If your project already supplies path remaps, Skyforge leaves them alone. A local target can still share when those flags exactly match the complete, ordered list Skyforge would supply. Other mappings keep their own history. [The dependency experiment](tuning.md#why-dependency-paths-affect-reuse) shows how paths affect reuse and why Skyforge leaves dependency paths unchanged by default.

### Inspect and reset

`stats` prints the store path. Git uses `<git-common-dir>/skyforge/v3`. Plain copies use `<Cargo home>/skyforge/v3/copies-…`. Working directories are excluded. `unique_bytes` counts hard-linked files once. `baseline_links` counts native objects in the latest private sessions still linked to baseline files. Neither counter measures CPU time.

Set `SKYFORGE_TRACE=1` to see candidate selection and timing. Cargo can replay old diagnostics. A candidate does not establish that rustc loaded or reused it.

Set `SKYFORGE_DEDUP_OBJECTS=1` to deduplicate immutable native objects during
rolling publication. A separate index holds at most 1,024 hard links to
objects up to 1 MiB each. Skyforge compares bytes before replacing links.
This adds reads and can retain up to 1 GiB outside the following quota.

Set `SKYFORGE_CACHE_MIB` to a positive integer for a soft per-store logical
size budget on prepared rolling baselines and managed checkout histories.
Enabling it starts a separate managed lineage. Active claims, including
claims left by interrupted wrappers, are skipped. Unmanaged histories,
semantic checkpoints and ordinary Cargo outputs are outside the budget.
After stopping all builds using a store, remove only the directory shown
by `stats` to reset it. `cargo clean` leaves the shared store intact.

## Benchmarks and development

```sh
cargo test --locked
cargo skyforge benchmark
python tools/benchmark.py --quick
```

The Python runner pins the compiler and public projects, records raw measurements and checks each edited program. See the [reproduction guide](oss.md) and [benchmark report](benchmarks.md) for cold starts, warm edits, CPU measurements and regressions.
