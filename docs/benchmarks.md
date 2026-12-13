# Skyforge performance log

## Windows 11 · 2026-12-13

The target is 10× lower wall time than concurrent **warm** incremental builds with the same edits, tests and compiler settings. Cold-start wins alone cannot meet it.

### Method

* Intel Core i9-12900K, 24 hardware threads, 32 GB RAM, Windows MSVC, rustc 1.99.0 (b940084d7), Cargo 1.99.0. Skyforge revision `15947fe`. One local run of `python tools/benchmark.py`. See [reproduction instructions](oss.md).
* Three concurrent copies. Both modes built a separate seed, then ran the first wave with fresh Cargo targets, then three localized edits retaining the targets. Scheduling alone used independent incremental histories. Sharing used private histories forked from a previously compiled baseline. The seed cost is separate. Scheduling ran first. OS file caches were not flushed.
* Wall time includes Cargo, linking and tests. Warm values are medians over three waves. CPU is summed Windows user and kernel time for the immediate compiler children in each wave, excluding descendant linkers and tests. The recorded peak working set is the largest single process peak. It cannot establish a change in simultaneous RAM use.
* Synthetic tests use 48 modules and 1,536 arithmetic functions. Each run checks the expected value from a separate file. The divergent workload checks which module changed and that no other copy's edit leaked. The pinned public suites run real upstream tests plus a per-copy runtime assertion.

### Results

| Workload | Copies | Mode | Seed (s) | First (s) | Warm (s) | First CPU (s) | Warm CPU (s) |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| same | 3 | scheduled | 1.990 | 2.170 | 0.864 | 14.812 | 1.672 |
| same | 3 | share | 2.032 | 1.447 | 1.002 | 1.875 | 1.703 |
| divergent | 3 | scheduled | 1.931 | 2.125 | 0.945 | 14.859 | 1.547 |
| divergent | 3 | share | 2.215 | 1.473 | 1.065 | 2.031 | 1.625 |
| itoa | 3 | scheduled | 1.259 | 1.142 | 1.066 | 1.750 | 1.000 |
| itoa | 3 | share | 1.860 | 1.903 | 1.744 | 1.641 | 1.453 |
| regex | 3 | scheduled | 30.613 | 69.601 | 2.465 | 502.125 | 2.656 |
| regex | 3 | share | 21.746 | 32.265 | 2.765 | 275.000 | 2.859 |
| ripgrep | 3 | scheduled | 21.311 | 60.946 | 3.844 | 406.109 | 3.641 |
| ripgrep | 3 | share | 22.704 | 39.640 | 4.247 | 289.938 | 3.688 |

See the [raw wave measurements](results/windows) including per-copy percentiles, admission time, process I/O and the diagnostic traces.

### Interpretation

Sharing reduced the first wave on regex by 54% and ripgrep by 35%. On itoa, the smallest project, it was slower by 0.76 seconds. The median warm wave regressed for all five workloads in this run. For example, regex took 2.765 seconds after sharing versus 2.465 seconds with private incremental builds. This trial does not establish a general warm speedup. One run also cannot isolate OS caching or changes in machine load.

Total distinct file lengths, including all Cargo targets, increased from 1.65 to 1.72 GB for regex and from 1.07 to 1.15 GB for ripgrep. The latest private sessions still shared 1,092 of 1,101 native objects with the regex baseline and 1,128 of 1,134 with ripgrep. Saving object space did not offset the additional snapshot data.

In the same-function synthetic case the first shared wave used 1.875 CPU seconds across the three rustc processes, down from 14.8125 seconds. The largest individual peak working set was 124 MiB versus 142 MiB. The surviving baseline links numbered 183 out of 189 native objects in the newest private sessions. The accounting excludes untouched seed sessions from that ratio. The shared store still used 92.7 MB of allocated file space for 94.6 MB of logical data. Linking objects saves little space when private metadata and bitcode dominate.

Warm builds still pay for compiler startup, macro expansion, incremental validation, changed code generation, metadata serialization, linking and running the test executable. To resolve a 10× difference on the same-function benchmark, the entire warm wave would need to complete in about 86 ms. Profile those stages individually before changing the compiler or linker. Do not infer CPU savings from hard-link counts.

### What caused the original warm regression?

