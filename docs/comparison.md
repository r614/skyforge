# Cargo, sccache and Skyforge on Windows

## Workload and controls

The large workload builds [Cargo 1.100.1](https://github.com/rust-lang/cargo/tree/3acc79c0c841844675bc53a605922dbfc441e750)
from its upstream sources. The repository has 345,062 lines of Rust, including
107,501 under `src/`. The build selects a subset of those files. We run
`cargo test --release --offline --locked -p cargo --lib`. This selects
186 upstream tests and one added check. It excludes Cargo's integration suite.
Each copy changes the answer for one sentinel input in the edit-distance
function. The added test reads the expected answer from disk, so a stale
executable or a result from another copy fails.

The machine runs Windows 11 on an i9-12900K with 24 logical processors
and 32 GB of RAM. The tools are Rust and Cargo 1.100.1, sccache 0.18.0 and
Skyforge at `c5651a0`. [Reproduction commands](oss.md#cargo-sccache-and-skyforge)
and the raw results include pinned revisions and executable hashes.

Each mode starts with one cold build, followed by three simultaneous copies
with fresh targets and different edits. The copies then keep their targets
for two rounds of edits and unchanged test reruns. Three independent repeats
rotate the order of the modes. Each table reports the median time until
**all** commands in a wave finish, with three samples for cold and fresh
builds and six for edits and reruns. Every test runs again each time.

CPU seconds are aggregate Windows Job Object measurements. Peak private
memory is the median of each wave's largest sampled sum across child
processes. It includes any running cache server for that mode. Sampling
can miss brief peaks. Dependency downloads and cache server startup are
outside the timer. No run flushes the OS filesystem cache.

## Cargo with ordinary release settings

| Mode | Cold, 1 copy | Fresh, 3 copies | Edit, 3 copies | Rerun, 3 copies |
| --- | ---: | ---: | ---: | ---: |
| Cargo | 100.54 s | 244.36 s | 32.85 s | 6.03 s |
| Cargo + sccache | 109.20 s | 284.82 s | 32.97 s | 6.08 s |
| Skyforge scheduling | 117.16 s | 278.69 s | 33.43 s | 6.12 s |

| Mode | Fresh CPU, s | Fresh peak, GiB | Edit CPU, s | Edit peak, GiB |
| --- | ---: | ---: | ---: | ---: |
| Cargo | 4,629 | 11.37 | 311 | 4.94 |
| Cargo + sccache | 4,912 | 5.93 | 310 | 4.78 |
| Skyforge scheduling | 4,230 | 4.65 | 306 | 5.01 |

Across [144 test commands](results/windows/cargo-release-waves.jsonl),
unrestricted Cargo had the shortest median latency in every phase.
Scheduling three fresh copies reduced peak private memory by 59% and CPU
time by 9%, at a 14% wall-time cost. The memory benefit disappeared once
only the edited crate needed recompilation.

### Why the dependency cache missed

With the stock wrapper, all 2,907 cacheable requests in the fresh-copy
waves missed. The 18 edited test targets were classified as uncacheable.
The cold seed wrote 323 objects per repeat. Its three failed compiler
requests were feature probes by proc-macro2, thiserror and anyhow. A
separate diagnostic run traced all three to rustc error E0554 on stable.
The builds and tests succeeded. There were no cache read or write errors.

[Cargo's checked-in configuration](https://github.com/rust-lang/cargo/blob/3acc79c0c841844675bc53a605922dbfc441e750/.cargo/config.toml#L8-L11)
sets `CARGO_RUSTC_CURRENT_DIR` relative to each checkout.
[sccache's Rust key](https://github.com/mozilla/sccache/blob/v0.18.0/src/compiler/rust.rs#L1486-L1525)
includes that variable. To isolate its effect, `python tools/cache_probe.py`
builds just the registry dependency `cfg-if` five times with a clean target
and one private sccache server.

| Directory setting | Copy A | Copy B | Copy A rebuilt |
| --- | --- | --- | --- |
| Project default | Miss | Miss | Hit |
| Same directory in both copies | Miss | Hit | — |

The [probe](results/windows/cargo-sccache-probe.jsonl) shows the variable
alone can prevent a hit for this dependency. A crate can observe the
variable during compilation. All timed builds keep the upstream setting.

## Where the repeated work went

In the [initial incremental comparison](results/windows/cargo-incremental-before.jsonl)
at `c5651a0`, all six modes used `CARGO_BUILD_INCREMENTAL=true`. Each
mode ran one seed build, one wave of three new copies and two rounds of
edits and reruns. This diagnostic used short checkout paths on Windows
because sccache's expanded rustc command for gix overflowed at longer
paths. There were 96 successful commands. A single fresh wave gives
little information about run-to-run variation.

| Initial implementation | Fresh wall, s | CPU, s | Peak private, GiB |
| --- | ---: | ---: | ---: |
| Cargo | 249.53 | 4,705 | 11.18 |
| Cargo + sccache | 278.99 | 4,989 | 6.45 |
| Skyforge scheduling | 282.71 | 4,318 | 4.53 |
| Skyforge share | 274.18 | 4,213 | 4.64 |
| Skyforge session | 272.74 | 4,435 | 4.36 |
| Skyforge session + sccache | 299.39 | 4,924 | 4.34 |

* The share store recorded 996 hard links to baseline objects in nine
  local helper libraries. The primary Cargo test crate's incremental
  history stayed in each private target. Cargo used an argument file for
  its long command, hiding the incremental option from the old wrapper.
* The original session dispatched 370 compiler commands per fresh copy.
  Registry libraries still built independently. Both sccache modes
  recorded 942 misses and zero hits in the fresh wave.
* During the first ordinary Cargo edit, the first compilation message
  arrived about 11 s after launch in all three copies. The later edit
  started compiling much sooner. This makes a two-edit median a weak
  basis for estimating a steady-state speedup.

The [upstream retry test](https://github.com/rust-lang/cargo/blob/3acc79c0c841844675bc53a605922dbfc441e750/src/util/network/retry.rs#L281-L307)
uses the production retry logic, including two sleeps and randomized
backoff. The observed interval from the test count to the final result
was typically 4–5 s. This time remains in the end-to-end measurements.

## What still costs CPU after reuse

Each row shows a single Windows x64 run at `a17eac1`. The seed and fresh
copy each had a private target and a separate foreground session. All 187
test outcomes matched. CPU totals come from Windows Job Objects.

| Foreground session | Seed wall, s | Fresh wall, s | Fresh CPU, s | Fresh reuse |
| --- | ---: | ---: | ---: | --- |
| [Skyforge](results/windows/cargo-cpu-session.jsonl) | 112.43 | 94.92 | 1,204 | 176 of 235 registry candidates restored |
| [With sccache](results/windows/cargo-cpu-default-cache.jsonl) | 116.19 | 95.87 | 1,196 | 220 Rust hits |
| [With sccache and explicit MSVC](results/windows/cargo-cpu-msvc-cache.jsonl) | 135.24 | 89.11 | 1,088 | 220 Rust and 436 native hits |

In the first row the sampler accounted for 99.2% of fresh CPU time.
Rust compilers used 755 s, including 77 s for `gix`. The C compiler used
402 s. The next edit used only 5.6 CPU seconds in 9.4 s of wall time,
including 4.4 s inside the test harness.

Both sccache runs used the same x64 Developer Shell. With `--msvc-cc`,
sampled `cl.exe` CPU fell from 410 to 219 s while sccache rose from 28 to
105 s. Sampling misses short processes. The faster fresh build did not
recover the extra seed time with just one copy.

The [eight-job run](results/windows/cargo-cpu-scheduled8.jsonl) used three
concurrent sessions with eight Cargo jobs each. They restored 528 libraries
in 251.71 s of fresh-build wall time, using 3,833 CPU-seconds. This separate
run cannot isolate the job limit's effect. Both warm edit waves reused all
three graphs and finished in 10.35 and 10.61 s. Reruns with zero compiler
dispatches still took 5.42 and 5.19 s, largely due to the retry test.

The [16-unit probe](results/windows/registry-cgu-probe.jsonl) checks object
file identity. Changing the output directory left all 16 codegen units
green in rustc's dependency graph, yet preserved zero objects. Keeping
the directory reused all 16. Changing the procedural macro input
preserved 15. The probe checked the macro's side effect and the
consumer's output on every step.

Follow the [setup instructions](oss.md#cargo-sccache-and-skyforge) with
`psutil==7.1.3`. Run `python tools/compare.py cargo --profile incremental --cold 1 --repeats 1 --scratch-dir $HOME --cpu-profile --agents 1 --rounds 1 --modes session`.
For the two cache runs replace `session` with `session-cache`, adding
`--msvc-cc` only on the second. For the scheduling run use `--agents 3 --rounds 2 --modes session --session-jobs 8`.
Run `python tools/registry_codegen.py` separately.
