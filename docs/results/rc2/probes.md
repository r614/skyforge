# Checking the Cargo baseline

The prepared-session benchmarks invoke Cargo directly to time a single
launcher. Earlier versions of `tools/check_persistent.py` set
`RUSTUP_TOOLCHAIN=1.100.1` even when `RUSTUP_HOME` was present. Cargo
[checks the compiler's modification time](https://github.com/rust-lang/cargo/blob/3acc79c0c841844675bc53a605922dbfc441e750/src/util/rustc.rs#L323-L387)
under `RUSTUP_HOME/toolchains/RUSTUP_TOOLCHAIN/bin`. The installed directory
on this machine includes the host triple. The missing path disabled the
on-disk probe cache and charged stock Cargo for repeating three rustc
commands on every build. A prepared session could skip them on graph hits.

The benchmark now derives both rustup variables from the compiler that
`rustup which` selected. It removes inherited cache overrides. The process
profiler requires a populated `.rustc_info.json` after each Cargo setup.
The [CI check](../../../tools/check_persistent.py) also reads Cargo's debug
log on four unchanged requests. It fails if any qualified request misses
or disables that cache.

| Tiny crate, unchanged | Short channel | Installed channel | Hits per request |
| --- | ---: | ---: | ---: |
| [Ubuntu on WSL2](rustc-probes-linux.jsonl) | 21 ms | 7.5 ms | 0 → 3 |
| [Windows 11](rustc-probes-win.jsonl) | 155 ms | 81 ms | 0 → 3 |

These are medians with one CPU, a fresh temporary project per setting,
one job, both rustup variables present, Rust 1.100.1 and
`cargo test --release --lib --no-run --frozen`. The short channel is
a deliberately broken control on these installations. The Windows
environment used for the previous local comparisons omitted `RUSTUP_HOME`.
A separate check with that variable absent saw three hits on every
unchanged request. Do not subtract the differences in this table from
an older result. Compiler probes can overlap work in other checkouts.

Use the new [ripgrep comparisons](dependencies.md) and the corrected
[itoa measurements](#two-warm-itoa-builds). Earlier WSL2 measurements produced
by `tools/profile_processes.py` and `tools/check_linux_memory.py` without
a `rustup_toolchain` field may overstate gains over stock Cargo. This
caveat applies to the direct Cargo baseline. The separate Linux scaling
suite already selected the installed channel. Comparisons between two
Skyforge configurations also have the same compiler selector in both arms.

Run `python tools/check_persistent.py --probes-only` with the pinned
toolchain installed. It creates its own offline project and does not
need the prepared Skyforge components.

## Two warm itoa builds

The same two-copy WSL2 harness used [the pinned itoa source](linux-memory.md)
on logical CPUs 6 and 12, with Cargo's default job count and a separate
3 GiB cgroup per arm. We timed `test --release --frozen --test test --no-run`
and ran the test executables afterwards. Each row is a median of four
divergent edit waves after a warm-up edit. Each pair has its own Cargo
control. All unchanged Cargo requests had zero observed compiler processes.

| Warm edit | Wall ms, Cargo → Skyforge | Tree CPU ms | Peak anonymous MiB | Peak charge MiB | Retained anonymous MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Returned string](itoa-qualified-linux.jsonl) | 135.7 → 115.9 | 254.7 → 208.8 | 63.5 → 52.7 | 97.9 → 80.7 | 0 → 20.9 |
| [Mask, normal compilation](itoa-qualified-mask-linux.jsonl) | 138.4 → 132.6 | 261.4 → 223.1 | 62.5 → 53.3 | 92.6 → 81.5 | 0 → 20.9 |
| [Mask, scalar isolation](itoa-qualified-scalar-linux.jsonl) | 142.7 → 79.7 | 265.6 → 140.2 | 62.6 → 52.3 | 90.2 → 83.9 | 0 → 20.6 |

The string edit took 15% less wall time and 18% less CPU.
For a mask edit, the [opt-in scalar experiment](scalar.md#masks-and-comparison-thresholds)
gave a 1.79× speedup. It changes inlining and can slow the resulting
program. The speedup on the same kind of edit with normal compilation
was 1.04×. Interpreting a near-tie needs more samples. All build
processes exited after idle expiry with no OOM kills or memory limit events.

Use the [same setup](dependencies.md#reproduce) with `itoa` and
`target/rc2-itoa` in the fixture preparation step. Run one pair at a time.
Repeat with `--mask`, then with `--mask --scalar` and `--prime-first skyforge`
in place of `--prime-first cargo`.

```sh
taskset -c 6,12 python3 tools/profile_processes.py --itoa target/rc2-itoa --share --copies 2 --cpus 6 12 --rounds 4 --prime-first cargo --prime-edit --cargo-default-jobs --linux-cgroup --scope-memory-mib 3072
```