1. At `ffc0d5c`, the single-history implementation crashed on the first shared warm edit with Windows error 1224 while writing a mapped pre-LTO file. With `CARGO_PROFILE_RELEASE_LTO=off` on both sides, independent warm waves took 0.907, 0.903 and 0.950 seconds. Shared waves took 2.023, 2.468 and 1.904 seconds. This is a diagnostic comparison with different LTO settings from the table.
2. A separate instrumented run reported 66 files hard-linked in both cases. One compiler's codegen phase took 67 ms independently and 834 ms with the shared history. Its link phase took 212 and 181 ms respectively. These timings are from one process per mode and can overlap other stages.
3. [rustc's filesystem protocol](https://github.com/rust-lang/rust/blob/1.85.0/compiler/rustc_incremental/src/persist/fs.rs) selects a recently finalized session. [Pre-LTO codegen](https://github.com/rust-lang/rust/blob/1.99.0/compiler/rustc_codegen_ssa/src/back/write.rs#L845-L875) can write bitcode in place. The prototype copies bitcode, lock files and metadata across histories. It links only native objects, which rustc [installs through link or copy](https://github.com/rust-lang/rust/blob/1.99.0/compiler/rustc_incremental/src/persist/work_product.rs) with [replacement of an existing target](https://github.com/rust-lang/rust/blob/1.99.0/compiler/rustc_fs_util/src/lib.rs#L60-L84).
4. Changing the absolute output directory also invalidated code generation in a controlled test, even when the compiler accepted the graph. A Cargo test with 12 small modules retained 0/18 objects across copies with absolute paths and 16/18 with the same output location expressed relative to the compiler working directory. This helps explain why switching histories hurt. Recency alone is an incomplete explanation.

Run `python tools/probe.py` for the isolated compiler experiment. It generates its own Rust source, scopes unstable diagnostics to the probe crate and asserts loading on subsequent compilations. It tracks native object identities separately from session link counts. It disables LTO and does not benchmark Skyforge itself. Production commands require no unstable flags.


### Reducing the cost of returning to a warm checkout

After the table above, revision `8553a24` persisted a small path list per checkout and shortened Windows loopback connection attempts. The coordinator still exits on idle. Its lifetime does not determine how long compiler history survives.

[Startup trials](results/windows/startup.jsonl) used `python tools/startup.py OLD_BINARY NEW_BINARY` on a generated one-test project. Each pair of edits used a new port, then the same live coordinator. Excluding the initial seed and first fork, median admission after a restart fell from 553 ms to 97 ms over three trials. Median admission with the coordinator already running was 2.8 ms before and 2.6 ms after. Compiler times varied substantially between runs. The startup difference does not predict a 5.7� improvement in build time.

The [isolated rustc probe](results/windows/probe.jsonl) accepted the cache in both cross-directory runs. Changing the absolute output path retained 0 of 24 objects. With relative output paths it retained 22 of 24. A subsequent same-directory edit retained 23 of 24 under both configurations.

A follow-up synthetic run on `06d033f` used `python tools/benchmark.py --suite synthetic --agents 3 --edits 3`. The [same-function](results/windows/retained-same.txt) warm median was 1.410 seconds scheduled versus 1.535 seconds shared. The [divergent](results/windows/retained-divergent.txt) warm median was 1.321 versus 1.618 seconds. One scheduled edit took 5.438 seconds. Admission with the coordinator running was only a few milliseconds per process. Persisting the mapping removes one Git invocation, but the timings do not isolate its contribution. The next experiment should measure the gap between total Cargo latency and compiler elapsed time alongside warm linking and query serialization.

### Warm-path follow-up

`tools/warm.py` runs scheduling alone and two shared builds in rotating
order against retained targets. The comparison binary came from `503b7f1`.
The new build checks the existing mapping at a conventional Git checkout
root without starting Git. Both versions use the same on-disk format.
Each run below used three copies, two untimed rounds and six measured rounds.
See the [commands and scope](oss.md#comparing-warm-edits).

The [first run](results/windows/warm-pilot.jsonl) measured median waves of
889 ms scheduled, 1,037 ms shared before and 985 ms shared after. This was
before adding the trace message for cached discovery. Twelve standalone
Git lookups averaged 55 ms. Removing the subprocess accounts for part of
the gap. It cannot explain the extra time inside rustc.

Diagnostic runs with `--profile` showed that two concurrent linkers often
took about 350 ms while one took 140 ms. A test build copying objects
instead of hard-linking them still showed the pattern. An absolute output
directory for rustc reduced that skew in several waves but lost object
reuse during cross-checkout seeding. Overriding only the linker's output
name did not fix the skew. None of those experiments changed production
linking or snapshot semantics.

The [LLD run](results/windows/warm-lld.jsonl) used `--lld` for every mode.
Medians were 1,814 ms scheduled, 1,729 ms shared before and 1,724 ms shared
after. The new shared version beat scheduling alone in three of six rounds.
The result is inconclusive. The compiler retained 168 of 174 native object
links. LLD stays opt-in for benchmarking. Do not compare absolute times
across these runs as a controlled linker test. Machine load varied during
the experiments.

The [repeat with the default linker](results/windows/warm-default.jsonl)
measured 948 ms scheduled, 1,096 ms shared before and 1,010 ms shared
after. Median shared wall time fell 7.9%. The remaining gap was 6.5%
relative to the scheduled control. The latest sessions retained 168 of
174 native object links. These are warm measurements for a synthetic
crate. The public projects have not been rerun with this shortcut.

## Pinned rustc on Windows, 2026-12-13

The driver can defer the executable link budget until rustc enters the backend link method. This lets other jobs start their frontend work earlier while the broker still bounds the total compiler count.

Reproduce from the repository root after the [nightly setup](../README.md#experimental-rustc-integration).

```sh
python tools/rustc.py benchmark --links 1
python tools/rustc.py benchmark --links 2
python tools/rustc.py benchmark --links 1 --backend-jobs 1
```

Three checkouts edited the same function differently. Each release build ran 49 tests including an independent value check. Each run had two warmup waves per mode and six measured waves per mode in balanced order. The scheduler allowed eight compilers. All modes used the same nightly, incremental compilation and 64 codegen units.

- Scheduled uses ordinary rustc with a private Cargo target and whole-job link gating.
- Before and after use the same driver, shared baseline and retained private histories. Before holds the link permit throughout compilation. After acquires it at backend link entry. Only after receives the optional backend cap.
- Times below are medians in milliseconds. CPU sums Windows compiler process times per wave, excluding external linkers, Cargo and tests. The working set figure is the median of each wave's largest individual compiler peak. It cannot establish simultaneous memory usage.

| Run | Mode | Wave | Compiler CPU | Largest compiler peak (MiB) |
| --- | --- | ---: | ---: | ---: |
| [One link](results/windows/pinned.jsonl) | Scheduled | 1,587 | 1,172 | 117.5 |
| | Before | 1,794 | 1,266 | 118.1 |
| | After | 1,216 | 1,977 | 116.9 |
| [Two links](results/windows/pinned2.jsonl) | Scheduled | 2,008 | 2,141 | 116.8 |
| | Before | 2,264 | 2,320 | 117.5 |
| | After | 1,616 | 2,563 | 117.3 |
| [One link, capped](results/windows/capped.jsonl) | Scheduled | 2,950 | 2,367 | 117.0 |
| | Before | 3,631 | 2,516 | 117.2 |
| | After | 2,438 | 2,422 | 113.9 |

With one link slot, median wrapper admission across individual shared compilations fell from 484 ms to 1.5 ms. The median wait inside the driver was 150 ms. Overlapping work cut wave latency by 32%, but compiler CPU grew by 56%. In the capped run, the combined changes reduced median latency by 33% and compiler CPU by 3.7% versus before. Versus scheduled independent incremental builds in that run, latency fell 17% and compiler CPU rose 2.3%. More simultaneously resident compilers could still increase aggregate memory.

Machine load varied significantly. Scheduled waves reached 11.4 s in the two-link experiment and 15.2 s in the capped experiment. All samples are included. Compare within each run. These data do not isolate the effect of the backend cap by itself. The first run used an internal environment variable for phase handoff, replaced by a private driver argument for subsequent runs. The backend_jobs trace was added for the capped run.

All three final stores retained 168 of 174 native object links to the baseline. Warm incremental graphs reported 58 prior products and often 58 green codegen units even with edited code. Green nodes alone cannot identify skipped work. This experiment uses a synthetic workload with a scheduler-enforced link budget. It does not establish an advantage over unrestricted warm Cargo or a reduction in aggregate RAM. The driver remains opt-in.
