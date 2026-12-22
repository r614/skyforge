# Reusing debug builds across checkouts on Linux

A new ripgrep checkout took **16.5 s instead of 19.5 s** with a warm
Skyforge baseline. Most of that time still went to dependencies. When
we kept the dependencies and reset just one checkout's test history, a
pair of divergent edits took **386 ms instead of 3,751 ms**. The usual
case with both histories warm moved from **375 to 368 ms**.

These comparisons switch one optimization in the prepared Skyforge
driver. Both sides run Cargo's freshness checks and rustc's incremental
validation. The 9.7× result measures the cost of losing one test history.
It does not describe ordinary warm edits or a comparison with stock Cargo.

## What changed

In an unchanged second checkout rustc found 82 previous products. It ran
no type or borrow checks in the traced crate, yet it generated 82 new
objects. All 82 matched the producer byte for byte. Counting only the
available products or checking which nodes were green after recomputation
would have missed this.

Tracing the previous dependency graph led from each `CompileCodegenUnit`
to `used_crate_source`. With debug information enabled, LLVM's
[GDB section](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_llvm/src/debuginfo/gdb.rs)
uses the compiler's
[transitive visualizer collection](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/base.rs#L641-L657).
The collection checks for upstream archives and metadata. Rustc's
query fingerprints include the full paths to those files, and each
checkout has a private target directory. Relative `--extern` arguments
alone didn't help because rustc can canonicalize them.

The [pinned driver](../../../driver/src/archives.rs) spells local,
static archive and metadata paths relative to the crate directory for
this query. The path must round-trip exactly and belong to a sibling
unit under the current profile's `target/skyforge` build directory.
The driver restores rustc's original archive references before linking.
Dynamic dependencies, the sysroot and unrelated units keep their
original spelling. Cross-crate LTO can [read separate paths before
linking](https://github.com/rust-lang/rust/blob/20ddd01716a87c0fcf06ae4752d85a4abc15bcdf/compiler/rustc_codegen_ssa/src/base.rs#L1173-L1185),
so the optimization is restricted to local ThinLTO and no LTO. The driver
leaves the source files, archive contents, query edges, debugger scripts
and rustc's change detection intact.

## Measurements

WSL2, Linux x86-64 GNU, ext4, Rust 1.100.1, CPUs 6 and 12. Each arm
ran in its own cgroup v2 scope with a 4 GiB ceiling and swap disabled.
Neither scope reported a memory limit event or OOM kill. Cargo chose
its own job count within the CPU allocation. The two copies ran
`share test --release --frozen --bin rg --no-run` with incremental
compilation. Each result was checked by executing the edited test
outside the timed interval.

| Control → relative archives | Wall ms | Tree CPU ms | Sampled compiler CPU ms | Sampled linker CPU ms | Peak anon MiB | Idle anon MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| First build, single checkout | 24,759 → 24,683 | 42,836 → 43,161 | 41,260 → 41,610 | 100 → 110 | 408 → 419 | 9.9 → 9.9 |
| Second checkout, with dependencies to build | 19,529 → 16,454 | 33,804 → 30,990 | 32,530 → 29,900 | 80 → 100 | 405 → 410 | 9.9 → 9.9 |
| Both warm, concurrent edits | 374.7 → 367.5 | 682.8 → 670.9 | 490 → 490 | 90 → 85 | 200.5 → 203.4 | 19.9 → 20.7 |
| Both warm, unchanged | 8.7 → 8.7 | 15.2 → 15.1 | 0 → 0 | 0 → 0 | 20.2 → 21.0 | 19.9 → 20.7 |
| One test history reset, concurrent edits | 3,750.8 → 386.4 | 4,112.2 → 695.8 | 3,685 → 515 | 85 → 90 | 219.9 → 204.4 | 20.8 → 20.5 |

The [ordinary run](rg-archives-linux.jsonl) built each copy serially,
primed both and measured four alternating pairs of edits and unchanged
requests. Setup rows are single observations. Edit and unchanged rows
are medians. After the second build, 668 of 750 objects had the same
file identity, modification time and contents as a baseline object in
the control. With relative paths, 748 did. After the last edit the
counts were 666 and 746. This counts physical sharing separately
from CPU measurements.

The [reset run](rg-refork-linux.jsonl) reversed setup order. The second
build took 19.3 → 16.6 s. Before each of four timed pairs, the harness
moved only the second copy's private `rg` incremental directory aside
within its disposable store. It kept the target, Cargo graph, linker
state, dependencies, first copy and immutable baseline. On every pair
81 of the peer's 82 objects matched the baseline by content in both
arms. File identity matched for 0 → 80. One unchanged object was
still regenerated.

The kernel charges cached files to the scope that first touches the
pages. During warm edits the median total charge at peak was
1,305 → 853 MiB. It was 929 → 1,001 MiB during the reset run. File
charges differed before the timed waves. The table reports sampled
anonymous memory separately. Per-process CPU sampling can miss short
processes. Treat small differences over four pairs as noise.

## Reproduce

Use the [prepared components](../../driver.md) and a Linux filesystem
with hard links and a user systemd manager. Select two available CPUs.
Keep the fixture and temporary directory on ext4 and use a Linux-only
`PATH` under WSL.

```sh
export PATH="${CARGO_HOME:-$HOME/.cargo}/bin:/usr/local/bin:/usr/bin:/bin"
python3 tools/scaling.py prepare ripgrep --root target/rc2-rg --count 1
export CARGO_HOME="${CARGO_HOME:-$HOME/.cargo}" RUSTUP_HOME="${RUSTUP_HOME:-$HOME/.rustup}"
mkdir -p target/rc2-tmp
export TMPDIR="$PWD/target/rc2-tmp"
python3 tools/check_archives.py --cpus 6 12
taskset -c 6,12 python3 tools/profile_processes.py --fixture target/rc2-rg --share --copies 2 --cpus 6 12 --rounds 4 --prime-first control --prime-edit --cargo-default-jobs --linux-cgroup --scope-memory-mib 4096 --compare-archives
taskset -c 6,12 python3 tools/profile_processes.py --fixture target/rc2-rg --share --copies 2 --cpus 6 12 --rounds 4 --prime-first skyforge --prime-edit --cargo-default-jobs --linux-cgroup --scope-memory-mib 4096 --compare-archives --refork-peer
```

The [correctness probe](archive-check-linux.jsonl) builds twice at
identical paths using fresh stores. It compares ELF digests, runs the
binaries and records which absolute archive path reaches `cc`. The
second checkout kept all 16 objects when its non-inlined dependency
changed and executed the new code. Changing that dependency's GDB
script invalidated all 16 and replaced the embedded marker. The
producer still ran unchanged. The probe also checks `file!()`,
`CARGO_MANIFEST_DIR` and an embedded file. A [repeat including global
ThinLTO](archive-lto-linux.jsonl) verified the same 12 cases, then
linked and ran the test with the original archive provider.
