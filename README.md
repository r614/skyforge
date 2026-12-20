# Skyforge

A Cargo extension for faster Rust builds across parallel worktrees.

[Quick start](#quick-start) · [Usage](docs/usage.md) · [Benchmarks](docs/oss.md)

Skyforge’s experimental compiler finished warm module edits **2.61× faster**
and used **91.9% less CPU time** across three concurrent copies of Cargo
on Linux. Function edits were **1.07× faster**.

| Warm build | Cargo | Skyforge |
| --- | ---: | ---: |
| Add or remove a module | 10.05 s | **3.85 s** |
| Edit one function | 3.40 s | **3.17 s** |

<sub>Median time until the last linked test executable, Ubuntu under WSL2.
Four module rounds and three function rounds. Rust 1.100.1, incremental
release builds, <code>cargo test --no-run</code>.
[Linux results and raw data](docs/linux-codegen.md#results)</sub>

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
To use the compiler measured above, follow the [experimental setup](docs/linux-codegen.md#try-it).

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

## How it works

A small edit can change how rustc groups modules for code generation.
Skyforge remembers the previous grouping and tries to keep unchanged
modules together. In a [single-copy Linux probe](docs/linux-codegen.md#what-the-probes-showed),
rustc reused **252 of 256** native objects after a module edit, up from 41.

## More benchmarks

[![Warm builds across ten concurrent Cargo worktrees on Windows 11.](docs/benchmark.svg)](docs/scaling.md)

In a separate [ten-worktree experiment](docs/scaling.md) on Windows 11,
Skyforge finished function edits **1.80× faster** and module edits
**4.57× faster** over six warm rounds. That experiment used a different
development linker and larger test executables.
