# Skyforge

A shared compilation engine for Rust.

[Quick start](#quick-start) · [Usage](docs/usage.md) · [Benchmarks](docs/oss.md)

Skyforge limits how many compiler jobs run at once across concurrent Cargo
builds, even in unrelated projects. Copies of the same project can also reuse
compiler work. No changes to your project’s Cargo configuration are required.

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
cargo install skyforge --locked
```

This installs `skyforge` and `cargo-skyforge` with scheduling and incremental
sharing. The experimental compiler used in the benchmarks above requires a
separate [source build](docs/usage.md#repeat-tests-in-a-session).

If you installed the earlier `cargo-skyforge` package, run
`cargo uninstall cargo-skyforge` first. Both packages install the same commands.

Run this wherever you normally run Cargo.

```sh
cargo skyforge test --release
```

By default, the [coordinator](docs/usage.md#tune-contention) allows one compiler job per two logical CPUs,
rounded up. It starts on demand and exits after ten idle seconds.
Run `cargo skyforge status` to see active and queued jobs.

With the [prepared 0.0.2 component](docs/usage.md#repeat-tests-in-a-session)
on x86-64 GNU/Linux and Windows MSVC, run `skyforge test` again
after an edit. Compatible Rust 1.100.1 builds can [reuse Cargo and rustc
processes](docs/usage.md#reuse-a-prepared-session-across-commands) for
up to ten idle seconds and [isolate edited functions](docs/driver.md#isolating-an-edited-function)
in large codegen units. Tests run in fresh foreground processes. Add
`--no-run` to measure compilation alone.

Run [`skyforge session shutdown`](docs/usage.md#close-idle-sessions)
to close idle sessions across your projects. This leaves running builds
and incremental files alone. [`skyforge session reset`](docs/usage.md#reset-a-session)
also clears saved MSVC link records once builds have stopped.

Cargo and rustup still select the project's toolchain. Other Rust versions
and custom backends keep their configured compiler.

## Reuse compilation across builds

When several coding agents work on the same Rust project, each fresh
checkout can spend minutes compiling code the others have already built.

Run the same command in each checkout.

```sh
cargo skyforge share test --release
```

Skyforge discovers Git worktrees automatically. For
[independent clones and copies](docs/usage.md#choose-which-checkouts-can-share), set
`SKYFORGE_COPIES` to their paths. Each checkout can start from a compatible
build and keeps its own incremental history, binaries and generated files.
Rustc validates what it can reuse.

A [second ripgrep checkout](docs/results/rc2/dependencies.md) built in
**1.91–1.99 s** with the prepared compiler and **23.11–23.33 s** with
Cargo in two runs on WSL2. The first checkout took 2.22–2.92 s longer
with Skyforge. Once both were warm, two simultaneous edits took
**358 ms** with Skyforge and **355–370 ms** with Cargo.

Sharing enables incremental release builds and remaps source paths, which
can affect diagnostics and `file!()`. Use ordinary Cargo for final release
validation.

[Using sccache](docs/usage.md#existing-sccache-installations) ·
[Concurrency limits](docs/usage.md#tune-contention)

## How the experimental compiler reuses native code

A small edit can change how rustc groups modules for code generation.
Skyforge remembers the previous grouping and tries to keep unchanged
modules together. In a [single-copy Linux probe](docs/linux-codegen.md#what-the-probes-showed),
rustc reused **252 of 256** native objects after a module edit, up from 41.

## More benchmarks

[![Ten concurrent warm builds of Cargo on Windows 11.](docs/benchmark.svg)](docs/scaling.md)

In a separate [ten-build experiment](docs/scaling.md) on Windows 11,
Skyforge finished function edits **1.80× faster** and module edits
**4.57× faster** over six warm rounds. That experiment used a different
development linker and larger test executables.

## License

Licensed under either the [MIT License](LICENSE-MIT) or the [Apache License 2.0](LICENSE-APACHE), at your option.
