# Reusing dependencies with debug information

On the [pinned ripgrep checkout](rg-qualified-release-linux.jsonl), the
second copy built in **1.99 s with Skyforge and 23.33 s with Cargo**.
That is 11.7× when another checkout has already paid for the baseline.
The first build was 2.22 s slower. Counting both serial builds gives
45.64 → 26.52 s, or 1.72×. With both histories warm, the two systems
finished within 3 ms of each other.

| Cargo → Skyforge | Wall ms | Tree CPU ms | Sampled rustc CPU ms | Sampled linker CPU ms | Peak anonymous MiB | Idle anonymous MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| First checkout | 22,310 → 24,527 | 41,595 → 42,958 | 40,220 → 41,450 | 100 → 130 | 391 → 411 | 0 → 10 |
| Second checkout | 23,330 → 1,994 | 42,158 → 2,727 | 40,750 → 2,020 | 100 → 120 | 390 → 163 | 0 → 20 |
| Two warm edits | 355.3 → 357.6 | 659.1 → 662.3 | 450 → 480 | 90 → 90 | 229.4 → 203.7 | 0 → 20.6 |
| Two unchanged requests | 27.0 → 8.1 | 39.4 → 15.0 | 0 → 0 | 0 → 0 | 19.7 → 20.9 | 0 → 20.6 |

