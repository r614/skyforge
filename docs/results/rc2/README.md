# Windows 0.0.2 follow-up

Three simultaneous itoa worktrees, Windows 11, 24 logical CPUs, Rust 1.100.1.
Each row shows medians over three warm edit waves. Cargo used its normal
scheduler. Skyforge had three compiler slots. Test execution and the opening
wave are outside these numbers. Peak commit is the Windows Job peak, not RSS.
The small fixture and short trials limit generalization.

| [Final comparison](test151.jsonl) | Wall seconds | CPU seconds | Peak commit MiB |
|---|---:|---:|---:|
| Cargo | 0.871 | 2.469 | 592 |
| sccache | 0.907 | 2.656 | 602 |
| CLI | 0.945 | 2.828 | 597 |
| Share | 1.008 | 2.797 | 586 |
| Prepared one-shot | 0.873 | 2.672 | 623 |
| Prepared session | 0.591 | 1.734 | 617 |

The standard wrapper reserves a link slot for the entire test compilation.
With [two slots](test101.jsonl) the third build waited. Moving to
[three slots](test111.jsonl) cut median wall time from 1.359 to 0.951 s
while peak commit rose from 411 to 631 MiB. Cargo measured 0.844 and
0.865 s respectively. These were separate runs on the same binaries.
The [new default](test131.jsonl) measured 0.963 s against Cargo at 0.852 s.
The remaining one-shot overhead has not been isolated.

A [standard session](test121.jsonl) already managed 0.541 s. The
[combined driver](test141.jsonl) measured 0.536 s in another wave.
The difference is too small to attribute a speedup to combining the hooks.
The session advantage includes persistent Cargo and worker reuse.

Run from a checkout with a prepared compiler and sccache installed.
Prime with one build at a time. The prepared session flag selects the
partition driver instead of the unmodified session driver.

```sh
cargo build --release --locked -j1
python tools/scaling.py prepare itoa --root scratch --count 3
python tools/scaling.py prime --root scratch --count 3 --batch 1 --modes cargo sccache cli share prepared session --prepared-session
python tools/scaling.py run --root scratch --count 3 --first-edit 151 --rounds 3 --jobs 3 --modes cargo sccache cli share prepared session --prepared-session > final.jsonl
```

To isolate admission, run only `--modes cargo cli` with `--link-jobs 2`
and then `--link-jobs 3` using distinct first edits.

# Windows 0.0.2 development measurements

Three simultaneous itoa worktrees, Rust 1.100.1, Windows 11, 24 logical CPUs.
Each cell is a median across three warm edit waves. Test execution was outside
the timed interval. [Raw results](itoa.jsonl) include the exact compiler,
checkout, executable digests and per-wave counters. These early binaries
precede the final changes to admission and compiler routing.

| Mode | Wall seconds | Process tree CPU seconds |
| --- | ---: | ---: |
| Cargo | 1.068 | 2.781 |
| sccache | 1.172 | 3.156 |
| CLI | 1.556 | 3.297 |
| Share | 1.659 | 3.219 |
| Prepared | 1.504 | 3.141 |

All three Skyforge configurations regressed on this workload. The small sample
cannot isolate the cost of link admission from other overhead.

A single-worktree ripgrep pilot also regressed. Recorded median wall times were
2.124 s for Cargo, 2.181 s for sccache, 2.237 s for CLI and 2.550 s for share.
The raw ripgrep file was lost in an unexpected shutdown. Treat those numbers
as provisional until repeated.

## Repeat with current binaries

Prepare the [compiler component](../../usage.md#repeat-tests-in-a-session)
first and make sccache available on PATH. Use an unused scratch directory.
The CLI defaults to the release binary. Pass --cli PATH to both prime and
run to test an installed binary. The prepared arm uses the source build.

```sh
cargo build --release --locked
python tools/scaling.py prepare itoa --root scratch --count 3
python tools/scaling.py prime --root scratch --count 3 --batch 1 --modes cargo sccache cli share prepared
python tools/scaling.py run --root scratch --count 3 --first-edit 70 --rounds 3 --modes cargo sccache cli share prepared > trial.jsonl
python tools/scaling.py summarize trial.jsonl
```
