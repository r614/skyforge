# Windows memory during two simultaneous edits

Two prepared Skyforge sessions kept less private **resident** memory
at the peak of an edit than Cargo, but could require more private
**commit**. The Windows Job sampler now breaks down private commit by
process at the sample with the highest total. Individual process maxima
do not necessarily happen together. The same measurement at the end
of each request separates idle workers from active linkers.

The [arithmetic edit](scalar.md#two-simultaneous-edits) in two warm
copies of itoa used logical CPUs 6 and 12 on Windows 11 x64 with the
Rust 1.100.1 MSVC toolchain. We left Cargo's job count unset in both
arms. All timings include both simultaneous CLI invocations, including
the final link. Each executable ran against its own expected value
outside the `--no-run` timer. All rows report medians. The Windows Job
accounts for total CPU, and a sampler observes process CPU and memory.
Brief peaks or processes can be missed.

## Where the memory goes

Here are four edit waves per policy using the ordinary prepared
compiler. The library and test columns count private commit in the
respective rustc workers **at the Job peak**. The linker column includes
all observed LINK processes at that point. Peak commit and private
working set (WS) are sampled independently. The last column is private
commit immediately after the request. All memory columns use MiB.

| Policy | Wall ms | CPU ms | Peak commit | Library | Test | LINK | Peak private WS | Retained |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Cargo](mem-auto-off.jsonl) | 549 | 859 | 378 | 0 | 23 | 347 | 136 | 0 |
| [Reclamation off](mem-auto-off.jsonl) | 353 | 586 | 386 | 17 | 41 | 314 | 91 | 57 |
| [After each request](mem-auto-idle.jsonl) | 339 | 586 | 367 | 9 | 41 | 305 | 82 | 33 |
| [Also before LINK](mem-auto-link.jsonl) | 343 | 617 | 360 | 9 | 21 | 316 | 66 | 32 |

The linkers accounted for most of the peak in these samples. The
difference came largely from the retained library worker and the heap
of the test compiler before it started LINK. The other Cargo controls
are in the raw files. Their wall times were 541 and 530 ms.

The Windows driver now asks the OS to release unused heap pages before
an executable link, then between successful requests above 8 MiB.
It uses [HeapOptimizeResources](https://learn.microsoft.com/en-us/windows/win32/api/heapapi/nf-heapapi-heapsetinformation).
No working-set limits change. One-shot compilers do not request either
call. The existing retirement checks and idle timeout still apply.

## Cost of walking the heap

To isolate the change we ran two independent prepared sessions per
arm, in separate Windows Jobs. The arm named `control` used the
automatic policy. The `skyforge` arm explicitly disabled reclamation.
These are eight edits per row pooled from two four-wave pairs with
opposite setup order. Each wave alternated the timed arm order.

| Policy | Wall ms | Job CPU ms | Peak commit MiB | Peak private WS MiB | Retained commit MiB | Retained private WS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Off](mem-guard-vs-off.jsonl) | 331 | 594 | 384 | 92 | 57 | 47 |
| [Automatic](mem-guard-vs-off-b.jsonl) | 341 | 586 | 352 | 64 | 32 | 24 |
| [Off, repeat](mem-once-vs-off.jsonl) | 339 | 586 | 387 | 90 | 56 | 46 |
| [Skip second small walk](mem-once-vs-off-b.jsonl) | 346 | 594 | 359 | 66 | 40 | 32 |

The automatic policy cost about 10 ms per edit in this comparison.
The alternative skipped the second walk after a prelink call if at
most 16 MiB remained in that worker. It still cost 6 ms, retained
8 MiB more and needed extra state. A separate [single-copy trace](mem-once-stages.jsonl)
measured about 2 ms in the two heap calls combined for the alternative.
The Job reported about 2,800 additional page faults per edit with the
automatic policy. These include soft faults. They do not measure disk
reads. Variation in CPU time was larger than the change in the median.

## Comparisons with Cargo

The first two comparisons used the portable prepared driver. The other
build used a separate compiler with [stable MSVC input names](restart.md).
Each row has its own Cargo control and four warm edits.

