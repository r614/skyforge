# Skyforge

A shared compilation engine for Rust.

[![crates.io](https://img.shields.io/crates/v/skyforge.svg)](https://crates.io/crates/skyforge)
[![CI](https://github.com/r614/skyforge/actions/workflows/ci.yml/badge.svg)](https://github.com/r614/skyforge/actions/workflows/ci.yml)

When several Cargo builds run at once, they compete for CPU and memory. If you’re
running coding agents in parallel, each new checkout can also spend minutes
recompiling the same code. Skyforge coordinates builds across projects and lets
copies of a project share compiler work.

[![Warm builds of Cargo across ten concurrent checkouts. Function edits took 6.74 seconds with Skyforge and 12.11 with Cargo. Module changes took 8.60 seconds and 39.31 respectively.](docs/benchmark.svg)](docs/scaling.md)

*Time until all ten builds finished, excluding test execution. Median of six warm
rounds on Windows 11. Skyforge used an experimental compiler and development
linker with larger test binaries. [Benchmark details](docs/scaling.md).*

## Highlights

- **1.80× faster function edits** and **4.57× faster module changes** in the experiment above.
- [Limits compiler concurrency](docs/usage.md#tune-contention) across projects, even in unrelated repositories.
- [Shares incremental builds](docs/usage.md#choose-which-checkouts-can-share) across Git worktrees, clones, and local copies.
- Keeps each checkout’s binaries, generated files, and subsequent edits private.
- Works with your existing Rust toolchain and [sccache](docs/usage.md#existing-sccache-installations).
- Starts on demand and shuts down after ten idle seconds.
- Runs on Linux, macOS, and Windows.

## Installation

Install Skyforge with Cargo using Rust 1.85 or later.

```sh
cargo install skyforge --locked
```

This installs both `skyforge` and `cargo skyforge`. If you installed the older
`cargo-skyforge` package, run `cargo uninstall cargo-skyforge` first.

Scheduling and sharing work out of the box. The [experimental compiler](#experimental-compiler)
used in the benchmarks requires a separate installation.

## Getting started

Use `skyforge` wherever you’d normally run Cargo.

```sh
skyforge check --workspace
skyforge test --release
```

Run builds in separate terminals. Skyforge gives them a shared budget of one
compiler job per two logical CPUs, rounded up. Check what’s running or waiting
with `skyforge status`.

### Sharing builds

Run the same command in each Git worktree.

```sh
skyforge share test --release
```

Skyforge discovers sibling worktrees automatically. A new checkout can start
from a compatible build. Rustc decides what it can reuse, and each checkout
keeps its own incremental history for the next edit.

For independent clones or copies, [set `SKYFORGE_COPIES`](docs/usage.md#choose-which-checkouts-can-share)
to the paths you want to share.

> [!NOTE]
> Sharing enables incremental release builds and remaps source paths. This can
> change diagnostics and `file!()` output. Use ordinary Cargo for final release validation.

### Experimental compiler

On x86-64 GNU/Linux and Windows MSVC, Skyforge can keep Cargo and rustc warm
between edits. It also [isolates edited functions](docs/driver.md#isolating-an-edited-function)
so rustc can reuse more native code. Tests still run in fresh processes.

Check the [build prerequisites](docs/usage.md#repeat-tests-in-a-session) first.
The following command builds the component locally for Rust 1.100.1.

```sh
skyforge compiler install
```

Run `skyforge test` again after an edit. Compatible builds reuse the session
automatically. Other toolchains and custom backends keep their configured compiler.

Use [`skyforge session shutdown`](docs/usage.md#close-idle-sessions) to close idle
sessions or [`skyforge session reset`](docs/usage.md#reset-a-session) to also clear
saved MSVC link records once builds have stopped.

## Benchmarks

In [three concurrent builds of Cargo](docs/linux-codegen.md#results) on Ubuntu
under WSL2, the experimental compiler used **91.9% less CPU time** for module
changes. The size of the speedup depended on the edit.

| Warm edit | Cargo | Skyforge | Speedup |
| --- | ---: | ---: | ---: |
| Add or remove a module | 10.05 s | 3.85 s | **2.61×** |
| Change one function | 3.40 s | 3.17 s | **1.07×** |

*Median wall time for incremental release builds with Rust 1.100.1 and
`cargo test --no-run`. Four module rounds and three function rounds.*

For [ripgrep](docs/results/rc2/dependencies.md), the first build took
2.22–2.92 seconds longer with Skyforge. A second checkout built in
**1.91–1.99 seconds** with Skyforge versus **23.11–23.33 seconds** with Cargo.
Once both checkouts were warm, simultaneous edits took about 360 ms either way.

See the [benchmark guide](docs/oss.md) to reproduce the measurements.

## License

Licensed under either the [MIT License](LICENSE-MIT) or the
[Apache License 2.0](LICENSE-APACHE), at your option.
