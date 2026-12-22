# Partial links on GNU/Linux

Reusing two relocatable objects for **82 of 83** ripgrep inputs increased
warm link time by **7.96 ms** and CPU time by **8.03 ms** per edit. These
are median paired differences, including validation. This experiment stays
in the [profiling tool](../../../tools/profile_elf.py). The prepared driver
continues to use the normal final link.

The [single-CPU run](rg-partial-linux.jsonl) used x86-64 GNU/Linux on WSL2,
an ext4 temporary directory, Rust 1.100.1, the prepared compiler and the
[pinned ripgrep fixture](dependencies.md#reproduce). It built one checkout
with `share test --release --frozen --bin rg --no-run`. Each edit changed
the text returned by the version function. The tool ran the edited test
separately against each executable.

## Where the time went

Rustc passed 83 `.rcgu.o` objects to `cc`. The first edit left two runs
of 44 and 38 identical object arguments in their original positions.
Building both partial objects with `rust-lld -r --unique` and recording
their digests took 32.61 ms and used 7.29 MiB of additional object storage.
The next three edits reused both. The table shows separate medians for
those three hits, alternating which link ran first.

| Work on a cache hit | Wall ms | CPU ms |
| --- | ---: | ---: |
| Original link | 57.00 | 54.88 |
| Link with two cached objects | 56.97 | 55.22 |
| Check inputs, verify cached bytes and update index | 9.30 | 9.42 |
| Partial link including checks | 66.34 | 64.59 |

For a given edit the partial objects saved a median of 1.34 ms on the
link invocation alone. Medians of paired differences can differ from the
difference of medians. The link timer covers `cc` and its children.
Validation includes Python's SHA-256 reads of every original and cached
object, plus metadata I/O. The timers exclude Python startup, image
comparisons and test execution. This measures a prototype on one
workload. It does not establish a lower bound on incremental linking.

A separate time trace of the ordinary link spent 12.75 ms writing
`.debug_info` and 0.71 ms writing `.text` within a 48.99 ms linker span.
Neither prelinking nor keeping object paths stable removes the final
address assignments and debug relocations.

## Output checks

Cargo always received the ordinary executable. The partial-link images
passed the same test on all four edits, but the images differed. A
comparison found equal ELF headers and equal bytes outside the build ID
descriptor and symbol table. Sorting the 24-byte symbol entries gave the
same multiset. Consumers of the symbol table can still observe ordering.

For a separate diagnostic the tool passed `--strip-all` to **both**
commands. The two stripped outputs matched byte for byte on each edit.
Warm reference links took 27.60 ms. This removes debugging information
requested by the project. Skyforge does not apply it to the build.

## Reproduce

Follow the [fixture preparation steps](dependencies.md#reproduce).
Use Python 3.11 or newer, the system GCC driver, the bundled GNU-flavor
LLD and one available logical CPU. This runs one disposable checkout
and does not replace any linker on the system.

```sh
export CARGO_BUILD_JOBS=1 RAYON_NUM_THREADS=1
systemd-run --user --scope --quiet -p MemoryMax=3G -p MemorySwapMax=0 -p CPUQuota=100% taskset -c 6 nice -n 10 python3 tools/profile_elf.py --fixture target/rc2-rg
python3 tools/check_scaling.py ElfPartialLinks
```
