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

## Reusing the debug sections in a private test image

The [second experiment](../../../tools/elf_dwarf.py) kept **16,610,894
bytes of DWARF and padding** in a private 19,029,648-byte executable.
All four warm candidates matched the full link byte for byte, including
the build ID. Both test images ran after each edit. In a separate negative
control we inserted a blank line without changing the expected answer.
Reusing the old debug data would have been wrong. The probe rejected
that update and confirmed the new full link changed `.debug_info` and
`.debug_line`.

A one-byte change inside a mergeable string can move other strings and
their references. The probe lets the real linker recompute all allocated
sections, symbols and addresses using a separate `--strip-debug` link
with a placeholder build ID. It updates a private image only when the
section layout matches. The original symbol and string table positions
are restored, allowing the final string table to change length.
The [pinned LLD source](https://github.com/rust-lang/llvm-project/blob/0a5579eb649d3634a9c30ac873300cc2944fa070/lld/ELF/Writer.cpp#L2721-L2779)
describes the two-stage build ID calculation. The [probe helper](../../../tools/elf-probe/src/main.rs)
reuses 15 intermediate hashes, 300 bytes in total, covering only whole
1 MiB chunks within the untouched range.

| Warm work per edit, four observations | Wall ms | CPU ms |
| --- | ---: | ---: |
| [Ordinary link](rg-dwarf-linux.jsonl) | 60.09 | 58.20 |
| New link excluding debug sections | 30.19 | 29.39 |
| Hash all dependencies | 35.77 | 35.73 |
| Hash selected inputs instead | 22.40 | 22.39 |
| Check selection, changed object and its debug sections | 0.38 | 0.39 |
| Update private image and rebuild ID | 2.85 | 2.85 |
| Candidate with all input hashes | 68.97 | 67.87 |
| Candidate with selected input hashes | 55.77 | 54.51 |
| Additional byte comparison against ordinary output | 3.93 | 3.94 |

The candidate totals add one hashing strategy, the new link, input checks
and image update within each edit, then take the median. The selected
strategy took 3.96 ms less wall time and 2.66 ms less CPU in median paired
differences. The [earlier control](rg-dwarf-first.jsonl) recomputed the
entire build ID. The image update took 6.93 ms and the selected strategy
was 1.21 ms slower per edit. The controls are separate runs. Only the
second recorded the names of the changed debug sections.

The linker reported 157 inputs amounting to 124,030,915 bytes.
With `--trace`, we could select 117 members of Rust libraries and
verify 70,489,917 bytes in all, including the other inputs. Each arm
checked the object containing the edited text, the DWARF and debug
relocation sections in it and the ordering of extracted Rust archive
members. The tool executed both scans in alternating order, independently
of which link went first. The first snapshot took 14.01 ms and used
one extra private copy of the executable. It also needed 23.06 ms for
the initial selected-input scan.

**The ordinary link remains necessary.** For example,
moving a referenced address can make an unchanged debug relocation
produce a different value. The checks on the inputs and section layout
do not prove the old addresses are correct. The probe still runs the
ordinary link on every edit, gives Cargo its output and requires an
independent byte comparison before running the second image. The
candidate estimates exclude that reference link and comparison,
startup of the Python shim and test execution. No link optimization
from this probe runs in normal builds.

### Reproduce the DWARF comparison

Use the same pinned fixture, toolchain, Linux environment and CPU limit
as above. The optional helper has its own manifest and lockfile. It
does not add a dependency to Skyforge. Run one command at a time. Add
`--rehash-image` to the last command to recompute every chunk hash.

```sh
cargo +1.100.1 test --locked -j 1 --manifest-path tools/elf-probe/Cargo.toml --target-dir target/elf-probe
cargo +1.100.1 build --locked --release -j 1 --manifest-path tools/elf-probe/Cargo.toml --target-dir target/elf-probe
python3 tools/check_scaling.py DwarfReplay
systemd-run --user --scope --quiet -p MemoryMax=3G -p MemorySwapMax=0 -p CPUQuota=100% taskset -c 6 nice -n 10 python3 tools/profile_elf.py --fixture target/rc2-rg --reuse-dwarf
```
