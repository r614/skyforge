# Release dependencies with debug information

On the [pinned ripgrep checkout](rg-dependency-final-linux.jsonl), the
second copy built in **1.95 s with Skyforge and 22.92 s with Cargo**.
That is 11.8× when another checkout has already paid for the baseline.
The first build was 2.77 s slower. Counting both serial builds gives
45.51 → 27.31 s, or 1.67×. Concurrent edits with both copies warm
improved by 4%.

| Cargo → Skyforge | Wall ms | Tree CPU ms | Sampled rustc CPU ms | Sampled linker CPU ms | Peak anonymous MiB | Idle anonymous MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| First checkout | 22,597 → 25,363 | 42,619 → 44,491 | 41,240 → 42,880 | 70 → 110 | 386 → 418 | 0 → 10 |
| Second checkout | 22,916 → 1,946 | 43,179 → 2,651 | 41,850 → 1,930 | 110 → 100 | 377 → 166 | 0 → 20 |
| Two warm edits | 396.0 → 380.6 | 741.6 → 699.0 | 485 → 505 | 100 → 100 | 226.1 → 200.5 | 0 → 20.0 |
| Two unchanged requests | 43.6 → 9.1 | 71.0 → 15.7 | 0 → 0 | 0 → 0 | 22.2 → 20.3 | 0 → 20.0 |

This is one scoped run on WSL2 with Linux x86-64 GNU and ext4.
Each arm ran in a separate cgroup v2 scope with a 3 GiB limit,
swap disabled and the same CPU affinity. Both used the pinned Cargo
version, default job counts on two CPUs, `CARGO_INCREMENTAL=1` and
`test --release --frozen --bin rg --no-run`. The prepared driver
used `share`. Neither arm hit the memory limit. The peak total charge
on warm edits rose from 873 to 907 MiB. File cache already accounted
for 564 and 625 MiB respectively before the edits. The table separates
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
The key now includes the [compiler's actual working directory](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_llvm/src/debuginfo/metadata.rs#L908-L944)
as well as the lexical source path. The same check runs before
publication. This matters if a symlink above a registry source
directory points somewhere new without changing any source bytes.

The [offline regression test](../../../tools/check_reuse.py) compiles
a library in two separate roots. It compares the SHA-256 of the library
and metadata against an independent compilation and compares final test
binaries at the same consumer path. It moves the source directory behind
a symlink, repeats the byte comparisons, then changes the dependency
without changing file size or timestamp. Full and split debug controls
must report zero candidates. The test executes all results.

## Reproduce

Use Rust 1.100.1, the [prepared components](../../driver.md), an ext4
temporary directory and a user systemd instance with cgroup v2. The
[pinned fixture](../../../tools/oss.py) uses ripgrep revision
`4649aa9700619f94cf9c66876e9549d83420e16c`. These commands use two
available CPUs and a Linux-only path under WSL. Run one at a time.

```sh
export PATH="${CARGO_HOME:-$HOME/.cargo}/bin:/usr/local/bin:/usr/bin:/bin"
export CARGO_HOME="${CARGO_HOME:-$HOME/.cargo}" RUSTUP_HOME="${RUSTUP_HOME:-$HOME/.rustup}"
python3 tools/scaling.py prepare ripgrep --root target/rc2-rg --count 1
mkdir -p target/rc2-tmp
export TMPDIR="$PWD/target/rc2-tmp"
taskset -c 6 python3 tools/check_reuse.py target/experiment/release/skyforge --debug-only
taskset -c 6,12 python3 tools/profile_processes.py --fixture target/rc2-rg --share --copies 2 --cpus 6 12 --rounds 4 --prime-first cargo --prime-edit --cargo-default-jobs --linux-cgroup --scope-memory-mib 3072
taskset -c 6,12 python3 tools/profile_processes.py --fixture target/rc2-rg --share --copies 2 --cpus 6 12 --rounds 4 --prime-first skyforge --prime-edit --cargo-default-jobs --linux-cgroup --scope-memory-mib 3072 --compare-registry-debug
```