This replaces the [earlier release result](rg-dependency-final-linux.jsonl).
With [Cargo's probe cache working](probes.md), the first comparison
no longer showed the earlier 4% warm wall-time advantage.

This is one scoped run on WSL2 with Linux x86-64 GNU and ext4.
Each arm ran in a separate cgroup v2 scope with a 3 GiB limit,
swap disabled and the same CPU affinity. Both used the pinned Cargo
version, default job counts on two CPUs, `CARGO_INCREMENTAL=1` and
`test --release --frozen --bin rg --no-run`. The prepared driver
used `share`. Neither arm hit the memory limit. The peak total charge
on warm edits fell from 1,266 to 959 MiB. File cache already accounted
for 957 and 671 MiB respectively before the edits. The table separates
sampled anonymous memory from these charges. All build processes exited
after the idle interval.

Each setup row is one observation. The second checkout started with
a different source edit and a fresh target directory. The last two
rows are medians of four alternating pairs after priming both arms.
The two requests in each pair ran concurrently. The timer excluded
the runtime check, which executed the test binary and checked the
answer for that copy. Sampled process CPU can miss short-lived children.
Only the tree totals include all tasks. A small wall-time change over
four pairs warrants a larger follow-up before generalizing.

The paired Cargo and Skyforge runs used a common disposable Cargo
home with the index and crate archives already present. In the table
above, Cargo went first and paid the initial extraction cost. Both had unpacked
sources for the second checkout. The cache-only comparisons below used
a separate Cargo home for each arm, so both paid extraction. The OS
page cache stayed warm throughout. Setup order affects timing and
which cgroup gets charged for cached files.

### Checking the opposite setup order

The [second release run](rg-guarded-release-linux.jsonl) put Skyforge
first, after adding the directory and path checks described below.
Both builds validated each test result. The two serial setups took
45.90 s with Cargo and 27.63 s with Skyforge. Across the two runs the
second checkout was 11.7–12.1× faster. Warm edits ranged from a small
slowdown to a 3.3% speedup.

| Cargo → Skyforge | Wall ms | Tree CPU ms | Sampled rustc CPU ms | Sampled linker CPU ms | Peak anonymous MiB | Idle anonymous MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| First checkout | 22,796 → 25,713 | 43,190 → 44,746 | 41,930 → 43,030 | 100 → 80 | 390 → 420 | 0 → 10 |
| Second checkout | 23,108 → 1,912 | 43,755 → 2,627 | 42,490 → 1,910 | 90 → 100 | 386 → 166 | 0 → 20 |
| Two warm edits | 370.2 → 357.9 | 689.4 → 667.7 | 465 → 485 | 90 → 90 | 226.7 → 203.9 | 0 → 20.6 |
| Two unchanged requests | 27.5 → 8.7 | 40.4 → 15.1 | 0 → 0 | 0 → 0 | 19.8 → 20.9 | 0 → 20.6 |

The reverse order also reversed the total cgroup result. Median peak
charge was 846 → 1,384 MiB with 541 → 1,094 MiB of file cache already
charged before the warm edits. No build process remained after expiry.
All four Skyforge edit waves kept 746 of 750 local objects hard-linked
to the baseline. Cargo also had warm private objects. Sharing the files
does little for the CPU time both compilers still spend on an edit.

## What the cache avoided

A [separate controlled comparison](rg-registry-final-linux.jsonl)
ran the same prepared binaries with `SKYFORGE_REGISTRY_DEBUG=0` and
`SKYFORGE_REGISTRY_DEBUG=1`. The only difference was eligibility for
the limited debug setting. The driver kept 748 of 750 local objects
linked to the baseline in both arms.

| Second checkout | Prior policy | Limited DWARF enabled |
| --- | ---: | ---: |
| Verified registry hits | 4 of 4 | 28 of 28 |
| Wall | 16.75 s | 1.87 s |
| Tree CPU | 31.60 s | 2.62 s |
| Sampled compiler CPU | 30.53 s | 1.89 s |
| Sampled linker CPU | 90 ms | 100 ms |
| Sampled peak anonymous memory | 410 MiB | 162 MiB |
| Total peak cgroup charge | 850 MiB | 799 MiB |

The first checkout published 4 or 28 entries respectively. Each
hit checks the key and record checksum and writes an independent
private library, metadata file and dep-info. This still involves I/O.
The measured CPU reduction comes from cgroup counters. Neither the
number of hits nor the amount of physically shared storage measures
that reduction. The limiter still schedules local compilation and
the final link.

The [executor](../../../patches/cargo/stable/registry.rs) used to reject
every explicit debug level. Ripgrep's release profile requests
`debuginfo=1`. On the pinned x86-64 GNU/Linux host with no explicit
target or split debug settings, rustc emits that DWARF in the archive.
The key includes the [compiler's actual working directory](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_llvm/src/debuginfo/metadata.rs#L908-L944)
as well as the lexical source path. The same check runs before
publication. Moving the registry behind a symlink changed both the
`.rlib` and `.rmeta` even at `debuginfo=0`. A key based only on the
lexical path returned the old files. All debug levels now include the
physical directory.

A second false hit involved `include_str!("empty/../note")`. Deleting
`empty` leaves every file unchanged, but the Linux kernel can no longer
resolve that path. The old entry replayed a successful build where rustc
reported a missing path. The source digest now includes the type and
relative name of each file and directory, including empty directories,
and checks directory search access on Unix. Old records and registry
codegen seeds miss once and rebuild automatically.

The [offline regression test](../../../tools/check_reuse.py) builds a
chain of two libraries in separate roots. It compares both archives,
metadata files and the final test at the same consumer path against
independent builds. It moves the registry behind a symlink, repeats the
comparisons, changes an upstream constant with the original file size
and timestamp, then edits only the dependent library. Both limited and
full debug information have positive and negative controls. Split debug
information must report zero candidates. It also checks the non-debug
relocation and rejects missing or inaccessible include directories.
Every successful result runs its own test.

## The standard test profile

Removing `--release` requests Cargo's test profile. On the same pinned
GNU/Linux toolchain, full debug information stays in the archive too.
The cache now recognizes `debug/build` with either embedded level. It
uses a separate key namespace from `release/build` and never changes
a project's selected debug level.

| [Cargo → Skyforge](rg-qualified-test-linux.jsonl) | Wall ms | Tree CPU ms | Sampled rustc CPU ms | Sampled linker CPU ms | Peak anonymous MiB | Idle anonymous MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| First checkout | 10,060 → 10,338 | 17,819 → 18,060 | 16,420 → 16,660 | 200 → 180 | 316 → 328 | 0 → 10 |
| Second checkout | 9,941 → 2,850 | 17,991 → 4,138 | 16,700 → 3,250 | 190 → 150 | 289 → 163 | 0 → 20 |
| Two warm edits | 432.3 → 427.1 | 801.2 → 770.4 | 395 → 425 | 255 → 230 | 283.3 → 230.8 | 0 → 20.0 |
| Two unchanged requests | 27.8 → 8.1 | 40.5 → 15.2 | 0 → 0 | 0 → 0 | 19.7 → 20.3 | 0 → 20.0 |

The second fresh build was **3.49× faster**. Across both serial
setups the speedup was 1.52×. Warm edits finished within 6 ms.
This replaces the [short-channel comparison](rg-debug-cargo-linux.jsonl).
The same limits and runtime check applied as in the release comparison.
The harness also checked the executable immediately after each setup.
The compiler was still responsible for local work on every edit.

With [only the debug cache switched](rg-debug-control-linux.jsonl),
the second checkout went from 8.05 s to 2.86 s. Tree CPU fell from
14.28 s to 4.12 s and peak anonymous memory from 324 MiB to 161 MiB.
All 24 candidates hit, down from 55 to 31 observed compiler processes.
Four warm edit pairs went the other way, 415 to 432 ms and 756 to
770 ms of CPU. Neither arm needed a registry compilation on the warm
path. Total peak charge rose from 1,008 to 1,226 MiB with 220 MiB
more file cache already present before the edits. Across both studies
the cgroups recorded no limit events and all build processes exited.

## Letting Cargo update the lockfile

The [same test build](rg-qualified-resolve-linux.jsonl) ran without
`--frozen` or `--locked`. The environment set `CARGO_NET_OFFLINE=true`
to keep this check local. Each request ran Cargo resolution. Only the
dirty units selected by that request could use the registry cache.

| [Cargo → Skyforge](rg-qualified-resolve-linux.jsonl) | Wall ms | Tree CPU ms | Sampled rustc CPU ms | Sampled linker CPU ms | Peak anonymous MiB | Idle anonymous MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| First checkout | 9,712 → 10,371 | 17,361 → 18,138 | 15,930 → 16,670 | 210 → 160 | 320 → 323 | 0 → 10 |
| Second checkout | 9,441 → 2,971 | 17,198 → 4,244 | 15,880 → 3,370 | 180 → 170 | 317 → 164 | 0 → 21 |
| Two warm edits | 428.4 → 441.1 | 785.2 → 787.4 | 390 → 420 | 240 → 240 | 283.7 → 234.7 | 0 → 22.8 |
| Two unchanged requests | 26.9 → 31.7 | 39.6 → 44.0 | 0 → 0 | 0 → 0 | 19.8 → 24.2 | 0 → 22.8 |

Unlocking the graph still gave a **3.18×** improvement for the second
checkout. Two warm edits were 3% slower than Cargo. On unchanged
requests Skyforge paid an extra 4.8 ms. No compiler process was
observed on the unchanged waves. The profile includes both the launcher
and the new Cargo resolution on each side.

The [offline check](../../../tools/check_reuse.py) starts two independent
projects and verifies an actual registry hit on the second. It upgrades
a dependency from 1.0.0 to 1.0.1 by changing only `Cargo.lock`, keeping
its size and timestamp fixed. The manifest and index stay unchanged.
With a compiler in the pool the old graph must fail validation before
that worker can transfer. Without a worker the host can drop the graph
immediately after the build.

The test then switches to another package behind the same crate alias,
then to a local path with the same package name and version. Cargo
rewrites `Cargo.lock` in the live session. Those builds bypass the
registry store. A following request captures the local-only graph.
The next one has a validated graph hit. Each executable checks the
value returned by the new dependency.

## Reproduce

Use Rust 1.100.1, the [prepared components](../../driver.md), an ext4
temporary directory and a user systemd instance with cgroup v2. The
[pinned fixture](../../../tools/oss.py) uses ripgrep revision
`4649aa9700619f94cf9c66876e9549d83420e16c`. These commands use two
available CPUs and a Linux-only path under WSL. Run one at a time.
For the second release comparison change the first profiler command
to `--prime-first skyforge`.
For the test profile append `--cargo-profile test` to each of the last
two commands. For the unlocked comparison append `--cargo-profile test
--resolve` to the first process profiler command.

```sh
export PATH="${CARGO_HOME:-$HOME/.cargo}/bin:/usr/local/bin:/usr/bin:/bin"
export CARGO_HOME="${CARGO_HOME:-$HOME/.cargo}" RUSTUP_HOME="${RUSTUP_HOME:-$HOME/.rustup}"
python3 tools/scaling.py prepare ripgrep --root target/rc2-rg --count 1
mkdir -p target/rc2-tmp
export TMPDIR="$PWD/target/rc2-tmp"
taskset -c 6 python3 tools/check_reuse.py target/experiment/release/skyforge --debug-only
taskset -c 6 python3 tools/check_reuse.py target/experiment/release/skyforge --resolution-only
taskset -c 6,12 python3 tools/profile_processes.py --fixture target/rc2-rg --share --copies 2 --cpus 6 12 --rounds 4 --prime-first cargo --prime-edit --cargo-default-jobs --linux-cgroup --scope-memory-mib 3072
taskset -c 6,12 python3 tools/profile_processes.py --fixture target/rc2-rg --share --copies 2 --cpus 6 12 --rounds 4 --prime-first skyforge --prime-edit --cargo-default-jobs --linux-cgroup --scope-memory-mib 3072 --compare-registry-debug
```
