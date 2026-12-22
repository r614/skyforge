# Experimental rustc driver

The [launcher](../tools/rustc.py) builds both executables in a separate target directory and verifies the driver version and sysroot. Use `--stable` for Rust 1.100.1. Omitting it selects nightly-2026-09-28. Both developer modes intentionally select an exact toolchain even in projects with a toolchain override. See the [stable setup commands](usage.md#optional-native-scheduling-on-rust-11001). Use Python 3.9+ and rustup.

For the [Linux codegen experiment](linux-codegen.md), the driver overrides
one rustc query to keep codegen units stable across module changes.
The [session setup](usage.md#repeat-tests-in-a-session) works independently
of this optimization.

## Execution

In wrapped mode Cargo uses the driver as `RUSTC` and the ordinary Skyforge wrapper for scheduling. The wrapper still owns baseline publication, cleanup and the compiler lease. It adds a private argument for direct test and executable invocations. The driver consumes it before calling rustc. Jobs routed through an external wrapper retain whole-job admission.

The driver uses [rustc_driver callbacks](https://rustc-dev-guide.rust-lang.org/rustc-driver/intro.html) and delegates to rustc's [CodegenBackend](https://github.com/rust-lang/rust/blob/d080e7dff1b0fc54541545252818f8cccf995d05/compiler/rustc_codegen_ssa/src/traits/backend.rs). By default each compilation gets its own process. In native mode (`python tools/rustc.py --stable native test`), the driver acquires its own compiler and link slots. Native scheduling alone still starts a fresh process per invocation. Only rustc with bundled LLVM has been tested. Explicit custom backends bypass backend instrumentation and acquire the link lease early.

At link entry the driver opens a second socket to the same broker. A phase request counts against the same link budget as a conventional heavy job. It already has a compiler slot and takes priority over new builds to release memory promptly. Disconnect releases the lease. If link scheduling fails, the compiler warns and proceeds. Failure to acquire the initial native compiler slot stops compilation. Let older coordinators expire before testing. Status grants include phase requests, while active and peak count compiler slots.

`SKYFORGE_BACKEND_JOBS` accepts 1 through 255. It can only lower rustc's backend job count. It applies to all default-backend driver compilations, including cold builds, which may be slower. It leaves frontend, linker, optimization and codegen-unit settings alone. Cargo's jobserver can further restrict concurrency.

On x64 Windows MSVC a prepared session that starts the broker requests one
link slot per four logical CPUs, clamped to 2–5 and capped at the compiler
budget. The ordinary wrapper still starts with two. The first starter's
limits apply until shutdown. Set `SKYFORGE_JOBS` and `SKYFORGE_LINK_JOBS`
before starting to override them.

On the same host, if no backend override is set, the driver caps the
backend at two jobs on optimized incremental test builds when the previous
output executable still exists. That existence check is a scheduling hint.
It cannot make a unit fresh or suppress a link. An explicit lower compiler
limit wins. The driver and prepared Cargo also opt into the Windows segment
heap. See the [measurements](tuning.md).

## Cargo test sessions

The [prepared launcher](usage.md#repeat-tests-in-a-session) checks the selected Cargo and rustc revisions once. A foreground session binds one test command to the starting directory, environment and toolchain. Enter repeats it. EOF, `q`, an error or the idle timeout closes it. Set `SKYFORGE_SESSION_IDLE` to 1 through 3,600 seconds (default 10). Stop before replacing a toolchain, editing environment variables or switching branches that replace the workspace. Tests must leave stdin available for the next request.

The [session patch](../patches/cargo/0002-session.patch) and [sccache integration](../patches/cargo/0003-session-sccache.patch) build on [Cargo 3acc79c](https://github.com/rust-lang/cargo/tree/3acc79c0c841844675bc53a605922dbfc441e750). Cargo loads the workspace, resolves dependencies, selects features and constructs its own compilation units. The launcher uses Cargo's resolved target directory with a private `skyforge-session[-split]/<workspace-hash>` suffix for both fingerprints and artifacts. The hash covers the absolute root manifest path, including for `--manifest-path` or a common target directory. This creates a separate first build. No project file changes are needed.

When Cargo selects a global rustc wrapper named `sccache`, the session defers it until the executor has the final arguments. Compiler probes and incremental units go directly to the driver. On Windows the executor also leaves oversized commands to Cargo's response-file handling. Expanding them for sccache's own dependency scan can exceed the process command length limit. Other compilations go through the selected wrapper. Only that child loses the incremental environment switches set to `1`, which sccache 0.18 rejects before checking the arguments. Cargo still exposes the wrapper to build scripts and includes it in compiler fingerprinting. A wrapper dispatch counts under `fallback`. Use sccache's own statistics for hits. The [session check](../tools/check_session.py) exercises an offline registry dependency, a local edit, an explicit wrapper reset and a missing executable.

With `--frozen` or `--offline --locked`, the [guard](../patches/cargo/stable/validation.rs) checks the recorded manifest, config, lockfile, compiler and sparse index bytes plus workspace membership, registry extraction markers and target discovery inputs. This includes missing configuration paths and explicit target paths. Rechecks hold shared reader locks while comparing Cargo's index and lockfile. A change, unreadable input, unsupported source or other wrapper causes fresh resolution. A custom compiler selection is an error in explicit session mode.

The [automatic session path](usage.md#reuse-a-prepared-session-across-commands)
also accepts unlocked requests. It can keep a validated graph when all
packages and declared dependencies are local paths. Otherwise Cargo
recreates its context and resolves the graph again. Eligible workers and
the original jobserver can transfer to the fresh executor with matching
job limits and command identities. Graph reuse and worker reuse have
separate trace counters. The host and clients use directory notifications
on Windows and x86-64 Linux, with a polling fallback. Atomic file operations
claim and acknowledge requests. A lost response after dispatch is an error
because retrying could run a build script twice.

On x64 Windows MSVC, sessions checking at least 256 default sparse registry
files can [validate them together](../patches/cargo/stable/validation_batch.rs).
Each holds Cargo's reader locks. A digest identifies the same recorded
paths, expected contents, file kinds and checker implementation. The first
participant advertises a locked, empty file in the trusted Cargo home for
4 ms. It unlinks the file **before** checking any shared inputs. Only
already admitted readers with a handle to that exact file can receive the
digest of a successful check. Lock errors, timeouts, incomplete answers
and unsupported paths all fall back to local checks. No participant can
accept a result from a prior command. Workspace inputs still get checked
in each session. Use `SKYFORGE_BATCH_VALIDATION=0` to disable this or
`1` to try it on smaller graphs and other local hosts. Keep the Cargo
home on a trusted local filesystem with reliable locking.

On a hit the [session](../patches/cargo/stable/mod.rs) retains Cargo's workspace, build context and jobserver. Each request creates a new build runner and reacquires Cargo's locks. Cargo still decides which units are dirty, checks build scripts and executes the selected tests. No target or package lock is held while waiting for input. This assumes a trusted Cargo cache, reliable local timestamps for ordinary source edits, and no changes to inputs during a build. The guard cannot make concurrent filesystem edits atomic. Release incremental builds and the split runtime can affect optimized code, debug paths and linkage. Use ordinary Cargo for release validation.

Set `SKYFORGE_SESSION_TRACE=1` to report discovery or validation (`prepare_us`), building (`build_us`) and running tests (`test_us`). `graph_hit` records validated graph retention. `spawned`, `reused` and `fallback` count compiler dispatches. None of these measures a reused query or object file. Set `SKYFORGE_NATIVE_SCHEDULE=0` to lift Skyforge's global compiler and link limits in the session. See the [paired suite](oss.md#stable-cargo-test-sessions) for the measured tradeoffs.

### Test execution across CLI processes

The v2 [client](../src/persistent/terminal.rs) and
[Cargo patch](../patches/cargo/stable/foreground.rs) separate the lifetime
of a compiler session from the lifetime of its console. Cargo constructs
each test or rustdoc command, including runner arguments, working directory
and environment overrides. It keeps the test order, argument-file fallback,
failure diagnostics and exit policy. Only process creation and waiting move
to the foreground CLI. The client returns the raw process status or OS error.
It drains the buffered build output before each launch and after the last test.

Each invocation that runs tests uses a short-lived loopback connection.
Both sides prove possession of separate random values from a one-use ticket
in the user's session directory. Treat the user profile and checkout as
trusted. No test command, environment or results are stored in the ticket.
An interrupted request is never automatically replayed. Compile-only commands
skip the connection. An incompatible Cargo lacks the hidden foreground flag
and cannot start a test in a detached session. Rebuild older development
components to opt into this version of the protocol.

Run `python tools/check_persistent.py --foreground-only` to exercise real
stdin, stderr, build-script variables, normal and failing test exits,
doctests, source invalidation and compilation errors across separate processes.

### Shared incremental sessions

The v3 component adds `share test` to the same client protocol. Rebuild
the CLI, Cargo and driver together. On each eligible request the driver
checks for a private history, coordinates cold producers with the ordinary
scheduler and forks a finalized snapshot after admission. A worker holds
the publication guard for one compilation only. By default publication
waits for a successful compiler exit. Each new invocation still runs Cargo's
freshness checks and rustc's own dependency validation.

Cargo normally isolates prepared builds with a hash of the absolute
manifest path. That can also change `--out-dir` across copies and invalidate
every native unit. For the private `target/skyforge` directory, the
[Cargo overlay](../patches/cargo/stable/mod.rs) can use the manifest path
relative to the checkout. A newly created directory records a 32-byte
digest of its absolute manifest. The session checks the directory and
marker contents again before reusing its graph. After `cargo clean`,
Cargo reselects the output directory and can create a new marker. A
missing or mismatched marker in an existing directory selects the
original isolated path. The marker handles accidental moves and copies.
It does not protect against a malicious writer.

For incremental tests with debug information on x86-64 GNU/Linux, the
prepared driver can also use the [relative archive paths](results/rc2/archives.md)
of static dependencies in the current profile under `target/skyforge`.
This keeps rustc's GDB sections from invalidating every codegen unit
on a change of checkout.
The linker still receives the original paths. This requires `share`, the
pinned compiler, the default linker configuration and the driver's
checkout remap. Binary dependency tracking, cross-crate LTO and
linker-plugin LTO keep the original spelling.
Set `SKYFORGE_RELATIVE_ARCHIVES=0` to disable the optimization.

`python tools/check_persistent.py --shared-only` uses two disposable copies
with divergent source and embedded files. It checks per-copy executable
results, baseline object identity and content, session reuse, owner mismatch
and a subsequent compile error. The [live reset test](results/rc2/sessions.md#cleaning-or-copying-a-target)
also replaces a target between commands while the original host is alive.

Use `--shared-only --race` to launch both cold requests together, then
edit both copies at once. Only the pinned driver is eligible to hard-link
finalized pre-LTO inputs on Linux or local NTFS. In
[rustc 1.100.1](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/back/write.rs#L837-L868)
changed modules are written into a fresh directory. Only
[cached modules](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/back/write.rs#L2254-L2287)
link from the previous directory. Earlier compiler layouts can truncate
bitcode in place. The regular wrapper still makes a private copy or reflink.
The pinned rolling store also checks the headers and footers of the closed
`dep-graph.bin` and `query-cache.bin` before linking those files. This
depends on the pinned [old and new session paths](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_incremental/src/persist/fs.rs#L134-L168)
and [how rustc writes new metadata](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_incremental/src/persist/save.rs#L34-L94).
Mutable locks, indices and scratch files stay private. The MSVC scratch
writers require single-link ownership. Set `SKYFORGE_LINK_METADATA=0` to
request private metadata copies. These are trusted compiler caches.
Framing checks catch common truncations and stale formats. They cannot
make an attacker-controlled rustc cache safe.

Use `SKYFORGE_EARLY_BASELINE=1` to release cold followers as soon as
a new test or executable compilation finalizes its first native session.
This releases only the wait for that baseline. The producer still has a
compiler slot and must acquire a link slot. The native link may later fail.
Only compiler inputs from the closed incremental directory can be shared.
No executable, linker database or Cargo fingerprint crosses this boundary.
The [cold race probe](results/rc2/compiler.md#letting-followers-start-before-the-first-link)
checks this separately from the query-only handoff.

A nested member can use a stable relative output path for the prepared
Cargo target inside its checkout. This requires a recognized output
layout and ordinary directory components. An unknown or redirected path
keeps Cargo's original spelling. Nested histories include the participating
root list in their key so they may miss when the list changes.


`skyforge stats` reports bitcode separately from objects. It counts
baseline links in each newest finalized session.

See [worker memory](#worker-memory) for the Linux defaults, the Windows
opt-in and the cost of releasing unused pages.

## Reusing registry libraries

After Cargo selects dirty units, the [executor](../patches/cargo/stable/executor.rs)
can share work for crates.io libraries. A [resumed command](results/rc2/dependencies.md#letting-cargo-update-the-lockfile)
can do this even when Cargo must resolve dependencies again. Each new
graph has to qualify independently. A lockfile rewrite during resolution
disables the lookup for that build. If there is no graph or compiler
to retain, the session releases the graph before waiting for a command.

The executor excludes local packages, build script targets, custom compiler flags,
procedural macros and their consumers. Every graph variant of a candidate
package, target and compile mode must qualify. The launcher and prepared
compiler must support the same protocol. `SKYFORGE_REGISTRY_REUSE=0` disables
both optimizations below for comparison.

* In a locked, offline session with **sccache 0.18.0**, Cargo's own checkout-relative
  `CARGO_RUSTC_CURRENT_DIR` can cause misses for every dependency. The
  [driver](../driver/src/registry.rs) receives this value separately and
  restores it before both dependency discovery and compilation. If Rust code
  reads it through `env!` or `option_env!`, [sccache hashes the reported
  dependency](https://github.com/mozilla/sccache/blob/v0.18.0/src/compiler/rust.rs#L1486-L1525).
  The session counts forwarded variables as `cache_paths`. Only sccache
  reports the resulting hits.
* Without a wrapper, the [local store](../patches/cargo/stable/registry.rs)
  accepts eligible release libraries and, on x86-64 GNU/Linux, libraries
  built with the standard test profile. Its key includes compiler and
  driver identity, the arguments, the unpacked registry source tree and
  the contents of direct and transitive dependency metadata. The executor recognizes Cargo's
  private output layout, keeping package names, unit hashes and filenames
  when comparing paths. It declines publication if the inputs change during a
  build, rustc emits diagnostics, dep-info reports external files or
  environment reads other than the keyed package version, or the driver
  cannot rule out native libraries, assembly or procedural macros.
  The [pinned rustc locator](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_metadata/src/locator.rs#L529-L604)
  prefers metadata when producing an rlib. The driver checks the actual
  loaded crate sources before allowing publication, so a dependency
  archive still being written need not be hashed. No test executable
  or result enters this store.

  On x86-64 GNU/Linux both `debug = 1` and `debug = 2` can reuse
  [embedded DWARF](results/rc2/dependencies.md#the-standard-test-profile).
  The test and release directories use separate cache keys. Each key
  includes the debug level, Cargo's source directory and the resolved
  compiler working directory, even if a symlink redirects that path.
  Split debug files and explicit `--target` selections fall back to
  compilation. `SKYFORGE_REGISTRY_DEBUG=0` disables only reuse for
  libraries with these debug levels.

The native store lives under `$CARGO_HOME/skyforge/registry-v1`. It assumes
the same trusted local account, Cargo home and toolchain as the rest of the
session. A checksum detects corruption. It does not authenticate a writer
with access to the account. Temporary files and atomic renames keep partial
publications out of the read path. A cold producer can reserve a key while
it compiles. Peers wait at most ten seconds before proceeding independently.
Readers stream verified artifacts into new private files and regenerate the
three dep-info target paths. Cargo then creates its own fingerprints. Entries
are limited to 64 MiB. After a build that publishes entries, the session
trims the oldest records if the store exceeds 2 GiB.

The session trace separates `registry_candidates`, `registry_hits`,
`registry_stores` and `registry_waits`. A hit means a verified library,
metadata and dep-info were installed without a new compiler invocation.
Run `python tools/check_reuse.py` after session setup to exercise the
offline fixtures. The sccache cases run when version 0.18.0 is on PATH.

### Experimental registry codegen

`SKYFORGE_REGISTRY_CGU=1` selects a separate target namespace and enables
an [incremental path](../patches/cargo/stable/registry_codegen.rs) for
eligible registry libraries that consume procedural macros. Leave it off
for normal use. Each dirty unit still invokes rustc with the original
command, environment for the project and working directory. The driver
redirects rustc's output and incremental directories. The executor installs
private copies of the outputs before forwarding metadata readiness to Cargo.
Rustc checks its own dependencies and executes the macros again.

A single writer stages each unit under `$CARGO_HOME/skyforge/cgu-v1`.
Only a successfully finalized and checked session can be published by
rename. The next writer verifies the sealed tree before loading it.
An active compiler keeps a liveness lock if its parent exits. A competing
writer can wait up to four seconds and then compile independently. Entries
are limited to 256 MiB and completed sessions are trimmed above 2 GiB.
This uses the same local trust assumptions as other compiler state.

The trace separates `cgu_runs`, `cgu_seeds`, `cgu_stores` and `cgu_busy`.
A seed counts a verified previous directory. With compiler tracing on,
`cgu_objects` and `cgu_reused` count finalized objects and the subset with
an observed previous file identity. Neither a seed nor a reused object
measures time saved.

## Persistent compiler workers

In a Rust 1.100.1 Skyforge Cargo session, `SKYFORGE_RUSTC_WORKERS` limits how many idle compiler processes a single session retains. A value of `0` disables retention, `1` selects test harnesses, and `2` through `8` allow other eligible local units too. Use a trusted checkout and the matching driver beside the patched Cargo. Ordinary Cargo has no worker client.

The [Cargo executor](../patches/cargo/stable/executor.rs) dispatches a request only after Cargo marks a unit dirty. It matches the full command arguments, working directory and environment overrides within a session that holds the same jobserver. The [driver](../driver/src/worker.rs) accepts one command for its lifetime. It can keep LLVM initialized because compiler options stay fixed. Rustc [initializes the jobserver once per process](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_data_structures/src/jobserver.rs). Native scheduling, if enabled, takes new leases per request and releases them before the worker waits for the next edit.

Each request calls `rustc_driver::run_compiler` again. Rustc creates [fresh scoped compiler threads and session globals](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_interface/src/util.rs) and reopens the crate's incremental graph and work products. This matters for thread-local stable-hash caches keyed by pointers into one type context. The driver never passes arena pointers, MIR or type contexts between requests. Reuse of semantic results remains subject to rustc's incremental validation on disk.

The pool targets incremental Cargo JSON invocations. By default, build scripts, known consumers of procedural macros and unsupported commands use the ordinary execution path. Rustc [keeps loaded procedural macro libraries mapped](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_metadata/src/host_dylib.rs). If the driver sees a macro-only dependency after analysis, including a transitive one, it finishes that request and retires. Recheck these assumptions before supporting a new compiler revision.

Eligible commands get stable slots for the lifetime of a validated graph. The pool prioritizes a primary library consumed by tests, then test binaries. Other units use ordinary compiler invocations. A busy slot does not block another compilation. Each worker handles up to 32 requests. Ending the session stops the workers.

### Tests with procedural macro dependencies

A dev-dependency can put a macro library on a test's command line even
when rustc never loads it. In trusted prepared projects, set
`SKYFORGE_CAPTURE_TESTS=1` to try retaining the compiler for these final
`--test` executables. Cargo must select an incremental JSON invocation
with link output, a supported target and a matching compiler. Only the
usual Cargo flags and optional `-C target-cpu` or `-C target-feature`
settings qualify. Project flags stay on the command line.

Macro code can read stdin and write arbitrary bytes to either output
stream. The [executor](../patches/cargo/stable/capture.rs) supplies
EOF on stdin and collects output in two files in a private temporary
directory. It delivers diagnostics after compilation, so errors may
appear later than usual. The worker and Cargo exchange a request by
renaming a file in that directory. A compiler that exits without a
completion marker fails the build even if its exit code is zero. Only
a failure *before* dispatch permits an ordinary retry.

The compiler retires after loading a macro, on error or at the usual
worker limits. Cargo still runs every dirty invocation. This protocol
keeps arbitrary output separate from control messages. It does not
sandbox a macro, which runs with your account's permissions.

Run `python tools/check_macro_workers.py` after session setup for the
direct and re-exported macro checks. See [the ripgrep measurements](results/rc2/macro-workers.md)
for the cost of retaining the compiler.

### Worker memory

There are two independent limits. The coordinator schedules active jobs.
The [session budget](../src/persistent/budget.rs) sizes the pool of
prepared Cargo hosts across projects for the current user.

The launcher bases the estimate on one eighth of available memory.
It counts 64 MiB for a Cargo graph and 64 MiB per possible compiler
worker. On glibc Linux with at most two available CPUs the automatic
pool reserves one worker. Each host records its reservation in the
existing one-byte liveness marker, so a larger pool in another project
still counts against the same budget. Explicit settings reserve one
to eight workers, including one unit of headroom at zero. Other systems
and unmarked older hosts keep an estimate of at least two workers.
A one-worker host needs about 1 GiB of headroom and a two-worker host
needs about 1.5 GiB. See the [two-checkout probe](results/rc2/sessions.md#two-checkouts-under-a-3-gib-limit).
Linux considers available physical memory and each visible cgroup v2
limit. Windows uses the tighter of available physical memory and
[commit headroom](https://learn.microsoft.com/en-us/windows/win32/api/sysinfoapi/ns-sysinfoapi-memorystatusex).
Below 10% headroom the budget falls to zero. At most 12 hosts can stay
warm. If memory information is unavailable the fallback is two.
`SKYFORGE_SESSION_LIMIT` sets a lower ceiling. This estimate is a
retention policy. It places no hard byte limit on an active build.

A matching client skips heartbeat probes for other sessions. New hosts
use the existing per-user markers to break ties after simultaneous
starts. The host checks for pressure between builds and during idle
periods at most once every two seconds. It can retire a process after
a completed build. An already claimed request must finish first.

With three or more recent hosts, the prepared Cargo component can close
idle compiler pipes after two seconds. It waits for the workers to exit
and keeps its own graph until the usual ten-second deadline. Cargo still
checks freshness and starts a new worker if the next edit requires one.
See [third-checkout and shutdown checks](results/rc2/sessions.md).

The prepared launcher normally retains up to two compiler workers per
session. On glibc Linux it keeps at most one test worker when Cargo
resolves one job or the process has at most two CPUs available.
The primary package's compiler backend and supported LLD links use
one job each if Cargo resolves one job or resolves two jobs on at most
two CPUs. Requests for more Cargo jobs keep their backend and linker
parallelism even on a small CPU allocation. An explicit
`SKYFORGE_RUSTC_WORKERS` disables this automatic selection. Explicit
backend and LLD limits take precedence. Cargo resolves the job count,
including project configuration. Use `SKYFORGE_RUSTC_WORKERS=0` to keep
the Cargo session and release every compiler after use.

On Windows a retained compiler uses [HeapOptimizeResources](https://learn.microsoft.com/en-us/windows/win32/api/heapapi/nf-heapapi-heapsetinformation)
before starting an executable link and between requests above 8 MiB of
private commit. In the [Windows comparison](results/rc2/windows-memory.md),
the policy saved about 25 MiB of retained private commit across two
copies and added about 10 ms to the median edit. Use
`SKYFORGE_TRIM_WORKERS=0` to favor latency.

On glibc Linux a retained worker asks [malloc_trim](https://man7.org/linux/man-pages/man3/malloc_trim.3.html)
to return unused heap pages before an executable link and between
requests above 6 MiB. It uses a single glibc arena when at most two
logical CPUs are available. An allocator override or an already
multithreaded process disables that arena change. Active compiler jobs
can allocate more.

For a primary library built with reduced inlining, the single-job
backend can also release free pages as its one-shot process exits.
It does this after success, when its anonymous memory plus swap is
above 6 MiB and at most 64 MiB. An explicit `SKYFORGE_TRIM_WORKERS`
setting disables the extra exit call. See the [measured tradeoff](results/rc2/linux-memory.md#memory-between-the-library-and-the-test).

| Setting | Effect |
| --- | --- |
| `SKYFORGE_TRIM_WORKERS=0` | Skip worker and library reclamation |
| `SKYFORGE_TRIM_WORKERS=1` | Release free pages only between requests on glibc Linux or Windows, using [HeapOptimizeResources](https://learn.microsoft.com/en-us/windows/win32/api/heapapi/nf-heapapi-heapsetinformation) on Windows |
| `SKYFORGE_TRIM_WORKERS=link` | On glibc Linux or Windows, request both calls even for small workers |
| `SKYFORGE_WORKER_ARENAS=0` or `1` | Leave the arena count alone or try a single arena on glibc Linux |
| `SKYFORGE_STREAM_DRIVER=0` | Use a full compiler validation buffer instead of the Linux streaming hash |

After a successful compilation, a worker exits if it cannot measure its
memory or exceeds its limit. Windows permits up to 64 MiB of private
commit. Linux counts anonymous resident memory plus swap (`RssAnon` and
`VmSwap`). Its per-worker ceiling is the smaller of 64 MiB and one eighth
of available host and cgroup memory. The worker checks each visible
cgroup v2 ancestor's `memory.high` and `memory.max`, discounting inactive
file cache from current usage. Below 10% headroom it retires after
delivering the result. Other hosts use 128 MiB of RSS. These are
per-worker decisions between requests, with no machine-wide memory
guarantee. `SKYFORGE_SESSION_TRACE=1` reports retirement, changed
commands and unavailable workers separately. Compare [peak, idle and
post-shutdown memory](results/rc2/linux-memory.md).

The private protocol streams both stdout and stderr during compilation so Cargo can start dependent units as soon as metadata becomes available. An `R` byte on stdin requests another invocation. Each output ends with NUL and one status byte. Both streams must agree. Status `0` means success, `1` means compilation failure, `2` declines the command before compilation, and `3` reports success with retirement. Only `2` permits ordinary dispatch after a request. A compiler panic or cancellation without a complete reply fails the request.

Run `python tools/rustc.py --stable worker` to check invalidation, scheduling under a single slot, cancellation, large or escaped diagnostics, macro retirement and lifecycle bounds. Its final comparison times one edited compiler invocation with independent warm incremental directories for stock rustc, the one-shot driver and the worker. It excludes session setup, Cargo and executable startup. Each result is executed and checked outside the timer.

## Nightly setup

The older standalone and compiler experiments use a separate pin. Run these commands in Skyforge.

```sh
rustup toolchain install nightly-2026-09-28 --profile minimal --component rustc-dev,llvm-tools-preview
python tools/rustc.py setup
python tools/rustc.py checkpoint
python tools/rustc.py oss itoa regex ripgrep
```

From a project use the prepared launcher. Rerun setup after changing Skyforge or the toolchain.

```powershell
& C:/path/to/skyforge/tools/skyforge.ps1 { cargo test --release }
& C:/path/to/skyforge/tools/skyforge.ps1 -ScheduledArgs @('share', 'test', '--release')
```

```sh
sh /path/to/skyforge/tools/skyforge.sh cargo test --release
sh /path/to/skyforge/tools/skyforge.sh share test --release
```

These launchers avoid rebuilding the driver on each invocation. The scheduled form runs the wrapper directly and saves the outer Cargo subcommand lookup.

## Read a trace

Set `SKYFORGE_TRACE=1`. Cargo may replay old diagnostics. Only interpret these fields for a compiler invocation observed in the same build.

| Field | Interpretation |
| --- | --- |
| worker request, private_bytes, anon_swap_bytes or rss_bytes | One-based request number and the host's post-compile retention measurement in bytes |
| admission_us | Time until the wrapper gets its compiler lease, including startup |
| user_*_us, kernel_*_us | Cumulative process CPU at seven boundaries. Take differences within each invocation. Excludes linker children |
| lookup_calls, source_calls, metadata_calls and corresponding *_us | Counts and elapsed call time in the compiler's source and metadata loaders |
| validator, validated_peer | This request led a registry check or accepted a simultaneous check from another session |
| through_expansion_us, analysis_us | Driver start through expansion, then time until analysis completes |
| prior_sessions, previous_products | Previous graph session count and available work products. A cold incremental build reports zeros |
| submit_us, join_us | Time inside codegen submission and completion. Workers can run asynchronously between calls |
| cgus, green_cgus | LLVM partitions and green dependency nodes observed after submission. Recomputed nodes can turn green |
| modules, current_products | Completed modules and current work products at join |
| phase_slot, link_wait_us, link_us | Whether the driver obtained a link lease, time spent acquiring it and time inside the backend link call |

These fields do not count skipped LLVM operations. The store's baseline_links counts file identities. See the [benchmark report](benchmarks.md) for separate CPU measurements.

## Persistent semantic state

The wrapped Python launcher selects `<git-common-dir>/skyforge/semantic` or, outside Git, `<cwd>/target/skyforge/semantic`. To select a different trusted local directory set `SKYFORGE_SEMANTIC_DIR` to an absolute path. An empty value disables publication and restoration. Direct use of the driver without the launcher requires setting this variable. Ordinary stable builds are unchanged.

The pinned driver captures the working directory from rustc's incremental session during analysis. Only after successful compilation does it look up that session's finalized name. It atomically publishes the first matching pair of `dep-graph.bin` and `query-cache.bin` for each tracked compiler options hash. It uses hard links when available and otherwise copies the files. The [pinned compiler](https://github.com/rust-lang/rust/blob/d080e7dff1b0fc54541545252818f8cccf995d05/compiler/rustc_incremental/src/persist/fs.rs) reads old sessions and writes separate new sessions. Recheck this property before changing the pin.

An empty local history gets a private lock file and the matched pair. Existing histories, including full Skyforge baselines, win. The checkpoint omits native objects, bitcode and the work-product index. [Rustc's loader](https://github.com/rust-lang/rust/blob/d080e7dff1b0fc54541545252818f8cccf995d05/compiler/rustc_incremental/src/persist/load.rs) accepts an absent work-product index, checks its own file headers and tracked options, and memory-maps query data. Rustc owns dependency invalidation and diagnostics. Checkpoints work without resident compiler processes. The options hash only routes lookups. Working directories can differ in this hash, so plain Cargo copies may each publish a separate checkpoint. Use share for compatible path mappings.

Treat the directory as trusted compiler state. Never import checkpoints from untrusted checkouts. Publication handles competing writers and incomplete pairs, but arbitrary corruption of rustc's binary formats is outside this protection. There is one baseline per options hash with no global disk quota. Git-backed checkpoints survive cargo clean. Removing the semantic directory while builds are stopped resets them.

With tracing enabled the driver wraps the original query providers and counts actual executions of `typeck_root`, `mir_borrowck` and local `optimized_mir`. The two reports are cumulative observations after analysis and after codegen submission. Do not sum them. The query table size includes loaded entries and excludes queries rustc did not request. These counters never change a query result.

Run `python tools/rustc.py checkpoint` to race two publishers, restore into three concurrent readers, test changed code, verify private history precedence and exercise failure and incomplete-cache paths. The timed comparisons use metadata-only compilation in fresh incremental directories.

On Windows MSVC, `SKYFORGE_RUST_LLD=1` requests the bundled rust-lld when the project has no explicit linker or flavor. `SKYFORGE_LLD_JOBS` optionally caps its parallelism at 1 through 255. Both are experimental. A different linker can change output and compatibility. Use the ordinary toolchain for final validation.

### Two cold frontend requests

In the prepared component, `SKYFORGE_FRONTEND=1` or an explicit
`SKYFORGE_FRONTEND_DIR` selects [query sharing](usage.md#reuse-a-prepared-session-across-commands).
For simultaneous cold compilers, `SKYFORGE_FRONTEND_WAIT_MS` sets an optional
1–2000 ms wait before requesting a scheduler slot. With no setting the
compiler proceeds immediately. On a busy machine, a short wait can save
frontend CPU. On idle cores, independent compilation can finish earlier.

An OS file lock elects a potential producer in one of 64 empty lock files
under the trusted project cache. This is just a scheduling hint. A collision
can delay a cold start. The actual lookup still requires the matching
compiler and options key. Every consumer runs rustc with its own inputs.
Warm private histories take precedence. There is no cross-process sharing
of compiler pointers or arenas.

The pinned [rustc linker](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_interface/src/queries.rs#L102-L178)
finalizes its incremental directory before calling the codegen backend's
link method. With the wait enabled, Skyforge can publish the finalized
graph and query cache at that point and release all readers before
acquiring the link slot. The native link may still fail. Its exit code
and artifacts remain independent. Only the two frontend files cross this
boundary. With `SKYFORGE_FRONTEND_HANDOFF=late`, the publisher waits for
a successful compiler exit. See the [paired measurements](results/rc2/README.md).

Set `SKYFORGE_FRONTEND_HANDOFF=prejoin` with a nonzero wait to let a second
compiler start using query results while LLVM is still working. The
prepared driver records the crate hash after submission. The pinned
[compiler finishes graph encoding](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_middle/src/ty/context.rs#L1621-L1634)
before calling the backend's join method. Skyforge checks the session
path and file framing, stages the two closed files and publishes the
directory in one rename. It never opens another compiler's working session
as an incremental input. A failed early offer leaves normal publication
available. Deferred graph writes disable this early path. On Windows, the
early offer requires local NTFS. Nonwaiting readers take one more look
after parsing the crate root, before rustc opens the graph. A malformed
pair can be bypassed with one separate recovery snapshot. The reader
checks file framing, not every value in rustc's trusted binary format.

This opt-in also covers Cargo's primary `lib`, `rlib` and `bin` compilations
in the dedicated `frontend-v1` target. Build scripts and proc-macro crates
stay outside that extension. Readers can skip type checking, borrow
checking and MIR queries that rustc validates as unchanged. Each consumer
still owns its type context and builds its own native outputs. The
[two-compiler measurements](results/rc2/compiler.md) show when waiting
for a producer costs more wall time than running independently.

### Reusing individual compiler decisions

The [prepared driver](../driver/src/green.rs) supports `SKYFORGE_GREEN=1`.
After rustc has validated a dependency node and replayed diagnostics, it
sometimes calls a provider again because only a fingerprint was saved.
The driver recognizes four boolean trait queries, the
[drop-glue query](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_ty_utils/src/needs_drop.rs#L17-L39)
and the [check for impossible clauses](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_trait_selection/src/traits/mod.rs#L871-L897)
used to decide which monomorphizations and vtable entries can exist.
That last key includes the definition and its concrete generic arguments.
The [invalidation test](../tools/check_green.py) adds and removes a bound
on an otherwise unchanged method and checks dynamic dispatch.
A change to a destructor, a dependency or a recursion limit still goes
through rustc's graph. The driver computes the two
possible fingerprints with rustc's own typed hash. An exact, unique match
on a green node inside the compiler's replay path supplies the answer.
An unknown node or fingerprint follows ordinary rustc. No compiler pointer,
extra query file or per-type index survives the process. This also works
with a private warm history. Set `SKYFORGE_GREEN=audit` to run the original
providers and compare each recovered value with their answer.

### Sharing resolved methods and associated types

`SKYFORGE_TYPED_QUERIES=1` enables two additional providers in the
[pinned driver](../driver/src/instances.rs). The driver records which
implementation a trait method selects and the concrete type of a
successful normalization such as `T::Word`. It appends those values
to rustc's own query cache using its serializer. Both queries normally
save only a fingerprint. A stock compiler ignores the extra entries.

The driver retains no type context between calls. It asks rustc to
deserialize definitions into the current context **after** rustc has
validated the dependencies. It checks the fingerprint of the whole
typed result, including the successful result tag. Missing entries,
inference variables, unresolved types, shims and errors follow rustc's
ordinary path. An [offline check](../tools/check_instances.py) changes
the selected implementation and associated type in a dependency, removes
it, repairs it, then alternates with stock rustc on one incremental tree.
Use `SKYFORGE_TYPED_QUERIES=audit` to recompute every match and compare it
to rustc's answer.

The two providers share a limit of 2,048 values. They stop adding entries
once the payload reaches 128 KiB. The last value, rustc's index, symbols
and referenced data can cost more. Each provider skips tables above
32,768 entries. The normal cache trust boundary applies. Only share a
project directory, incremental cache and checkpoints with trusted builds.

The [variance experiment](../patches/rustc/variance.rs) can also operate
without an incremental directory. It uses the pinned compiler's variance
terms and lattice operations. `SKYFORGE_VARIANCE=worklist` builds a bounded
reverse index only when the original solver needs a third pass. With
`SKYFORGE_VARIANCE=share`, a compiler can send an ordered list of strict
refinements to another process through the trusted project store. The
reader must reproduce every step from its own constraints and complete
an unchanged sweep. A changed input or bad hint can only affect the work
order. The final sweep still runs. `audit` checks the complete solution
against rustc and `local` measures the original scan with counters.

The shared solver uses `SKYFORGE_FRONTEND_DIR` or the project cache selected
by `share`. The 64 slots hold up to 256 KiB each, with at most one pending
file of that size per slot. Readers never lock. Publishers use a nonblocking
per-slot lock and rename. [Scoped results](results/rc2/compiler.md) favor
the in-memory worklist on the long dependency chain.

### Reusing paths in diagnostics

Some warnings, including deprecation warnings, make rustc walk the
public exports of the dependency graph to choose a name to print. The
prepared driver now saves this [map of visible parents](../driver/src/visible.rs)
when an incremental test compilation actually requests it. A checkout
that receives a compatible frontend snapshot can use the map too.

The driver waits for rustc to validate the query dependencies. It
resolves each stable definition hash in the current crate graph and
checks the fingerprint of the entire reconstructed map. A changed
export, missing definition or wrong result falls back to rustc. The
compiler still decides whether to warn, deny or allow each use. It does
not replay previously rendered diagnostics in place of the current lint.

The driver groups child hashes by parent and crate. It skips maps over
16,384 entries or 1,024 groups. The compiler thread can pass verified
hashes to the current session's encoder without regrouping them. They
are released on serialization or thread exit, including on failure.
The existing trust requirement for rustc incremental files still applies.

Use `SKYFORGE_VISIBLE_PATHS=0` for the baseline. Set it to `audit` to
recompute each hit and compare the full map, or to `1` for a standalone
prepared driver outside a session. See the [paired measurements and
invalidation checks](results/rc2/compiler.md#reusing-public-paths-in-diagnostics).

## Function-level reuse and incremental linking

### Returning literal data from a generic function

In the prepared driver, `SKYFORGE_LITERAL_DATA=1` tries a development
optimization for generic functions that directly return a string or byte
string. A typical example is a generic parser returning a fixed error
message. [The compiler hook](../driver/src/literal.rs) puts the literal
in a private immutable static in the defining library. When just that
message changes, callers can keep their existing machine code and link
against the new data. Rustc still checks the initializer, the caller and
all incremental dependencies. The source files stay untouched.

The [Cargo overlay](../patches/cargo/0014-literal-data.patch) gives
eligible units a different metadata hash and a [versioned compiler
marker](../patches/cargo/0015-literal-metadata.patch). Changing the option
or its version separates both library and consumer histories.
Only optimized incremental native workspace library units are eligible.
Custom compiler flags, extra arguments and procedural macro dependencies
are excluded. The hook looks at ordinary generic free functions and
inherent methods in the crate root, with explicit `&str` or `&[u8]`
results. It follows direct returns and tail branches. It leaves macros,
closures, unsafe blocks, const functions and fixed-size array results alone.

Version 2 also handles `&input[2..8]` returned as `&str` or `&[T]`. The
[range hook](../driver/src/literal/bounds.rs) stores the two bounds in
one immutable pair. Both must be small decimal integer literals (0 to
65535), unsuffixed or explicitly `usize`. Inclusive and computed bounds
stay in the original code. The compiler infers the original index type
before the hook can use the pair. A custom `Index<Range<i32>>` keeps its
`i32` endpoints. In a trace, `typed_ranges` counts substitutions in
newly lowered bodies. Cached bodies can bypass this step entirely.
See [range and operator edits](results/rc2/compiler.md#changing-the-range-without-recompiling-its-callers).

The extra indirection can affect inlining, data layout, address equality,
debugging and execution speed. Keep this off for release validation.
`returned_literals` counts syntax changes before conditional compilation.
It cannot tell you how many objects rustc reused. See the [object and CPU
checks](results/rc2/compiler.md#returning-constant-data-from-generic-code).

### Controlling cross-crate inlining

In the prepared driver, `SKYFORGE_OUTLINE=1` asks rustc to keep larger
functions separate in optimized, incremental workspace libraries.
The [compiler policy](../driver/src/library.rs) applies after expansion.
It considers ordinary Rust functions and methods with at least two
statements in their outer block, plus either a type or const parameter
or an inline hint. It can override `#[inline]`. It preserves
`#[inline(always)]` and `#[inline(never)]` and skips unsafe, async,
const, foreign, special-linkage and target-feature functions.

The [tracked marker](../driver/src/library_marker.rs) separates these
builds from ordinary builds and from either combination with
`SKYFORGE_LITERAL_DATA`. The same Cargo eligibility restrictions apply.
The `outlined` trace counts newly computed attribute decisions. Rustc
can load other decisions directly from its incremental cache.

This is a development option. It reduced time spent regenerating
instructions on an [arithmetic edit](results/rc2/compiler.md#keeping-larger-functions-out-of-their-callers)
and made the unedited formatting loop slower. Keep it off for
production builds, release validation and runtime measurements.

### Isolating integer operations

For a prepared development session set `SKYFORGE_OUTLINE=scalar`.
This option selects a narrower policy than `SKYFORGE_OUTLINE=1`.
It can also run with `SKYFORGE_LITERAL_DATA=1`. Each combination
has its own tracked Cargo and rustc metadata. Unset both variables
to restore ordinary compilation.

The [preparation pass](../driver/src/library/scalar/prepare.rs) considers
simple integer arithmetic (`+`, `-`, `*`), bitwise operations (`^`, `|`, `&`)
and comparisons (`==`, `!=`, `<`, `<=`, `>`, `>=`) inside generic functions
and inherent methods. The right operand can be another local or a
plain integer literal, including a mask or comparison threshold.
Rustc checks and optimizes the original expression. Each proposed
helper is private to a separate block. At most four sites per function
and 32 per crate get candidates. The existing workspace library checks
apply. Debug info, overflow checks, debug assertions, sanitizers,
coverage and profile instrumentation disable this pass.

The [MIR provider](../driver/src/library/scalar.rs) requires the
helper to consist of one total integer instruction and a return.
Rustc must have recorded the typed helper reference before
optimization. The pass checks the exact operation, integer type,
result type and any constant operand against the optimized MIR of
the generic caller. A failed check leaves the instructions alone.
Rustc owns the helper's symbol, incremental dependencies and code
generation. `scalar_candidates` and `factored` in the trace count
proposals and newly computed replacements separately.

The [two-copy experiment](results/rc2/scalar.md) kept all the
downstream native objects across arithmetic and same-width mask
edits. Changes in source positions can still invalidate objects.
A frequently executed helper can make the program slower. Leave
this option off for production builds and performance validation.

### Isolating an edited function

For a small ThinLocal test with an upstream generic function, moving each
instance into a separate unit can leave the caller doing just as much
work. The [prepared partitioner](../patches/rustc/groups.rs) now checks
whether all instances in a unit belong to the same upstream definition
and have one caller unit. On a change to that definition's optimized MIR,
it can move the whole family into the caller. Rustc's ordinary sorted
unit name records the decision. The driver will revisit it if the caller
set changes. Only one family in a primary test target can move. The
search is bounded to 3–32 units, 2–16 instances, 128 user edges and
small source and destination units. Inline assembly, explicit linkage
and `#[inline(never)]` on the imported function exclude this path.

Use `SKYFORGE_CGU_GROUPS=caller` for the previous grouping policy or
`imports` to test eager grouping from the first build. A value of
`SKYFORGE_FUNCTIONS=0` disables both the new merge and dedicated
function units. See the [cross-crate itoa measurements](results/rc2/compiler.md#one-generic-definition-and-one-caller-unit).

In optimized incremental builds the prepared driver can give edited
functions dedicated codegen units before rustc internalizes symbols. Each
definition's generic instances move together. A second edit in the same
original unit can earn a separate slot without evicting the first.
The [partition hook](../patches/rustc/families.rs) checks for a changed
optimized MIR node, follows rustc's inline edges on both sides of the
split and preserves the unit name across edits using the definition hash.
The default threshold for a new placement is 64 other roots. Existing
placements have priority. Up to four spare units can be used. When the
partition is full, the driver usually grows by one placement per edit.
Two changed local definitions in the same large primary unit can share
that first rebuild. Where merges are required, the dedicated budget is
at most a quarter of the original limit, capped at four. This preserves
established objects as modules are added or removed. The driver stays
within rustc's requested limit. Placement includes the consumer crate and
original unit so separate instantiations of a trait default do not collide.

The previous name is only a placement hint. Rustc validates the current
dependencies and LLVM checks ThinLTO imports. The first split costs extra
work and edits to inlined code can still invalidate consumers. Use
`SKYFORGE_FUNCTIONS=0` to disable splitting or `1` to try smaller units.
Run `python tools/check_functions.py --units 8` for the saturated case and
`--units 32` for the spare case. Each test runs the resulting executable,
edits a neighbor and checks object identity, timestamps and contents.
Add `--neighbors` to compare repeated edits in a second function with
the one-slot control (`SKYFORGE_FUNCTIONS=single`).

### Other driver experiments

These experiments require a matching pinned driver and an incremental build. Use separate target directories when comparing modes. Cargo can consider an old output fresh when only driver environment variables change. Keep each history local to one trusted checkout. Outside the prepared partition hook described above, both switches default to off.

* `SKYFORGE_FUNCTIONS=1` wraps the [pinned monomorphization partitioner](https://github.com/rust-lang/rust/blob/d080e7dff1b0fc54541545252818f8cccf995d05/compiler/rustc_monomorphize/src/partitioning.rs). A cold build keeps its normal partition. Once there are work products, a changed optimized MIR node can nominate a local nongeneric function. Its stable definition hash names a dedicated unit. The next compilation reads those names from the previous work-product map to retain placement. Rustc validates dependencies and owns object and bitcode reuse throughout.
* `SKYFORGE_MSVC_INCREMENTAL=1` opts into **development linking** for eligible incremental x64 Windows MSVC executables. Rustc `--test` invocations keep the standard compact link. Set `SKYFORGE_MSVC_INCREMENTAL=force` to include those harnesses when measuring the old behavior. Other compatibility checks still apply. When selected, the driver changes the final link to `/OPT:NOREF,NOICF /INCREMENTAL`. This keeps otherwise unused code and disables identical-code folding. Executable size, addresses, resource use and link success can differ from a normal release build. Validate releases in a clean ordinary Cargo target.

For example, after setup, use a dedicated PowerShell process in a checkout and point the script path at Skyforge.

```powershell
$env:CARGO_INCREMENTAL = "1"
$env:CARGO_TARGET_DIR = "$PWD/target/sf-dev"
$env:SKYFORGE_FUNCTIONS = "1"
$env:SKYFORGE_MSVC_INCREMENTAL = "1"
& C:/path/to/skyforge/tools/skyforge.ps1 { cargo test --release }
```

The partitioner adds at most four units within rustc's codegen-unit budget. It favors retained placements and leaves the entry point and explicit linkage alone. Each selected root can bring up to 16 local dependencies. It follows rustc's used-item edges to replicate private inline copies and restores hidden external linkage for internalized functions that now have callers across units. Unsupported edges, coverage, sanitizers, PGO and linker-plugin LTO skip the transformation. This rebuilds partition maps in the compiler arena and can increase transient memory. The first split recompiles the original unit. Inlining and ThinLTO can invalidate other units. No additional compiler process or placement database stays resident.

The linker path renames rustc's temporary objects in the same directory
to omit their per-invocation suffix. [MoveFileExW](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-movefileexw)
uses zero flags so it cannot replace an existing name or copy to a new
volume. The original incremental directory and its object names are
untouched. If a name is occupied, the timestamp appears coarse or
future-dated, or the move fails, the compiler keeps its original input.
The driver emits the pinned compiler's x64 COFF undefined-symbol list at
a stable path using the toolchain's object writer.

Native [LINK](https://learn.microsoft.com/en-us/cpp/build/reference/incremental-link-incrementally?view=msvc-170)
owns the private executable, PDB and ILK and decides when to relink
everything. Use a filesystem with reliable timestamps. This trusts native
linker timestamp checks and does not authenticate files. External linker
overrides, most custom arguments, explicit object output and saved
temporaries bypass this path. The Windows manifest switches used by
ripgrep and `/WX` are allowed.

With `SKYFORGE_TRACE=1`, `compact_test=1` records the test bypass. `isolated` and `retained` count placement decisions. `stable_objects` counts paths prepared for LINK. None proves reuse. Run `python tools/rustc.py codegen` to hold old object file identities across alternating edits, execute each new binary, exercise ABI changes and compilation failure, and capture English LINK diagnostics on Windows. An explicit full-link fallback overrides a changed-module report. A missing message is inconclusive.

## Isolated compiler experiments

The [experimental build](tuning.md#rebuild-the-compiler-experiment) has
additional hooks for HIR lowering, graph writes, post-ThinLTO copies,
[function isolation at the unit limit](tuning.md#isolating-one-function-in-a-full-partition)
and stable temporary object paths. It requires the exact pinned x64 MSVC compiler
and trusted private targets. The copy adapter depends on the concrete
LLVM backend constructor, which the builder checks by source hash before
compiling. It delegates the reuse decision to LLVM. Run
`python tools/check_experiment.py` to check the graph encoding, concurrent
invalidation, object identities and bytes, nested and generated Rust
items, diagnostics, symbol linkage, function removal, changes of signature,
switches to stock rustc and occupied directory fallback.
These hooks are excluded from the standard driver and bundle.

### Trying development links on Windows

Use this in a trusted x64 MSVC project when you repeatedly build the
same test target. First run the [session setup](usage.md#repeat-tests-in-a-session)
from the Skyforge checkout. Then build the experiment there.

```powershell
python tools/build_experiment.py --development
python tools/check_experiment.py --development
```

For the persistent driver, build with `python tools/build_experiment.py --bitcode --host-units 1`
after the same session setup. Run the printed driver's sibling launcher
in the project. For example, in a shell with `SKYFORGE_DEVELOPMENT=slots`,
run `skyforge share test --release --frozen --lib --no-run` twice with an
edit in between. Omit `share` for private histories. Omit `--no-run` to run
tests in the foreground. The development target stays separate from the
usual prepared target.

The `slots` preset gives LINK stable input names on the first invocation
and records up to eight independent target receipts per host. A receipt
is invalidated before handing the objects to LINK. A crash, failed link,
stale receipt, occupied alias or conflicting file can cost a full link.
A different host can reuse compiler objects after an idle timeout but
the first link may be full. Each executable retains its own ILK. See the
[restart and recovery checks](results/rc2/compiler.md#incremental-linking-on-windows).

With `slots` and the automatic host, `SKYFORGE_RESUME_LINK=1` can hand
off a target's input history across idle shutdowns. A worker exiting
normally seals its last successful input history against the bytes and
file identities of both the executable and its ILK. A fresh host checks
the seal and consumes the record before reusing the namespace. Ordinary
edits use the temporary receipt. LINK still runs on every dirty build
and can decide to rebuild. The seal covers at most 16 MiB of output per
target. Larger images keep the in-session behavior.

The [saved records](results/rc2/restart.md) use up to 128 files named
`links-XX.sfl` in `%LOCALAPPDATA%/.skyforge/sessions-v2`, about 33 MiB
in total at maximum size. Disabling the switch takes them out of use.
To reset only the link history, stop builds and run
[`skyforge session shutdown`](usage.md#close-idle-sessions).
Check that no sessions were busy before removing only those records.
Shutdown alone preserves the records. The next link after removal
can be full. Keep the session store,
build directories and toolchain trusted. The seal detects accidental
mismatches and does not authenticate a hostile local writer.

From your project, choose `retained` for edits inside existing functions
or `slots` if you often add and remove modules. Only the launcher under
`target/experiment` recognizes this setting.

```powershell
$env:SKYFORGE_DEVELOPMENT = 'retained'
& 'C:/path/to/skyforge/target/experiment/release/skyforge.exe' session test --frozen --release --lib --no-run
```

Press Enter after an edit or type `q` to stop. Omit `--no-run` to execute
the tests. Neither setting changes test selection. The first command
can build dependencies. Subsequent commands use the same validated
Cargo graph when possible. To stop selecting this preset in the current
shell, run `Remove-Item Env:SKYFORGE_DEVELOPMENT`.

Both presets enable the [experimental compiler options](scaling.md#retained-objects-and-stable-linker-filenames)
for test executables without the benchmark's profiling or tracing.
Build scripts and helper programs keep their usual link settings.
Cargo resolves the configured target directory first. Each checkout
keeps its own outputs in a separate `skyforge-dev` subtree there.

On local NTFS with Rust 1.100.1, the `--development` build enables
guarded reads of the dependency graph, query cache and sysroot metadata
for both presets. It batches and streams validation for large dependency
sets. Both can [keep the first cached object in place](tuning.md#keeping-the-first-cached-object-in-place).
The separate graph delta experiment is off.

With `retained`, eligible one-shot compilers can
[reuse the filenames in a retired checkpoint](tuning.md#keeping-validated-names-on-full-saves)
when saving another one. With `slots`, put the temporary directory
and target on the same NTFS volume for hardlink reuse. This preset
keeps a separate journal and skips checkpoint rotation.

Keep the target path short. The [compact filenames](tuning.md#keeping-linker-inputs-on-longer-paths)
can fit an output directory of up to 175 UTF-16 code units for the
measured crate. A longer crate name or directory can still force
ordinary temporary names and full saves. Rerun session setup if
upgrading an older installation.

**Use ordinary Cargo for release validation.** Eligible test executables
use incremental Microsoft linking with dead-code removal and identical-code
folding disabled. This increases executable and linker database sizes.
Unsupported targets can use the regular compiler and linker paths.
The normal session launcher and installed toolchain are unchanged.

## Reusable test runtime on Linux

For the x86-64 GNU/Linux driver, prepare the matching runtime in a
trusted installation. Use the printed driver path for a different build.

```sh
python3 tools/link_runtime.py --driver target/experiment/release/skyforge-rustc
python3 tools/link_checks.py --driver target/experiment/release/skyforge-rustc --gnu-tools
```

Set `SKYFORGE_TEST_RUNTIME=1` for a prepared development test build.
The linker can bind a prelinked copy of libtest and its standard library
dependencies. Each executable loads the private library from its own
directory through an `$ORIGIN` dependency. Preserve both files. This
changes deployment, image layout and dynamic loading. The project still
links a new executable on each dirty build. No ELF image is edited in
place. Unsupported dependency graphs and custom allocators keep normal
linkage. Changing the mode or removing the library invalidates the
participating build. Keep the installation, target directory and shared
library trusted.

On a system using the host GCC, `SKYFORGE_GNU_TOOLS=1` can separately
avoid long [collect2 tool searches](https://github.com/gcc-mirror/gcc/blob/releases/gcc-15/gcc/collect2.cc#L1042-L1068).
The [driver](../driver/src/gnu_tools.rs) checks the selected compiler
and host tools, then passes an exclusive temporary prefix with aliases
for GNU nm and strip. It leaves the process PATH untouched. Command-line
linker overrides, cross-target links and nonstandard compilers bypass
this optimization. The [Linux measurements](results/rc2/compiler.md#linux-link-cost)
show why the savings depend on PATH. Both settings are opt-in.

A separate [partial link experiment](results/rc2/elf.md) combined 82
unchanged ripgrep objects into two relocatable inputs. Validation cost
more than the final link saved. It runs only in the profiling tool.

## Reusable Windows test runtime

For incremental x64 Windows MSVC tests, `SKYFORGE_TEST_RUNTIME=1` moves the matching Rust standard library and test harness into a prelinked DLL. Each edit still builds the project's executable. Cargo launches a fresh process with the usual test arguments, environment and working directory every time. There is no test result cache.

Run the setup commands in Skyforge. The stable `session-setup` command also prepares the runtime on supported hosts.

```powershell
python tools/rustc.py --stable setup
python tools/link_runtime.py --driver target/stable/release/skyforge-rustc.exe
```

Use a dedicated development target in the project.

```powershell
$env:CARGO_INCREMENTAL = "1"
$env:CARGO_TARGET_DIR = "$PWD/target/sf-runtime"
$env:SKYFORGE_TEST_RUNTIME = "1"
& C:/path/to/skyforge/tools/skyforge.ps1 -StableNative { cargo test --release }
```

[Setup](../tools/link_runtime.py) scopes private `libtest` access to a fixed helper crate. Keep the driver, its runtime directory and build outputs trusted. The [driver](../driver/src/link_runtime.rs) checks the compiler identity and SHA-256 manifest, then installs a private copy beside the executable. Cargo tracks that DLL and the two mode switches for participating harnesses. Removing the DLL or unsetting the runtime switch triggers a rebuild. Enabling the mode on an already fresh target may require a source edit.

The driver starts with rustc's checked dependency plan. It selects the DLL only when its dependencies match the static graph and the program uses the default allocator. Custom allocators, including those in dependencies, keep static linkage. Unsupported configurations and conflicting files bypass the split. Dynamic loading can change image layout, stack traces and startup cost. Validate releases with ordinary Cargo in a clean target.

Keep the compact link for normal experiments. Adding `SKYFORGE_MSVC_INCREMENTAL=force` also asks LINK to update the executable. The [import hook](../driver/src/link_import.rs) gives the pinned standard library's single indirect `ProcessPrng` import a stable path. Different imports or a conflicting library retain rustc's own handling. With tracing enabled, `test_runtime shared=1` indicates the selected dependency plan and `stable_import=1` indicates the stable path. LINK can still choose a full link.

Run `python tools/link_checks.py --driver target/stable/release/skyforge-rustc.exe --incremental` for alternating warm edits, native LINK diagnostics, allocator checks, failed and ignored tests, missing files and restoration of ordinary Cargo. The JSON lines report the executable size separately from the shared DLL. Wall time includes Cargo and test execution. The link timer covers the driver's backend link call.
