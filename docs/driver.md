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
the publication guard for one compilation only. A failed compilation
cannot refresh the baseline. Each new invocation still runs Cargo's
freshness checks and rustc's own dependency validation.

Cargo normally isolates prepared builds with a hash of the absolute
manifest path. That can also change `--out-dir` across copies and invalidate
every native unit. For the private `target/skyforge` directory, the
[Cargo overlay](../patches/cargo/stable/mod.rs) can use the manifest path
relative to the checkout. A newly created directory records a 32-byte
digest of its absolute manifest. A missing or mismatched owner in an
existing directory selects the original isolated path. The marker handles
accidental moves and copies. It does not protect against a malicious writer.

`python tools/check_persistent.py --shared-only` uses two disposable copies
with divergent source and embedded files. It checks per-copy executable
results, baseline object identity and content, session reuse, owner mismatch
and a subsequent compile error.

Use `--shared-only --race` to launch both cold requests together, then
edit both copies at once. Only the pinned driver is eligible to hard-link
finalized pre-LTO inputs on Linux or local NTFS. In
[rustc 1.100.1](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/back/write.rs#L837-L868)
changed modules are written into a fresh directory. Only
[cached modules](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/back/write.rs#L2254-L2287)
link from the previous directory. Earlier compiler layouts can truncate
bitcode in place. The regular wrapper still makes a private copy or reflink.
The rolling store keeps metadata and lock files private in both cases.
`skyforge stats` reports bitcode separately from objects. It counts
baseline links in each newest finalized session.

For memory-constrained workloads, `SKYFORGE_TRIM_WORKERS=1` asks worker
allocators to release unused pages between compiles. It uses
[HeapOptimizeResources](https://learn.microsoft.com/en-us/windows/win32/api/heapapi/nf-heapapi-heapsetinformation)
on Windows or [malloc_trim](https://man7.org/linux/man-pages/man3/malloc_trim.3.html)
on glibc Linux. This is opt-in because repopulating pages can slow later edits.

## Reusing registry libraries

After Cargo selects dirty units, the [executor](../patches/cargo/stable/executor.rs)
can share work for crates.io libraries in validated, locked and offline sessions.
It excludes local packages, build script targets, custom compiler flags,
procedural macros and their consumers. Every graph variant of a candidate
package, target and compile mode must qualify. The launcher and prepared
compiler must support the same protocol. `SKYFORGE_REGISTRY_REUSE=0` disables
both optimizations below for comparison.

* With **sccache 0.18.0**, Cargo's own checkout-relative
  `CARGO_RUSTC_CURRENT_DIR` can cause misses for every dependency. The
  [driver](../driver/src/registry.rs) receives this value separately and
  restores it before both dependency discovery and compilation. If Rust code
  reads it through `env!` or `option_env!`, [sccache hashes the reported
  dependency](https://github.com/mozilla/sccache/blob/v0.18.0/src/compiler/rust.rs#L1486-L1525).
  The session counts forwarded variables as `cache_paths`. Only sccache
  reports the resulting hits.
* Without a wrapper, the [local store](../patches/cargo/stable/registry.rs)
  accepts a subset of release libraries. Its key includes compiler and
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

The pool targets incremental Cargo JSON invocations. Build scripts, known consumers of procedural macros and unsupported commands use the ordinary execution path. Rustc [keeps loaded procedural macro libraries mapped](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_metadata/src/host_dylib.rs). If the driver sees a macro-only dependency after analysis, including a transitive one, it finishes that request and retires. Recheck these assumptions before supporting a new compiler revision.

Eligible commands get stable slots for the lifetime of a validated graph. The pool prioritizes a primary library consumed by tests, then test binaries. Other units use ordinary compiler invocations. A busy slot does not block another compilation. Each worker handles up to 32 requests. Ending the session closes the workers' input pipes.

After a successful compilation a worker exits if its memory measurement failed or exceeded its retention limit. Windows counts up to 64 MiB of private commit. Linux counts up to 64 MiB of anonymous resident memory plus swap (`RssAnon` and `VmSwap` in `/proc/self/status`). This excludes file-backed pages of rustc and LLVM that multiple workers can map. Other hosts use 128 MiB of RSS. These are per-worker limits between requests. Active compilations can allocate more. With `SKYFORGE_SESSION_TRACE=1` Cargo reports retirement, changed commands and unavailable workers separately.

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

## Function-level reuse and incremental linking

### Isolating an edited function

In optimized incremental test sessions the prepared driver can give edited
functions dedicated codegen units before rustc internalizes symbols. Each
definition's generic instances move together. A second edit in the same
original unit can earn a separate slot without evicting the first.
The [partition hook](../patches/rustc/families.rs) checks for a changed
optimized MIR node, follows rustc's inline edges on both sides of the
split and preserves the unit name across edits using the definition hash.
The default threshold for a new placement is 64 other roots. The driver
considers one new definition per original unit per revision, retaining
existing placements first. It uses up to four spare units. When full,
it can merge one additional pair of groups per revision, reserving at
most a quarter of the total budget and at most four units. The total
stays within rustc's requested limit.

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
