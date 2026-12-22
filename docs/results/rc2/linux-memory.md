# Linux memory and warm edits in 0.0.2

> **Benchmark correction.** Some early WSL2 runs disabled Cargo's compiler
> probe cache. See the [cache check](probes.md) and [updated comparisons](probes.md#two-warm-itoa-builds)
> before using the historical Cargo timings below.

Two concurrent itoa builds on WSL2 took **113 ms with Skyforge and
142 ms with Cargo**. The new one-job policy lowered Skyforge's median
peak charge from **149 to 83 MiB**. That saved about 80 MiB of anonymous
memory between builds at a cost of 7–8 ms per edit compared with
retaining both compilers in each checkout. Cargo still has the
smallest idle footprint.

This is one workstation and a small crate. These figures describe
x86-64 Ubuntu under WSL2 with two CPUs available to both sides. They
do not establish peak RAM on a native Linux machine, a different CPU
budget or a large project.

## Warm builds

[Raw paired runs](memory-final.jsonl) use the optimized Rust 1.100.1
toolchain and optimized Cargo hosts. Each row shows the median of four
waves of two independent edits. Each comparison has its own stock Cargo
run. Values are **Cargo → Skyforge**. Time includes both CLI launches,
all compilation and linking. Each binary runs separately after timing.

| Compiler policy | Wall ms | Tree CPU ms | Peak charge MiB | Sampled peak anonymous MiB | Retained anonymous MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Two workers, original memory settings | 143.6 → 106.0 | 269.8 → 189.1 | 89.8 → 148.6 | 64.8 → 118.1 | 0 → 101.2 |
| Automatic, Cargo first in setup | 141.5 → 112.7 | 267.1 → 205.0 | 90.5 → 82.9 | 62.9 → 56.5 | 0 → 21.1 |
| Automatic, Skyforge first in setup | 142.9 → 113.8 | 269.8 → 208.3 | 89.9 → 82.9 | 60.9 → 56.9 | 0 → 21.2 |
| Fresh compiler for every unit | 144.7 → 122.6 | 272.4 → 219.7 | 88.6 → 96.5 | 62.6 → 61.7 | 0 → 9.2 |

On unchanged waves automatic Skyforge took 2.6 and 3.2 ms, against
23.8 and 23.6 ms for Cargo. Those waves ran no compiler. On edited
waves sampling attributed about 145 ms to Skyforge compiler processes
and 150–160 ms to Cargo's. Short processes can disappear between reads.
Use tree CPU for the aggregate comparison.

**What remains resident.** The sum of sampled peak RSS went **up**
from 324 to 421 MiB in the first automatic pair. This counts shared
mappings repeatedly. After the last wave, seven Skyforge processes had
129 MiB of combined proportional set size (PSS), about 21 MiB anonymous.
With fresh compilers those figures were 35 and 9 MiB. Cargo exited
after each build. All build processes in both scopes exited after the
normal ten-second idle window. About 13 MiB of anonymous memory then
belonged to the measurement supervisor in each scope. Charged file
pages could remain after the last compiler exited.

## Letting Cargo choose its job count

With the same two-CPU affinity mask in each arm, these runs removed
`CARGO_BUILD_JOBS` and passed no job flag. Cargo chose its normal
parallelism. Skyforge still scheduled compiler requests globally.
The table shows medians of four simultaneous two-copy edits per row.

| Prepared policy | Wall ms | Tree CPU ms | Peak charge MiB | Retained anonymous MiB |
| --- | ---: | ---: | ---: | ---: |
| [Original two-worker default](jobs-scopes.jsonl) | 149.3 → 109.1 | 280.3 → 199.1 | 91.8 → 95.8 | 0 → 31.2 |
| [Only thread limits](jobs-policy.jsonl) | 144.7 → 108.6 | 272.6 → 198.4 | 92.1 → 94.9 | 0 → 32.0 |
| [Only one worker](jobs-policy.jsonl) | 147.9 → 121.7 | 271.6 → 212.4 | 89.9 → 106.7 | 0 → 20.7 |
| [Both limits, automatic](jobs-compact.jsonl) | 146.2 → 113.8 | 274.0 → 207.3 | 92.0 → 83.2 | 0 → 21.2 |
| Explicit two workers | 144.1 → 110.6 | 272.1 → 201.1 | 90.8 → 95.0 | 0 → 31.2 |
| Both limits, repeat | 144.1 → 116.7 | 272.1 → 210.5 | 91.4 → 83.2 | 0 → 21.2 |

On both final automatic runs the sampled peak anonymous memory was
56–57 MiB. Sampled summed RSS rose from 329–332 to 424 MiB. On the
repeat, sampled compiler CPU went from 155 to 145 ms. The total CPU
figure above includes the short-lived linker processes. The sampled
breakdown can miss them. The [retirement test](compact-retention.jsonl)
again returned a working library under a 24 MiB memory.high limit.

This policy also applies when Cargo chooses two jobs on **at most two
available CPUs**. Larger allocations keep the previous two-worker
default unless Cargo chooses one job. Explicit worker counts bypass
the selection. Larger CPU counts have not been measured here.

```sh
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --cases jobs jobs-two jobs
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --cases jobs-threads jobs-worker
```

## Where the 422 MiB went

An [early fresh-compiler run](linux-itoa-imports.jsonl) recorded a huge
charge even on unchanged builds. It lacked a memory breakdown. We
repeated the run with fresh cgroups, controlled search paths and
`memory.stat` snapshots either side of each wave. Neither arm retained
compiler workers. Skyforge retained its Cargo sessions.

| Setup order | Peak charge MiB | File charge before edit MiB | Sampled peak anonymous MiB | Unchanged charge MiB |
| --- | ---: | ---: | ---: | ---: |
| [Skyforge first](charge-skyforge.jsonl), first use | 93.6 → 421.5 | 10.3 → 333.2 | 63.8 → 64.6 | 44.7 → 367.8 |
| [Cargo first](charge-cargo.jsonl), tools warm | 90.3 → 98.8 | 5.9 → 9.3 | 62.7 → 64.5 | 41.6 → 42.9 |
| [Cargo first](recharge-cargo.jsonl), first use | 347.7 → 172.7 | 262.7 → 81.1 | 63.0 → 64.3 | 300.0 → 114.9 |
| [Skyforge first](recharge-skyforge.jsonl), tools warm | 89.0 → 107.9 | 5.9 → 9.4 | 60.6 → 64.2 | 41.6 → 42.8 |

The 421.5 MiB reproduction already had 333.2 MiB of file charge
**before** the edit. The file charge was still 333.2 MiB after the
wave. Reversing which toolchain started first shifted much of this
cost to Cargo. This is consistent with [Linux cgroup memory
ownership](https://docs.kernel.org/admin-guide/cgroup-v2.html#memory-ownership).
It explains the reproduction. There is no way to reconstruct the exact
breakdown of the earlier uninstrumented run. No system caches were
flushed. First-use file charges matter to a memory-limited build.

These diagnostic runs used a lower optimization level for the patched
Cargo host during development. Both arms compiled the fixture with
optimized rustc. Use the first table for release-host performance.

## What changed

* glibc workers confined to one or two CPUs try a single [malloc
  arena](https://sourceware.org/glibc/manual/latest/html_node/Malloc-Tunable-Parameters.html)
  on startup. After rustc drops the type context the worker can release
  free pages before an executable link. It can release more pages
  between requests. Other allocator settings take precedence.
* Cargo streams its whole-driver hash through a bounded buffer. The
  compiler identity check still reads all bytes when required.
* When Cargo has one job, or two jobs with at most two available CPUs,
  the prepared glibc session retains at most one eligible test
  compiler and caps backend and supported LLD
  parallelism for the primary package. Explicit worker settings opt
  out of this selection.
* Linux workers check host and cgroup headroom after each successful
  request. A [24 MiB soft-limit probe](opt-retain.jsonl) observed
  a 1.3 MiB allowance and a 5.3 MiB compiler. It returned a correct
  result, retired and compiled a subsequent edit in a new process.
  The probe also checked an inherited allocator setting. The
  [worker policy](../../driver.md#worker-memory) describes the limits.

### Development controls

These small probes motivated the policy. Keep the earlier Cargo host
configuration in mind when comparing rows.

| Two workers per checkout | Skyforge wall ms | Tree CPU ms | Peak charge MiB | Idle anonymous MiB |
| --- | ---: | ---: | ---: | ---: |
| [Original](heap-regular.jsonl) | 115.3 | 198.0 | 150.3 | 98.8 |
| [Single arena and idle reclamation](heap-idle.jsonl) | 131.0 | 227.8 | 116.0 | 37.1 |
| [Also reclaim before linking](heap-link.jsonl) | 118.3 | 213.6 | 100.6 | 37.6 |
| [Also stream the compiler hash](stream-driver.jsonl) | 118.0 | 210.6 | 97.5 | 34.7 |

With one worker, limiting [only LLD](tight-lld.jsonl) produced a
104.9 MiB peak. Limiting [only backend jobs](tight-backend.jsonl)
produced 82.7 MiB. Limiting both produced [82.9](tight-a.jsonl)
and [83.1 MiB](tight-b.jsonl). The old two-worker control still
had the shortest wall time among the general policies above.

## Reproduce

Use [Linux setup prerequisites](../../linux.md#reproduce), a private
Linux filesystem, Python 3, Git, rustup, a working `systemd --user`
and writable cgroup v2 `memory.peak` in a delegated scope. The measured
host was an i9-12900K with Windows 11, WSL2 Linux
`6.18.58.1-microsoft-standard-WSL2` and 32 GB host RAM. Substitute two
allowed CPUs for 6 and 12. Check available RAM before building the
pinned Cargo component. It is a one-time build outside the measurements.

```sh
export CARGO_BUILD_JOBS=1
rustup toolchain install 1.100.1 --profile minimal --component rustc-dev
python3 tools/rustc.py --stable build-driver
python3 tools/build_cargo.py --stable --jobs 1 --vendored-openssl
python3 tools/build_experiment.py --host-units 1
python3 tools/link_runtime.py --driver target/experiment/release/skyforge-rustc
python3 tools/scaling.py prepare itoa --root target/rc2-itoa --count 1
python3 tools/check_linux_retention.py --cpus 6 12
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 > memory.jsonl
```

The pinned Cargo build uses vendored OpenSSL for this machine. The
usual `session-setup` also works with system development headers.
See also [compiler and linker timings](compiler.md).

The [runner](../../../tools/check_linux_memory.py) uses a Linux-only
PATH, isolated targets, the same [itoa revision](https://github.com/dtolnay/itoa/tree/e2766b868e4ac1ae2bf5bea1ac43d4c0da23b899)
and one Cargo job in each of two copies. It first warms tool files
outside the measured scopes, then sets up each copy serially. During
the measured phase it edits each copy differently, starts both
commands together and alternates which arm runs first. It uses
`test --release --frozen --test test --no-run` with `CARGO_INCREMENTAL=1`.
Skyforge adds `share`. The result of each edited build must pass both
upstream tests and the changing independent oracle.

Each arm has a fresh systemd scope for the pair, with `cpu.stat`
deltas and a per-wave reset on one open `memory.peak` descriptor.
Peak charge includes kernel memory, file cache and the in-scope
supervisor. The external observer samples processes roughly every
4 ms. Anonymous figures exclude the supervisor. The sampled
`memory.current` high point has its own category snapshot. It can miss
the kernel peak. Several file categories overlap, so adding them or
subtracting file cache from the peak would give a misleading result.

For a smaller check use `--cases auto --rounds 2`. To observe natural
first use add `--no-prime --prime-first cargo` or
`--no-prime --prime-first skyforge`. The initial outlier also used
`--fresh --gnu-tools --split-runtime --green --imports` with
`tools/profile_processes.py --linux-cgroup --share --rounds 4 --copies 2`.
The main comparison intentionally leaves these experiments off.

## Earlier measurements

The [initial two-worker profile](linux-itoa-auto.jsonl) measured
154 → 115 ms and 283 → 207 ms tree CPU. Peak charge went from
90 to 150 MiB, sampled anonymous from 62 to 121 MiB and retained
anonymous from 0 to 96 MiB. [Disabling workers](linux-itoa-light.jsonl)
gave 158 → 139 ms and 293 → 249 ms CPU. Peak charge went from 89 to
106 MiB with 15 MiB anonymous retained. These led to the matched runs
above. Comparing the two Skyforge figures alone would mix setup
differences with the effect of changing the worker count.

The earlier raw files include [baseline](linux-itoa-base.jsonl),
[clean](linux-itoa-clean.jsonl), [tool selection](linux-itoa-tools.jsonl),
[path prefix](linux-itoa-prefix.jsonl), [one worker](linux-itoa-one.jsonl),
[trim](linux-itoa-trim.jsonl), [arena](linux-itoa-arena.jsonl),
[fresh](linux-itoa-fresh.jsonl), [light control](linux-itoa-stock-light.jsonl)
and [normal](linux-itoa-normal.jsonl) trials. The controls range from
143 to 220 ms. Some captures omit memory composition or the exact
environment. Use the controlled comparisons above for performance claims.

## Memory between the library and the test

The [arithmetic edit](compiler.md#keeping-larger-functions-out-of-their-callers)
sometimes exceeded Cargo's peak charge even when `RssAnon` samples
were lower. On a [diagnostic rerun](outline-maps.jsonl), the largest
edit reached 100.9 MiB. Near that peak the cgroup reported 85.1 MiB
anonymous and 8.9 MiB file cache. The page-table scan ended at 89.6 MiB
total. These counters describe different instants. In a faster local
trace the gap opened when a short-lived library compiler exited. It
closed later in the same wave. This was a different pattern from the
cold file-cache charge described above.

`--map-peaks` reads `smaps_rollup` for each process when the observer
sees a new high. It includes the Python supervisor and reports the
charge at the end of the scan. A process can exit mid-scan, and
anonymous mappings can be counted in more than one process. Use
these measurements for diagnosis only.

In a [single-copy check](release-profile.jsonl), returning free pages
just before the library compiler exited took a median 178 µs, excluding
the diagnostic reads. The compiler's anonymous memory plus swap fell
from 10.79 to 5.19 MiB. Both configurations took 74 ms. Changing
the arena policy of the short-lived compiler or asking the test
worker to trim while joining LLVM did not show a consistent advantage.
Neither change is enabled.

[Paired WSL2 waves](release-scopes.jsonl) on CPUs 6 and 12. Two fresh
pairs per policy, opposite setup orders, four edited waves per pair.
These are medians over eight observations except the maximum column.
The control uses `SKYFORGE_TRIM_WORKERS=link`, which also requests
idle trimming below the automatic 6 MiB floor. Both use reduced
inlining, one retained test compiler per copy and a static runtime.

| Compiler | Wall ms | Tree CPU ms | Peak charge MiB | Largest peak MiB | Sampled peak anonymous MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Cargo control for worker cleanup | 148.8 | 275.5 | 91.2 | 92.0 | 65.6 |
| Skyforge worker cleanup | 82.8 | 149.1 | 86.5 | 105.0 | 54.4 |
| Cargo control for added library cleanup | 145.4 | 274.7 | 91.8 | 94.6 | 66.2 |
| Skyforge with library cleanup | 84.8 | 148.4 | 83.8 | 93.1 | 54.5 |

The added call reduced the largest observed peak with a 2 ms higher
median build time. Skyforge still retained 21.1 MiB of anonymous
memory until shutdown. The peak of summed RSS samples was 423 MiB versus
327 MiB for the paired Cargo runs. This includes shared mappings.

For the [ordinary compiler policy](release-default.jsonl), the
same prototype took 117.3 ms with a peak of 83.1 MiB versus 114.1 ms
and 83.3 MiB for worker cleanup alone. The extra call therefore stays
restricted to the short-lived compiler for an outlined primary library
using a single backend job. The build also has to succeed and the
process must report more than 6 and at most 64 MiB anonymous plus swap.

```sh
python3 tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --logic --modes outline-link outline
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --cases jobs-outline-link jobs-outline jobs-outline jobs-outline-link
python3 tools/check_linux_memory.py --itoa target/rc2-itoa --cpus 6 12 --map-peaks --cases jobs-outline-link jobs-outline-link --prime-first cargo
```
