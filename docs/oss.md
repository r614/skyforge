# Reproducing the benchmarks

## Cargo, sccache and Skyforge

Use Python 3.10+, Git, rustup, a host linker and sccache 0.18.0 on PATH.
The [workloads](#workloads) execute upstream build scripts and tests with
your permissions. These commands use PowerShell 7 and the prepared 1.100.1
toolchain. Run from the Skyforge checkout on an otherwise idle machine.
The Cargo workload builds **upstream Cargo itself** as the code under test.

```powershell
rustup toolchain install 1.100.1 --profile minimal --component rustc-dev
python tools/rustc.py --stable session-setup
python tools/compare.py cargo --profile release --agents 3 --cold 1 --rounds 2 --repeats 3 > cargo-release.jsonl
python tools/compare.py cargo --profile incremental --agents 3 --cold 1 --rounds 2 --repeats 3 > cargo-incremental.jsonl
python tools/latency.py --table cargo-release.jsonl cargo-incremental.jsonl
```

Use `ripgrep` in place of `cargo` to run the same comparison on the rg binary.
For a quick check use `python tools/compare.py itoa --agents 1 --rounds 1`.
Budget space for `(cold + agents) × modes` release targets at a time, plus
registry sources, object caches and shared incremental storage. On Windows,
comparisons including `session-cache` put all disposable checkouts directly
under your home directory. The shorter paths help sccache stay within the
Windows command length limit when compiling Cargo's gix dependency. Use
`--scratch-dir PATH` to choose a shorter writable parent on the same volume.
The runner removes the temporary directories on exit.

| Mode | Command or configuration |
| --- | --- |
| cargo | Unrestricted `cargo test` |
| sccache | The same Cargo command with `RUSTC_WRAPPER=sccache` |
| skyforge | `skyforge test` with default scheduling |
| share | `skyforge share test` with the copies listed in `SKYFORGE_COPIES` |
| session | `skyforge session test` with one foreground session per copy |
| session-cache | The same session command with `RUSTC_WRAPPER=sccache` |
| share-cache | The same share command with `RUSTC_WRAPPER=sccache`, selectable with `--modes` |

`release` runs the first three modes using the project's release defaults.
`incremental` runs the first six with `CARGO_BUILD_INCREMENTAL=true` for
every mode. Both use `--release --offline --locked` and the same upstream
test selection. To compare a subset, pass e.g. `--modes cargo sccache session`.
Keep each invocation in a separate file. The summary checks for missing
trials. The table reports medians for time and memory, and totals for cache
hits and misses. Omit `--table` for JSON Lines with speedups against Cargo
within the same file, per-command percentiles and more detail.

For a separate diagnostic on Windows, install `psutil==7.1.3` into a
Python virtual environment and add `--cpu-profile`. The raw
`observed_cpu_us` map groups sampled CPU counters by executable and
Rust crate. Very short children can escape the sampler. It also misses
the interval between the last sample and exit. Use Job Object totals
for comparisons. Profiling adds overhead and is off by default.

To test native caching separately, run the same comparison in an x64
Visual Studio Developer Shell with `--msvc-cc`. This sets
`CC_x86_64_pc_windows_msvc` and `CXX_x86_64_pc_windows_msvc` to that
shell's absolute `cl.exe` path in **every** mode. It rejects existing
compiler overrides. The pinned [cc crate](https://docs.rs/cc/1.4.3/src/cc/lib.rs.html#3208-3319)
can pass an explicit compiler through the configured sccache wrapper.
Separate `rust_cache_hits` and `nonrust_cache_hits` counters distinguish
Rust reuse from other compiler requests. Ordinary comparisons leave
compiler detection alone.

Use `--session-jobs N` for a scheduling experiment. This sets
`CARGO_BUILD_JOBS` inside the session modes only. It also controls
the jobserver shared by Cargo and participating build scripts. The
Cargo and sccache baselines retain their normal concurrency.

Each repeat rotates the starting mode and creates separate copies with
ordinary private target directories. Downloads, edits and server startup
are outside the wall timer. Each sccache mode starts its own local server
with an empty cache. Its start time and counter deltas are recorded separately.
The runner leaves the user's cache alone. The OS filesystem cache stays warm.

1. **Cold** builds and tests the initial copy from scratch.
2. **New** builds other copies concurrently after that seed. Each copy makes
   a different change to the same function. Only modes with a cross-copy
   cache can benefit from the seed's compilation history.
3. **Edit** changes the answer again in each of those now-warm targets.
4. **Unchanged** reruns the same tests in reverse mode order without writing
   source. Each round repeats steps 3 and 4.

The timer includes launching the command or sending the next session request,
compilation, linking and test execution. The test in each executable checks
the current answer from disk. The runner checks for consistent test names
and results, required recompiles on edits and unexpected recompiles on reruns.
On Windows, Job Objects supply CPU and I/O counters. The runner samples
private bytes and summed working sets per mode about every 8 ms. A short
peak can fall between samples. The timings include the slowest test process
in each concurrent wave. `test_body_ms` summarizes the longest observed
libtest interval per wave, from the test count to the final result.

To isolate the effect of Cargo's checkout-relative environment variable,
run `python tools/cache_probe.py`. This separate diagnostic builds only
`cfg-if` in two copies, cleaning the target before each invocation.
It changes `CARGO_RUSTC_CURRENT_DIR` for its final two builds. The timed
comparison leaves this setting alone.

Use `--no-registry-reuse` to test the same session binaries without the
native registry store or the sccache path optimization. The table's registry
hits count verified library restores. The JSON summary also reports
candidate, publication and wait counts. Each repeat uses a fresh Cargo home.

## Stable Cargo test sessions

These commands use Python 3.10+, Git, rustup and the MSVC toolchain on Windows x64. Run from Skyforge in PowerShell 7. The suite downloads the pinned [public workloads](#workloads) and executes their code with your permissions. Reserve space for one release build per copy per mode. The projects run one at a time. The runner builds and verifies the tooling before timing.

```powershell
rustup toolchain install 1.100.1 --profile minimal --component rustc-dev
python tools/rustc.py --stable session-bench itoa regex ripgrep --agents 3 --rounds 5 --modes cargo graph worker split scheduled link > sessions.jsonl
python tools/latency.py sessions.jsonl
```

To reproduce the final paired comparison use `--rounds 6 --modes cargo split scheduled` instead. The runner also verifies that the stock target's compiler probe cache exists and stays unchanged.

Use `--links N` to vary the global link budget and `--cargo-jobs N` to set Cargo's per-copy job count in the scheduled arm. These switches leave the unrestricted Cargo control unchanged. For example, this runs one targeted comparison.

```powershell
python tools/rustc.py --stable session-bench ripgrep --agents 3 --rounds 6 --links 3 --cargo-jobs 4 --modes cargo scheduled
```

For a short check use `python tools/rustc.py --stable session-bench itoa --agents 1 --rounds 2 --modes cargo scheduled`. On other platforms use `--modes cargo graph worker`. The memory sampler and split runtime are Windows experiments.

| Mode | Repeated command |
| --- | --- |
| cargo | Unrestricted stock Cargo and rustc, fresh command per request |
| graph | Foreground patched Cargo with graph validation and stock rustc |
| worker | Graph plus bounded persistent rustc workers where eligible |
| split | Worker mode with a reusable test runtime for eligible MSVC executables |
| scheduled | The prepared `skyforge session test` command, including normal scheduling with two link slots |
| link | Split plus explicitly requested incremental MSVC linking, unrestricted scheduling |

Each mode starts from independent disposable copies with separate targets. All use `cargo test --release --offline --locked`, release incremental compilation, the same upstream test selection and, by default, no Cargo job cap. Every edited copy changes the same function to a different value. The program reads its expected answer from disk at runtime. The runner rejects a missing compile on edits, a rebuild on unchanged runs, a failed check, different test names or outcomes, and unexpected loss of graph reuse. A compiler worker hit means process reuse only. `runtime_imported` observes an import name in the actual executable. `runtime_same_file` checks the DLL's file identity and timestamp. Neither is a count of reused queries or code generation units.

* Trial −3 primes the independent targets serially. Cold preparation is excluded from warm comparisons. Trial −2 opens each command on a prepared target, including the public launcher's version checks in scheduled mode. Trial −1 warms the edit and rerun paths.
* Each measured round runs one concurrent edit wave for each mode, then unchanged test waves in reverse order. The starting order flips each round. Filesystem edits and post-run executable audits are outside wall timing. The foreground commands receive Enter, read the same environment and have a 600-second benchmark idle timeout. Normal sessions expire after ten seconds.
* Compare median wave wall time separately for `edit` and `unchanged`. The summary computes nearest-rank p50, p95 and p99 across individual commands and checks trial completeness. With 15 observations the two tail percentiles both report the maximum. The optional stage subtractions are hypothetical limits.
* On Windows one Job Object covers each mode's Python worker and descendants from open to shutdown. CPU and I/O transfer deltas include live and exited descendants. A detached coordinator can be outside the job. I/O includes cached and non-disk transfers. The job commit high-water mark is cumulative. For per-wave memory, the harness samples summed private commit and working sets of live children about every 8 ms, excluding the Python worker. Short peaks can be missed. Working sets count shared mappings in every process. Retained values are sampled immediately after the wave, before idle shutdown. Other platforms omit live resource figures.

Run `python tools/check_graph.py target/stable/release/skyforge-cargo.exe` and `python tools/check_session.py target/stable/release/skyforge.exe` after setup to exercise the invalidation and isolation rules without fetching the OSS suite.

## Unrestricted warm Cargo vs the pinned driver

After the [nightly setup](driver.md#nightly-setup), run the following from the Skyforge repository. The LLD modes require Windows MSVC.

```sh
python tools/rustc.py oss itoa regex ripgrep --agents 3 --rounds 3 --modes fresh cargo driver
python tools/rustc.py oss itoa regex ripgrep --agents 3 --rounds 3 --modes cargo driver capped lld lld1 two
python tools/rustc.py oss itoa regex ripgrep --agents 3 --rounds 4 --modes cargo lld-1 lld-4
python tools/rustc.py oss itoa regex ripgrep --agents 3 --rounds 4 --modes no-run list fresh fresh-threads-1 fresh-threads-4 fresh-threads-8
python tools/rustc.py oss itoa regex ripgrep --agents 3 --rounds 4 --modes cargo driver threads-4
python tools/rustc.py oss itoa regex ripgrep --agents 3 --rounds 4 --modes cargo jobs-1 jobs-4 jobs-8
python tools/rustc.py oss itoa regex ripgrep --agents 3 --rounds 4 --modes cargo driver-jobs-4 jobs-4
```

These commands use the pinned public fixtures and runtime checks below. Capture stdout as JSON Lines. Each command creates disposable checkouts and prebuilds each one separately. Exclude negative trials from medians. Trial -2 prepares a checkout and -1 exercises every mode before measurement. The order reverses every round. Each mode keeps the same checkout-local target. Edited waves change a fixed-width literal. All modes enable release incremental compilation. The stock control has no wrapper, scheduler or job limit.

For modes that share a target, the runner primes Cargo's compiler probes with an unchanged no-run invocation before each edit. Dedicated targets keep the same compiler, so the runner reads the probe cache left by the previous build directly. It rejects unexpected rebuilds, missing probe files and changes to the probe cache during timing. The timer excludes this priming, fixture edits and launcher setup. The runner checks test names and outcomes across checkouts and trials. `events_us` gives per-copy timestamps relative to process launch, observed on the merged output stream at Cargo's first Compiling message, Running message, libtest's test count and final result. These are approximate boundaries and include buffering. Discovery and no-run are diagnostic controls only.

| Mode | Compiler and limits |
| --- | --- |
| cargo | Stock pinned rustc |
| fresh | Stock rustc, unchanged sources, fails on Cargo compilation output |
| no-run, list | Unchanged Cargo preparation only, or preparation and libtest discovery |
| fresh-threads-N | Unchanged tests with 1, 4 or 8 test threads |
| threads-N, driver-threads-4 | Edited tests with explicit libtest concurrency |
| jobs-N, driver-jobs-4 | Edited tests with 1, 4 or 8 Cargo jobs per checkout, or four with the driver |
| driver | Skyforge as RUSTC with semantic checkpoints |
| capped, two | Driver with one or two backend jobs |
| lld, lld1 | Driver with bundled rust-lld, default or single-job codegen |
| lld-1, lld-4 | Driver with one or four linker jobs and default codegen |
| trace | Driver with query diagnostics, for inspection only |

Windows runs each wave inside its own Job Object. `tree_cpu_us` covers the benchmark worker and descendants, including Cargo, rustc, linkers and tests. `peak_job_commit_bytes` measures simultaneous committed memory charged to the job, distinct from resident memory. On Unix the runner reports waited child CPU time using getrusage and omits memory. Compare results on the same platform. The driver is opt-in. Changing linkers can change outputs.

For one unchanged checkout per project on Windows with PowerShell 7, run `python tools/rustc.py setup` then `python tools/rustc.py oss itoa regex ripgrep --agents 1 --rounds 4 --launchers`. This measures the entire command from a running shell, including the Python launcher's build and verification steps. These samples report wall time only. Compare `scheduled` (Cargo subcommand lookup) with `direct` (the prepared PowerShell `-ScheduledArgs` path). Both use scheduling. The `prepared` and `python` arms use the driver directly.

## Stable wrapper suite

Use Python 3.9+, Git, rustup and a host linker. The runner downloads pinned
public source and executes its build scripts and tests with your permissions.
Run it on a trusted machine with enough free temporary storage for a release
target per agent plus a baseline. No Python packages are required.

```sh
python tools/benchmark.py --check
python tools/benchmark.py --quick
python tools/benchmark.py
```

The default run builds a release Skyforge executable, runs both synthetic
workloads and tests itoa, regex and ripgrep. It uses three agents and
three warm edits per cohort. The runner selects installed Rust 1.99.0.
It accepts the installed `stable` alias if the rustc release and commit
match the pin and Cargo reports 1.99.0. It never installs a toolchain.
Use `--toolchain NAME` to explicitly choose another installed toolchain.
`--check` prints the tool versions and command plan without building or
fetching. `--quick` runs one agent and one edit on the same-function
synthetic workload and itoa.

```sh
python tools/benchmark.py --suite synthetic --agents 3 --edits 3 --repeat 3
python tools/benchmark.py --suite oss --projects regex ripgrep --agents 3
python tools/benchmark.py --full --out results
```

`--full` compares vanilla Cargo, independent incremental Cargo, scheduling
only, initially cold sharing and seeded sharing for 1, 2, 3, 4, 8, 16 and 32
synthetic agents. It keeps the OSS projects at three agents. Add
`--sccache` to include a synthetic sccache trial using the installed executable
and its existing cache. The default and quick presets compare scheduling and
seeded sharing. A comma-separated `--agents` override applies to **both**
suites. High counts can require considerable RAM and disk.

Each run creates a new directory under `target/benchmarks` or at `--out`.
`manifest.json` records the machine, compiler, Git revision, dirty state,
binary digest, commands and completed files. The numbered `.txt` files
contain raw synthetic output. The `.jsonl` files contain OSS results and
`.stderr` files retain diagnostics. A failed trial can leave partial files.
The generated `summary.md` reports median seconds across completed trials,
pooling all warm edits within each workload, mode and concurrency level.
Check the manifest's `completed` list before comparing results.

The single entry point clears inherited wrapper, Cargo profile, target,
Skyforge and Rust flag overrides. It uses `target/benchmark-cargo` as a
separate Cargo home and keeps registry downloads there across runs.
Host linker settings and ancestor Cargo configuration can still affect
reproducibility. Synthetic tests use 64 codegen units, eight compiler slots
and eight executable slots. The OSS tests retain upstream release settings
and use the limits below.

## Running the OSS suite separately

For a custom Skyforge executable or concurrency limits, the lower-level
runner uses the active Cargo toolchain and normal Cargo home.

```sh
cargo build --release --locked
python tools/oss.py itoa regex ripgrep --prepare
python tools/oss.py itoa regex ripgrep > results.jsonl
```

On Windows, use `py -3` if `python` is unavailable. For a short smoke test
run `python tools/oss.py itoa --agents 1 --edits 1`. Use `--binary PATH`
to test another Skyforge executable. Use `--mode scheduled` or
`--mode share` separately to alternate order across trials.

## Workloads

| Project | Release and pinned source | Cargo test selection | Edited behavior |
| --- | --- | --- | --- |
| itoa | [1.0.15](https://github.com/dtolnay/itoa/tree/e2766b868e4ac1ae2bf5bea1ac43d4c0da23b899) | `--test test` | Format a sentinel integer as an agent-specific value. |
| regex | [1.11.1](https://github.com/rust-lang/regex/tree/9870c06e6c772daaad7ab612faab29130753e41c) | `--test integration` | Compile a sentinel pattern into an anchored expression for the agent's value. |
| ripgrep | [14.1.1](https://github.com/BurntSushi/ripgrep/tree/4649aa9700619f94cf9c66876e9549d83420e16c) | `--bin rg` | Change the suffix of the short version string. |
| Cargo | [1.100.1](https://github.com/rust-lang/cargo/tree/3acc79c0c841844675bc53a605922dbfc441e750) | `-p cargo --lib` | Return a different edit distance for a sentinel input. |

These are targeted upstream test binaries. The largest dependency graph need
not be the slowest build. Each mode gets a temporary Git repository, detached
worktrees and a dedicated scheduler port. The runner verifies the commit,
installs the same lockfile in every tree and calls `cargo fetch --locked`.
Ripgrep and Cargo supply their lockfiles. The other two projects omit theirs, so
[`tools/locks`](../tools/locks) contains resolutions generated with Cargo 1.99.0.
`--prepare` exercises checkout, fetching, edit location checks and test injection
without compiling. Setup and cleanup happen outside the timed waves.

## Measurement protocol

Both modes use release tests with `--offline --locked`, incremental compilation,
eight compiler slots, two executable slots and eight Cargo jobs by default.
Change the limits with `--jobs` and `--links`. Scheduled mode retains independent
incremental state. Share mode uses `cargo skyforge share`. Both start with
a timed single baseline build so that the first agent wave sees a running
coordinator in either mode. Only share can reuse that baseline. All worktrees
already exist when the baseline compiles. This measures fresh targets with a
stable set of checkout paths.

The default cohort has three agents. Edit 0 starts all of them with empty
targets. Edits 1 through 3 keep each agent's target and change a fixed-width
literal in one existing function. Set `--agents` from 1 to 32 and `--edits`
from 0 to 1000. The same edits run in both modes. Every test binary includes
an extra test that reads its expected value from disk at runtime. Any failed
test, missing oracle, missing upstream test or detected scheduler fallback
invalidates the run. Each tree is disposable. No original checkout is edited.

## Reading the JSON Lines output

* Each mode begins with toolchain and executable identification, source
  revision, lockfile digest and concurrency settings.
* `wall_us` includes process launch, Cargo, compilation and test execution.
  `agent_us` lists per-worktree elapsed times in index order. Latency
  percentiles use the nearest rank. With three agents, p95 and p99 both
  report the slowest agent. Keep the seed cost separate or include it in
  both totals when evaluating the whole workflow.
* `grants` counts scheduler admissions. Cargo can replay old diagnostics for
  fresh dependencies. The runner filters by wave tag when available and
  omits trace totals when record counts differ from the broker's grant
  delta. `candidates` counts possible histories.
  It cannot establish compiler acceptance or reused work. `admission_us`
  and `child_us` sum wrapper admission and immediate-child elapsed times.
  On Windows, `cpu_us`, `io_read_bytes` and `io_write_bytes` sum those child
  counters. Process I/O includes cached and non-disk transfers.
  `peak_ws_bytes` is the largest individual peak working set. These metrics
  exclude descendant linkers, Cargo, the coordinator and test executables.
* `footprint` covers the baseline and agent targets plus the shared Git
  store. Logical bytes count paths and unique bytes count distinct file IDs.
  Share mode also records `store` from `cargo skyforge stats`, including
  allocated file bytes. Directory metadata and filesystem extent sharing
  can affect physical space.

For credible comparisons, keep the host and toolchain fixed, repeat in both
orders and avoid other builds during a run. Registry downloads are excluded
but registry dependencies still compile into private targets. Filesystem and
OS caches remain warm across trials. The runner clears inherited wrapper and
target overrides. User Cargo config and target-specific settings may still
affect compilation.


## Focused diagnostics

* `python tools/probe.py` runs a generated compiler-only test with and without
  worktree-relative output directories. Use the same rustc as the main suite.
  Only this diagnostic subprocess requests unstable flags.
* `python tools/startup.py PATH_TO_BINARY [OTHER_BINARY]` compares repeated
  small edits with fresh and running coordinators. Each pair gets a new port,
  reuses the same disk history and verifies the executable. Exclude trial zero
  when comparing warm histories. A one-second idle setting permits quick
  cleanup. Admission time includes launch, handshake and any queueing.

## Focused native-code experiments

```sh
python tools/rustc.py codegen
python tools/rustc.py startup --rounds 3
python tools/rustc.py oss ripgrep --agents 3 --rounds 6 --modes cargo combined compact
```

The first command checks native reuse and policy transitions. The second is a Windows diagnostic for pinned ripgrep. It asks Cargo for the new harness with `--no-run --message-format=json`, executes the exact artifact twice and compares all 115 test outcomes including the checkout oracle. It runs compact, forced incremental and compact blocks with one initial warmup each. Times cover the Python process launch call, time to the libtest count and remaining execution through exit. These direct invocations omit Cargo's runner setup. A separate unchanged Cargo pass reports the first compiler cache hit, feature resolution log and fingerprint log where available, relative to Cargo's own clock.

The third command measures end-to-end Cargo tests. `combined` uses function isolation and forces incremental MSVC links on test harnesses. `compact` uses the same driver with the new test bypass. Use `functions` for isolated functions alone and `msvc` for forced incremental linking alone. Linker modes are development-only and require x64 Windows MSVC. See the [driver constraints](driver.md#function-level-reuse-and-incremental-linking).

Selecting any of these three modes creates a separate set of temporary local clones per mode from a single pinned checkout. This preserves each compiler partition and each executable's native linker history across waves. Every mode receives the same edit for a given trial and checkout. Trial -2 seeds each copy serially. Trial -1 exercises the first edit and counts function object files and ILK databases after timing. Those counts establish availability only. Compare trials 0 and later. The benchmark leaves tracing off for these modes.

## Comparing warm edits

Build the two revisions in release mode and save each executable under a
separate path. Use the same Rust toolchain for both. From the new revision run

```sh
python tools/warm.py PATH_TO_OLD_BINARY PATH_TO_NEW_BINARY
python tools/warm.py PATH_TO_OLD_BINARY PATH_TO_NEW_BINARY --profile
```

This synthetic test rotates through all six orders of scheduling alone,
the old shared build and the new shared build. It uses three copies by
default and checks all 49 tests after each edit. The first two rounds
(trials -2 and -1) warm both targets. Shared trials use the same history
when comparing compatible versions. The scheduled control uses the new
binary and its own target. Each timed wave includes Cargo and tests.
`--rounds` defaults to six. Multiples of six keep the orders balanced.

The optional `--profile` enables unstable rustc phase timings for this
temporary fixture only. The phases can overlap. Keep those runs separate
from normal latency comparisons. On Windows MSVC, `--lld` selects
`-Clinker=rust-lld` for all three cases. It does not change project files.
