# Skyforge

A Cargo extension for faster Rust builds across parallel worktrees.

[Quick start](#quick-start) · [Documentation](docs/usage.md) · [Benchmarks](docs/scaling.md)

[![Ten parallel Cargo worktrees. Skyforge finished 1.80× faster on function edits and 4.57× faster on module changes.](docs/benchmark.svg)](docs/scaling.md)

Skyforge’s [experimental Windows compiler](docs/driver.md#trying-development-links-on-windows)
finished **1.80× faster** on function edits and **4.57× faster** when adding
or removing a module. Total CPU time fell by **36%** and **88%**, respectively.

<sub>Median time to the last linked test executable across 10 concurrent worktrees over six warm rounds on Windows 11.
Rust 1.100.1, incremental release builds, <code>cargo test --no-run</code>.
[Methodology and raw data](docs/scaling.md)</sub>

## Quick start

Install on Linux, macOS or Windows with Rust 1.85 or later.

```sh
cargo install --git https://github.com/r614/skyforge --locked cargo-skyforge
```

Run this in each worktree, from the directory where you normally run Cargo.

```sh
cargo skyforge test --release
```

Skyforge coordinates compiler and linker jobs across builds on the same
machine. The coordinator starts on demand and exits after ten idle seconds.
Your project keeps its Cargo configuration, lockfile and test runner.

For repeated builds, try [persistent sessions](docs/usage.md#repeat-tests-in-a-session).
See the [Linux measurements and reproduction commands](docs/linux.md) for
results using the standard Linux linker.

## Sharing incremental builds

When several coding agents work on the same Rust project, each fresh
checkout can spend minutes compiling code the others have already built.

Use `share` in your main checkout, then run the same command in a sibling
worktree.

```sh
cargo skyforge share test --release
```

Skyforge discovers Git worktrees automatically. Each worktree starts from
a compatible build when one is available, then keeps its own incremental
history. Editing one checkout leaves the others’ binaries and generated
files alone. Rustc validates what it can reuse.

Sharing enables incremental release builds and remaps source paths, which
can affect diagnostics and `file!()`. Use ordinary Cargo for final release
validation.

[Separate clones and copies](docs/usage.md#choose-which-checkouts-can-share) ·
[Using sccache](docs/usage.md#existing-sccache-installations) ·
[Concurrency limits](docs/usage.md#tune-contention)

## Development builds

The benchmarks above use a separate, experimental build for Windows x64
with MSVC. It keeps Cargo’s validated build graph in memory between edits,
reuses native objects and links test executables incrementally.

On function edits, peak private resident memory across ten builds fell
from **6.68 GiB to 5.26 GiB**. Opening the sessions and building the first
edit took **14.22 s** versus **13.39 s** for Cargo. The gains came on
subsequent edits.

The development linker settings change optimization and increase executable
size. [Set up the development compiler](docs/driver.md#trying-development-links-on-windows)
or [reproduce the benchmarks](docs/scaling.md#reproduce).
