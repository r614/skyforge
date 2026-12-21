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