| Cargo → Skyforge | Wall ms | Job CPU ms | Peak commit MiB | Peak private WS MiB | Retained commit MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Automatic](mem-guard-auto.jsonl) | 537 → 343 | 883 → 625 | 378 → 366 | 137 → 67 | 0 → 32 |
| [Scalar](mem-guard-scalar.jsonl) | 530 → 275 | 906 → 414 | 388 → 366 | 137 → 66 | 0 → 32 |
| [Scalar and MSVC slots with reclamation off](mem-guard-slot-off.jsonl) | 548 → 236 | 914 → 398 | 385 → 390 | 138 → 79 | 0 → 54 |
| [Scalar and MSVC slots](mem-guard-slot.jsonl) | 538.5 → 245.1 | 891 → 422 | 372.8 → 373.3 | 136 → 59 | 0 → 34 |

The final pair was 2.20× faster, with roughly equal peak private
commit. Engine startup, host pressure, link overlap and function shape
can all change this result. The [separate execution measurements](scalar.md#runtime-and-correctness)
explain why scalar and development linking remain explicit choices.

## Why LLD was slower here

On the portable compiler with the single-walk experiment, an
[explicit one-job LLD link](mem-once-lld.jsonl) took 543 ms end to end
versus 530 ms with Cargo. Peak private commit fell to 244 MiB from 377.
Observed linker CPU fell to 78 ms from 172, but rustc CPU rose to
883 ms from 516. The [single-copy phase timings](mem-lld-stages.jsonl)
put the test link at 280 ms with LLD versus 51 ms with Microsoft LINK.
The self-profile placed 273 versus 45 ms in rustc's `run_linker`.

A [standalone probe](../../../tools/link_startup.py) started the absolute
executable with no object inputs. We discarded the first pair and
alternated launch order for four measured iterations. Times in ms.

| Tool | Parent time in Popen | Parent CPU during Popen | Wall to exit |
| --- | ---: | ---: | ---: |
| [Windows LINK /?](mem-link-start-win.jsonl) | 7.4 | 15.6 | 16.5 |
| [Windows rust-lld --version](mem-link-start-win.jsonl) | 225.6 | 234.4 | 235.2 |
| [WSL2 rust-lld --version](mem-link-start-linux.jsonl) | 0.12 | 0.09 | 3.41 |

Process creation on this Windows machine accounted for most of the
gap before any linking work. Parent CPU on this host advances in coarse
ticks, so a single sample can exceed elapsed time. The Linux probe
uses a different launch path and binary. We did not establish the OS
cause or reproduce this cost on other Windows machines. The pinned
installation provides the executable but lacks the libraries needed
for [LLD's embedding interface](https://lld.llvm.org/).

## Reproduce

Use [the scalar setup](scalar.md#reproduce), a private installation of
Python with psutil, and the pinned itoa fixture. Run each case separately
on two available logical CPUs. The `--untrimmed`, `--trim` and
`--prelink-trim` switches select off, idle only and both calls regardless
of size. Leaving them out selects automatic reclamation. The earlier
single-walk variant is recorded in the linked raw files only. The
LLD probes below now use the automatic policy.

```powershell
$common = 'tools/profile_processes.py','--itoa','target/rc2-itoa','--logic','--share','--cpus','6','12','--rounds','4','--copies','2','--cargo-default-jobs'
python @common --prime-first cargo --untrimmed
python @common --prime-first cargo --trim
python @common --prime-first cargo --prelink-trim
python @common --prime-first control --compare-skyforge --untrimmed
python @common --prime-first skyforge --compare-skyforge --untrimmed
python @common --prime-first cargo
python @common --prime-first cargo --scalar
python @common --prime-first cargo --lld-jobs 1
python tools/profile_edit.py --itoa target/rc2-itoa --logic --cpus 6 12 --modes auto lld --self-profile target/rc2-lld-profile
python tools/link_startup.py --cpus 6 --link (Get-Command link.exe).Source
```

Use an x64 developer prompt for `Get-Command`, or pass the absolute
path to Microsoft LINK. The profile destination must be new. On Linux
run `python3 tools/link_startup.py --cpus 6`. For the incremental
Windows checks pass the path of the separate `--bitcode` launcher.

```powershell
$dev = '--scalar','--launcher','target/rc2-heap/skyforge.exe','--development','slots'
python @common @dev --prime-first cargo --untrimmed
python @common @dev --prime-first cargo
```
