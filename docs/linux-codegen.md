# Keeping Linux codegen units stable

An edit that adds a module can change how rustc packs hundreds of modules
into codegen units. On the pinned Cargo library test, adding one helper
changed the input count from 453 to 454. The output count stayed at 256.
Ordinary Cargo retained only 41 native objects in the first single-copy
probe. Skyforge retained 252. A localized function edit already retained
254, leaving much less work for this optimization to save.

## Results

Three independent copies of Cargo on Ubuntu 26.04 under WSL2, Core i9-12900K,
24 logical CPUs and 15 GiB guest RAM. Each wave changed every copy and
ran `cargo test --release --offline --locked -p cargo --lib --no-run`
concurrently with incremental compilation enabled. We verified the executables
outside the timer. The full test pass checked 186 tests per copy.

| Edit | Mode | Median wall | Total CPU | Median peak charged | Unchanged |
| --- | --- | ---: | ---: | ---: | ---: |
| [Module, 4 waves](results/linux/codegen/module.jsonl) | Cargo | 10.049 s | 617.76 s | 3.45 GiB | 350 ms |
| | Skyforge | 3.847 s | 50.23 s | 2.83 GiB | 58 ms |
| [Function, 3 waves](results/linux/codegen/function.jsonl) | Cargo | 3.399 s | 33.71 s | 4.33 GiB | 376 ms |
| | Skyforge | 3.173 s | 31.86 s | 2.80 GiB | 57 ms |

Module changes finished **2.61× faster** with **91.9% less CPU time**.
Function changes finished 1.07× faster. Both modes had warm, private targets.
The table excludes the opening wave. CPU totals cover edited waves only.
The [cgroup measurement](linux.md) includes file cache, so these peaks
cannot establish a process memory reduction. This is a small sample on one
machine. The function gap in particular varied between runs.

### What the probes showed

* The [single-copy probe](results/linux/codegen/probe.jsonl) measured the
  41 versus 252 object counts on both addition and removal. Skyforge kept
  254 ThinLTO keys. A key match alone does not establish object reuse.
* In the [function trace](results/linux/codegen/lld.jsonl), the first
  compiler ran one type check and one borrow check across 7,553 type-check
  entries. It still spent 1.29 s through expansion and 1.58 s in analysis.
  These instrumented times include tracing overhead.
* Across three simultaneous links, mean per-compiler link time in one
  instrumented edit was 199 ms for default LLD, 247 ms for
  [mold](results/linux/codegen/mold.jsonl) and 254 ms for
  [LLD capped at four threads](results/linux/codegen/lld4.jsonl).
  The cap used less aggregate CPU in that probe. Neither alternative showed
  a clear link latency win. The module gain comes from avoiding codegen.
* The earlier build replaced the compiler interface and driver as well as
  the partitioner. With default LLD threading and five link slots,
  [module edits](results/linux/codegen/initial-module.jsonl) took 3.89 s
  against 10.77 s and [function edits](results/linux/codegen/initial-function.jsonl)
  took 3.10 s against 3.16 s. The final comparison changes both the compiler
  and thread cap, so it cannot isolate their individual effects.
* [Four frontend threads](results/linux/codegen/frontend4.jsonl) took 3.32 s.
  The optional 17 MiB [macro experiment](results/linux/codegen/expand.jsonl)
  took 3.35 s and 3.76 GiB. Its [verification run](results/linux/codegen/verify.jsonl)
  checked the traversal shortcut. The larger driver needs
  `--stream-driver` for validation because it exceeds the regular 16 MiB
  graph input limit. Neither setting is enabled by default.

## Try it

Use an x86-64 GNU/Linux machine with the [session prerequisites](linux.md#reproduce).
Build from the Skyforge checkout. This experiment uses Rust 1.100.1 private
compiler APIs. It leaves the installed sysroot unchanged.

```sh
rustup toolchain install 1.100.1 --profile minimal --component rustc-dev
python3 tools/rustc.py --stable session-setup
python3 tools/check_linux_codegen.py
export SKYFORGE_BIN="$PWD/target/experiment/release/skyforge"
```

In a trusted project, run `"$SKYFORGE_BIN" test` for a single build.
Cargo and rustup resolve the compiler as usual. The prepared wrapper
recognizes the exact rustc installation used at setup and selects the
partitioning driver for native incremental tests. Release profiles need
incremental compilation enabled to benefit. The ordinary wrapper skips
the driver for other toolchains, external wrappers, explicit targets,
custom backends and unrecognized flags such as response files.
Set `SKYFORGE_CGU_GROUPS=off` to disable automatic grouping.

The installation stores a small local record of the compiler path, file
length and modification time. This avoids repeatedly probing
rustc during compilation. Rebuild after replacing the toolchain. The record
is a routing hint for a trusted installation. It does not validate artifacts.

For a [persistent session](usage.md#repeat-tests-in-a-session), select
Rust 1.100.1 first. Press Enter after each edit.

```sh
cargo fetch --locked
SKYFORGE_LINK_JOBS=5 SKYFORGE_LLD_JOBS=4 \
  "$SKYFORGE_BIN" session test --frozen --release --lib --no-run
```

The slot and thread limits above were tested on a 24-thread CPU. Omit them
to keep the default limits. No project configuration changes are needed.
Use stock Cargo for final production validation.

## What changes

The small Linux driver overrides rustc's `collect_and_partition_mono_items`
query for eligible incremental test compilations. The first compile records
the partition inside rustc's private working directory. Subsequent compiles
validate that the hint reproduces the previous work-product names, translate
the grouping to current inputs, and try to put a new helper with its caller.
The hint was about 12.5 KiB per finalized Cargo session. Missing, malformed
or incompatible hints fall back to normal partitioning. The Linux reader
refuses symlinks and checks file type and size. The hint contains no code.
Rustc and LLVM still determine which work products are valid.

Linux uses the toolchain's ELF linker through the normal C driver.
`SKYFORGE_LLD_JOBS` caps LLD parallelism using rustc's jobserver-aware
linker setting. Explicit project linker settings take precedence.
This does **not** update an ELF executable in place. The Windows incremental
link database and prelinked test runtime remain Windows-specific.

## Reproduce the comparison

Use a fresh scratch directory with the same [Linux measurement setup](linux.md).
These commands compare independent Git clones with unrestricted warm
incremental Cargo. For linked Git worktrees omit `--copies`.

```sh
root="$HOME/sf-linux-partition"
python3 tools/bench_warm.py cargo --root "$root" --copies --batch 2 \
  --control cargo --widths 3 --rounds 3 --first-edit 300 --linux-cgroup \
  --cgu-groups caller --link-jobs 5 --lld-jobs 4
python3 tools/bench_warm.py cargo --root "$root" --prepared \
  --control cargo --widths 3 --rounds 4 --first-edit 310 --linux-cgroup \
  --cgu-groups caller --link-jobs 5 --lld-jobs 4 --edit-pattern module
python3 tools/scaling.py run --root "$root" --count 1 --modes cargo session \
  --rounds 2 --first-edit 320 --linux-cgroup --diagnose --edit-pattern module \
  --cgu-groups caller --link-jobs 5 --lld-jobs 4 > "$root/probe.jsonl"
```

The probe keeps old object inodes alive using temporary hard links, then
compares them with objects in the newly published session. It also counts
unchanged ThinLTO keys separately. Compiler timers add overhead. Keep those
rows out of latency comparisons.
