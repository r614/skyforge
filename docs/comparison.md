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
