# When a test depends on a procedural macro

Ripgrep lists `serde_derive` as a development dependency. Cargo passes
the library to the `rg` test compiler even on edits where the compiler
doesn't load it. Skyforge normally starts a fresh compiler in that case.
The [optional worker](../../driver.md#tests-with-procedural-macro-dependencies)
can stay alive until the compiler actually loads a macro.

These runs compare **two prepared builds** of
[ripgrep 4649aa9](https://github.com/BurntSushi/ripgrep/tree/4649aa9700619f94cf9c66876e9549d83420e16c).
Each arm has a private source copy, target, Cargo home and profile.
Both use the same sharing settings and compiler build. Only one sets
`SKYFORGE_CAPTURE_TESTS=1`. Both compile every edit. The process samples
on the following unchanged commands show that only the enabled arm kept
the test compiler alive.

Each row gives medians over four warm edits to the version string.
A single Cargo job had access to CPUs 6 and 12. The two arms alternated
which one went first each round. The serial setup and one extra edit
per arm are logged separately because the first host can expire while
the other installs dependencies. No compiler tracing or self-profiling
was active. The timer covers `skyforge share test --release --frozen --bin rg --no-run`.
After each pair of edited and unchanged commands the harness ran the
executable and checked its answer outside the timer.

## Windows

Both builds use the MSVC development preset with stable linker inputs.
CPU covers the entire Windows Job. Compiler and linker CPU are sampled
separately at coarse resolution. Peak and retained commit are private
bytes across the processes in the Job.

| Setup order, off → on | Wall ms | CPU ms | rustc ms | LINK ms | Peak commit MiB | Peak private working set MiB | Idle commit MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Off first](capture-pair-win.jsonl) | 565.5 → 561 | 555 → 516 | 383 → 344 | 78 → 102 | 246 → 220 | 103 → 106 | 12 → 23 |
| [On first](capture-reverse-win.jsonl) | 575 → 558.5 | 578 → 555 | 383 → 352 | 86 → 94 | 243 → 215 | 103 → 104 | 12 → 22 |

Retaining rustc reduced peak private commit by 26–28 MiB and Job CPU
by 4–7%. Median wall time fell by 4.5 and 16.5 ms. The first difference
is small compared with variation between edits. The peak private working
set increased slightly, and the idle session retained about 10 MiB more
private commit. This remains an opt-in experiment.

## Linux under WSL2

Both builds use regular ELF linking with a Linux-only `PATH`. CPU
covers each cgroup. Process attribution is sampled in 10 ms ticks.
Anonymous memory below is summed across build processes. The hashes
and timestamps of published incremental products are checked outside
the build timer.

| Setup order, off → on | Wall ms | CPU ms | rustc ms | Link ms | Peak anonymous MiB | Idle anonymous MiB | Peak cgroup MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Off first](capture-pair-linux.jsonl) | 293.5 → 298.5 | 319 → 326 | 230 → 250 | 40 → 35 | 104 → 105 | 9.6 → 16.8 | 916 → 476 |
| [On first](capture-reverse-linux.jsonl) | 286.5 → 288 | 313 → 314 | 230 → 240 | 35 → 35 | 104 → 105 | 9.7 → 16.3 | 475 → 606 |

In both runs the arm set up first carried the larger cgroup charge.
Before the timed edits `memory.stat` showed 769 → 329 MiB of file
charges in the first run and 329 → 459 MiB in the second. Each included
329 MiB of tmpfs files. Those charges remained after all build
processes exited. Crediting the apparent peak reduction to worker reuse
would be misleading. Retaining the worker cost about 7 MiB of anonymous
memory and gave no wall or CPU improvement here.

## Reproduce

Use the [pinned toolchain and preparation steps](../../usage.md#repeat-tests-in-a-session)
for Rust 1.100.1. The Windows profiler used `psutil==7.1.3`.
Use a disposable fixture and the bitcode driver on Windows.

```sh
python tools/scaling.py prepare ripgrep --root target/rc2-rg --count 1
python tools/build_experiment.py --bitcode --host-units 1
python tools/profile_processes.py --fixture target/rc2-rg --launcher target/experiment/release/skyforge.exe --share --copies 1 --cpus 6 12 --development slots --compare-skyforge --capture-tests --rounds 4 --prime-first control --prime-edit
```

For WSL2 use the standard Linux prepared driver, systemd user scopes,
and a Linux toolchain directory at the start of `PATH`. This machine's
`/tmp` was a tmpfs. The compiler and source fixture were on ext4.

```sh
export PATH="${CARGO_HOME:-$HOME/.cargo}/bin:/usr/local/bin:/usr/bin:/bin"
python3 tools/scaling.py prepare ripgrep --root target/rc2-rg --count 1
taskset -c 6,12 python3 tools/profile_processes.py --fixture target/rc2-rg --share --copies 1 --cpus 6 12 --compare-skyforge --capture-tests --rounds 4 --prime-first control --prime-edit --linux-cgroup
```

On each system repeat with `--prime-first skyforge`. Keep the CPU
limits identical between arms. For the separate correctness checks use
`python tools/check_macro_workers.py --cpus 6 12` with the matching
prepared driver. The [Windows](capture-exit-win.jsonl) and
[WSL2](capture-exit-linux.jsonl) checks use both direct and re-exported
macros. They check fresh static state, rebuilding a macro dependency,
EOF on stdin, embedded control bytes on both output streams, a regular
compiler error and a macro that exits the compiler with status zero.
Each failed request ran the macro once, and the next edit produced the
expected test output. These checks also close the session and verify
that its capture directory is gone.
