# Experimental rustc driver

The [launcher](../tools/rustc.py) builds both executables in a separate target directory and verifies the driver version and sysroot against nightly-2026-09-28. It intentionally selects that toolchain even in a project with a toolchain override. See the [setup commands](../README.md#experimental-rustc-integration). Use Python 3.9+ and rustup.

## Execution

Cargo uses the driver as RUSTC and the ordinary Skyforge wrapper for scheduling. The wrapper still owns baseline publication, cleanup and the compiler lease. It adds a private argument for direct test and executable invocations. The driver consumes it before calling rustc. Jobs routed through an external wrapper retain whole-job admission.

The driver uses [rustc_driver callbacks](https://rustc-dev-guide.rust-lang.org/rustc-driver/intro.html) and delegates to rustc's [CodegenBackend](https://github.com/rust-lang/rust/blob/d080e7dff1b0fc54541545252818f8cccf995d05/compiler/rustc_codegen_ssa/src/traits/backend.rs). Each compilation gets its own process. No type context or procedural macro process survives the invocation. Only rustc with bundled LLVM has been tested. Explicit custom backends bypass backend instrumentation and acquire the link lease early.

At link entry the driver opens a second socket to the same broker. A phase request counts against the same link budget as a conventional heavy job. It already has a compiler slot and takes priority over new builds to release memory promptly. Disconnect releases the lease. Coordinator failure emits a warning and allows local compilation. Let older coordinators expire before testing. Status grants include phase requests, while active and peak count compiler slots.

`SKYFORGE_BACKEND_JOBS` accepts 1 through 255. It can only lower rustc's backend job count. It applies to all default-backend driver compilations, including cold builds, which may be slower. It leaves frontend, linker, optimization and codegen-unit settings alone. Cargo's jobserver can further restrict concurrency.

## Read a trace

Set `SKYFORGE_TRACE=1`. Cargo may replay old diagnostics. Only interpret these fields for a compiler invocation observed in the same build.

| Field | Interpretation |
| --- | --- |
| admission_us | Time until the wrapper gets its compiler lease, including startup |
| through_expansion_us, analysis_us | Driver start through expansion, then time until analysis completes |
| prior_sessions, previous_products | Previous graph session count and available work products. A cold incremental build reports zeros |
| submit_us, join_us | Time inside codegen submission and completion. Workers can run asynchronously between calls |
| cgus, green_cgus | LLVM partitions and green dependency nodes observed after submission. Recomputed nodes can turn green |
| modules, current_products | Completed modules and current work products at join |
| phase_slot, link_wait_us, link_us | Whether the driver obtained a link lease, time spent acquiring it and time inside the backend link call |

These fields do not count skipped LLVM operations. The store's baseline_links counts file identities. See the [benchmark report](benchmarks.md) for separate CPU measurements.

## Persistent semantic state

The launcher selects `<git-common-dir>/skyforge/semantic` or, outside Git, `<cwd>/target/skyforge/semantic`. To select a different trusted local directory set `SKYFORGE_SEMANTIC_DIR` to an absolute path. An empty value disables publication and restoration. Direct use of the driver without the launcher requires setting this variable. Ordinary stable builds are unchanged.

The pinned driver captures the working directory from rustc's incremental session during analysis. Only after successful compilation does it look up that session's finalized name. It atomically publishes the first matching pair of `dep-graph.bin` and `query-cache.bin` for each tracked compiler options hash. It uses hard links when available and otherwise copies the files. The [pinned compiler](https://github.com/rust-lang/rust/blob/d080e7dff1b0fc54541545252818f8cccf995d05/compiler/rustc_incremental/src/persist/fs.rs) reads old sessions and writes separate new sessions. Recheck this property before changing the pin.

An empty local history gets a private lock file and the matched pair. Existing histories, including full Skyforge baselines, win. The checkpoint omits native objects, bitcode and the work-product index. [Rustc's loader](https://github.com/rust-lang/rust/blob/d080e7dff1b0fc54541545252818f8cccf995d05/compiler/rustc_incremental/src/persist/load.rs) accepts an absent work-product index, checks its own file headers and tracked options, and memory-maps query data. Rustc owns dependency invalidation and diagnostics. No compiler process stays resident. The options hash only routes lookups. Working directories can differ in this hash, so plain Cargo copies may each publish a separate checkpoint. Use share for compatible path mappings.

Treat the directory as trusted compiler state. Never import checkpoints from untrusted checkouts. Publication handles competing writers and incomplete pairs, but arbitrary corruption of rustc's binary formats is outside this protection. There is one baseline per options hash with no global disk quota. Git-backed checkpoints survive cargo clean. Removing the semantic directory while builds are stopped resets them.

With tracing enabled the driver wraps the original query providers and counts actual executions of `typeck_root`, `mir_borrowck` and local `optimized_mir`. The two reports are cumulative observations after analysis and after codegen submission. Do not sum them. The query table size includes loaded entries and excludes queries rustc did not request. These counters never change a query result.

Run `python tools/rustc.py checkpoint` to race two publishers, restore into three concurrent readers, test changed code, verify private history precedence and exercise failure and incomplete-cache paths. The timed comparisons use metadata-only compilation in fresh incremental directories.

On Windows MSVC, `SKYFORGE_RUST_LLD=1` requests the bundled rust-lld when the project has no explicit linker or flavor. `SKYFORGE_LLD_JOBS` optionally caps its parallelism at 1 through 255. Both are experimental. A different linker can change output and compatibility. Use the ordinary toolchain for final validation.
