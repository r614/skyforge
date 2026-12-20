# Linux builds and benchmarks

The [Cargo extension](../README.md#quick-start) runs on Linux without a custom
toolchain. This benchmark measures the separate **persistent session** experiment.
It keeps Cargo's validated build graph and eligible rustc workers alive between
edits. It uses ordinary Linux linking. The Windows compiler and MSVC linker
experiments in the README are separate.

## Experimental Linux compiler

On x86-64 GNU/Linux the [partitioning experiment](linux-codegen.md) can
keep unrelated modules in their existing codegen units. It uses the same
LLVM backend and a full ELF link. The measurements below use the original
session driver without that optimization.

## Measurements

Ubuntu 26.04 on WSL2, x86-64 Linux 6.18, Core i9-12900K, 24 logical CPUs,
15 GiB guest RAM. Builds ran on the Linux filesystem. Each cell lists
**Cargo / Cargo with sccache / Skyforge** in that order. Times are medians
of six synchronized waves. CPU sums the six edited waves. Memory is the
median of their peaks. All three modes used incremental release builds.

| Project | Copies | Edit (s) | Unchanged (ms) | CPU (s) | Peak (GiB) |
| --- | ---: | --- | --- | --- | --- |
| itoa | 3 | 0.214 / 0.216 / 0.312 | 11 / 11 / 1.4 | 3.56 / 3.67 / 2.98 | 0.14 / 0.15 / 0.21 |
| itoa | 5 | 0.298 / 0.297 / 0.413 | 15 / 15 / 1.9 | 7.43 / 7.66 / 6.05 | 0.21 / 0.22 / 0.32 |
| itoa | 10 | 0.374 / 0.365 / 0.585 | 24 / 26 / 3.0 | 20.40 / 20.70 / 17.21 | 0.41 / 0.42 / 0.59 |
| Cargo function | 3 | 3.259 / 3.127 / 3.362 | 359 / 363 / 57 | 63.19 / 63.39 / 64.18 | 2.88 / 2.89 / 2.79 |
| Cargo module | 3 | 10.324 / 10.136 / 10.271 | 348 / 346 / 56 | 947.02 / 935.41 / 943.16 | 3.54 / 3.45 / 3.46 |

With three copies of Cargo, the session finished unchanged builds **6.3×**
faster than Cargo. A function edit took **3% longer**. Adding and removing
a helper module changed the session median by less than 1% relative to Cargo.
On itoa the default
session saved CPU but increased latency and peak charged memory at every width.

### Five concurrent links

The default Linux session allows two links at a time. We repeated the
comparison with `--link-jobs 5` in the session arm. The controls also varied
between runs, so compare each session to its own controls.

| Project | Copies | Edit (s) | CPU (s) | Peak (GiB) |
| --- | ---: | --- | --- | --- |
| itoa | 3 | 0.272 / 0.233 / 0.191 | 3.67 / 3.86 / 3.18 | 0.14 / 0.15 / 0.22 |
| itoa | 5 | 0.303 / 0.279 / 0.251 | 7.44 / 7.92 / 6.60 | 0.21 / 0.23 / 0.34 |
| itoa | 10 | 0.357 / 0.374 / 0.458 | 20.60 / 20.70 / 17.92 | 0.41 / 0.42 / 0.61 |
| Cargo | 3 | 3.132 / 3.138 / 3.050 | 62.21 / 62.88 / 62.17 | 2.88 / 2.87 / 2.79 |

Five slots helped itoa at three and five copies. At ten copies, the
session finished later than both controls and used more memory. The small
lead on Cargo falls within the variation between runs. To try this limit
in your project, set `SKYFORGE_LINK_JOBS=5` before starting the coordinator.

[Raw Linux measurements](results/linux/) include the opening and unchanged
waves. Each filename ends with the number of independent clones.

To validate the saved waves and print summaries on Linux, run

```sh
python3 tools/scaling.py summarize docs/results/linux/*.jsonl
```

## Reproduce

Start in the Skyforge checkout on a Linux filesystem with rustup, Python 3.11+
and sccache 0.18.0 on PATH. On Ubuntu, install the native build dependencies
and build the pinned driver and Cargo once.

```sh
sudo apt install build-essential git cmake pkg-config libssl-dev zlib1g-dev
rustup toolchain install 1.100.1 --profile minimal --component rustc-dev
python3 tools/rustc.py --stable session-setup

python3 tools/bench_warm.py itoa --root "$HOME/sf-itoa" --copies \
  --batch 3 --widths 3 5 10 --rounds 6 --first-edit 200 --linux-cgroup
python3 tools/bench_warm.py cargo --root "$HOME/sf-cargo" --copies \
  --batch 2 --widths 3 --rounds 6 --first-edit 1000 --linux-cgroup

# Repeat with the same warm targets and new edits.
python3 tools/bench_warm.py itoa --root "$HOME/sf-itoa" --prepared \
  --widths 3 5 10 --rounds 6 --first-edit 300 --linux-cgroup --link-jobs 5
python3 tools/bench_warm.py cargo --root "$HOME/sf-cargo" --prepared \
  --widths 3 --rounds 6 --first-edit 1100 --linux-cgroup --link-jobs 5
python3 tools/bench_warm.py cargo --root "$HOME/sf-cargo" --prepared \
  --widths 3 --rounds 6 --first-edit 1200 --linux-cgroup --edit-pattern module
```

Use a fresh scratch directory per project. The measured run prepared ten
clones of each repository and warmed only the participating targets. The
Cargo commands above skip the seven unused clones. Omit `--copies` for linked
Git worktrees or pass `--control cargo` to skip sccache. The optional
`--linux-cgroup` flag requires a systemd user manager and a delegated cgroup
v2 with writable, per-descriptor `memory.peak`. Omit it for timing alone.
No systemd service is required to run Skyforge.

The runner fetches pinned sources, warms separate targets, then releases
the builds together for each mode. Each copy gets a distinct edit.
The clock stops when the last `cargo test --release --no-run` build finishes.
Executable verification happens afterwards. Opening builds and unchanged
repeats are recorded separately. Each results directory contains JSONL
with the exact command, revisions, tool versions and individual measurements.

CPU is the change in cgroup CPU usage during the wave, including the worker,
compiler processes and any in-scope cache server. Peak charged memory includes
retained processes, kernel memory and file cache. Shared pages can be charged
to another scope. This measure differs from process RSS and Windows private
memory. Compare within the same run.
