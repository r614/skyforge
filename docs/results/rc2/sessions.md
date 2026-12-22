# How many checkouts stay warm?

The previous launcher kept two Cargo sessions per user. A third
checkout could retain its incremental files but had to restart Cargo
on each edit. That happened even if the first two projects were idle.

In 0.0.2 the [launcher checks available memory](../../driver.md#worker-memory)
before starting another session. When at least three sessions are
present, Cargo sheds idle compiler workers after two seconds. The
graph stays available for up to ten seconds. The coordinator continues
to limit active compiler jobs separately.

## Third checkout

The probe opened three private copies of the pinned itoa revision one
at a time. The first two stayed open while the third received four
arithmetic edits, each followed by an unchanged request. The two-host
control and automatic mode used the same prepared components. The
control set `SKYFORGE_SESSION_LIMIT=2`. Each invocation had one Cargo
job, CPU affinity to logical CPUs 6 and 12, and a separate correctness
check outside the release `--no-run` timer. This isolates the cost of
restarting while the other two projects are idle. It does not measure
three simultaneous compiler jobs.

| Platform and policy | Edit ms | Tree CPU ms | Unchanged ms | Peak memory MiB | Retained MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Ubuntu on WSL2](budget-linux.jsonl), two hosts | 139 | 142.5 | 25 | 71.6 | 19.6 |
| Same, automatic | 106.5 | 108.3 | 2 | 74.1 | 29.9 |
| [Windows 11](budget-clean-win.jsonl), two hosts | 427.5 | 382.8 | 92.5 | 61.7 | 29.1 |
| Same, automatic | 288.5 | 265.6 | 15 | 61.6 | 49.2 |

Figures are medians. CPU, peak and retained memory cover the edited
requests, including the other two sessions. Linux peak is the cgroup
charge including file cache and the observer. Retention counts anonymous
pages of build processes. Windows peak is sampled private working set.
Windows retention is private commit in the Job. The metrics are not
directly comparable between platforms.

On WSL2 a warm edit improved by **1.31×**. The **12.5×** result is for
unchanged requests only. Keeping the extra process resident cost
2.5 MiB of peak charge and 10.3 MiB of anonymous memory during the burst.
After a three-second pause an unchanged check saw three Cargo processes
and no compiler, with 12.6 MiB retained. A fresh edit after that pause
took 111 ms and left 18.4 MiB resident. Both arms reached zero build
processes after idle expiry.

On Windows, edits improved by **1.48×** and unchanged requests by
**6.17×**. Peak private working set changed little and peak private
commit went from 222.3 to 219.3 MiB. Immediately after the edits,
private commit increased by 20.1 MiB. The same three-second pause
reduced it to 15.9 MiB with three Cargo processes and no compiler.
The unchanged check then took 29 ms. The next edit took 367 ms and
left 35.2 MiB of private commit. Each post-pause number describes
one observation. The tests verified the return value of the new
binary after compiler retirement and the disappearance of all hosts.

## Interruptions and pressure

A [temporary Linux user scope](budget-pressure-linux.jsonl) lowered
`memory.high` from 2 GiB to 1 GiB. The waiting host exited in 2.04 s,
the next command ran once in the foreground, and restoring headroom
allowed another host to start. The second reduction happened while
a build script was waiting inside a resumed request. It completed
successfully, the host exited, and the log contained exactly one entry
for each requested build. The probe did not allocate memory to force
system-wide pressure.

The [Windows](budget-guard-win.jsonl) and [WSL2](budget-guard-linux.jsonl)
clients recovered from a killed idle host and an unclaimed request.
A host killed after accepting the request returned an error to the
client in 254 ms and 308 ms respectively. Replaying that request could
have repeated a build script. Each case recorded exactly one script
execution and passed the next command. The [interruption test](restart.md#session-interruption)
explains how it controls the race.

In a separate [worker check](budget-worker-linux.jsonl), a 24 MiB
`memory.high` for just the compiler caused the worker to retire after
a successful build. The new worker preserved an explicit allocator
setting. The check compiled and ran a consumer of the library after
each change.

The prepared MSVC driver also passed the [41 reset checks](budget-link-foreground.jsonl)
and [39 forced shutdown checks](budget-link-retire.jsonl). With two
long-lived hosts open, the test limits a third request to the foreground
and verifies that it leaves the existing link slot intact. The first
edit after the 32-command rotation linked incrementally. See the
[linker reproduction steps](restart.md#scoped-check).

## Cleaning or copying a target

A live Cargo graph used to remember the selected directory after
`cargo clean`. That left a rebuilt target without its checkout marker.
Copying a peer's target there could then run the peer's executable.
On both Windows and WSL2 the old executable returned `1` for an included
file that contained `0` in the local copy.

The [reset probe](../../../tools/check_session_reset.py) uses two
temporary packages with identical manifests. It builds the peer after
writing the local source, so the copied fingerprints can look fresh.
The probe also restores the previous marker timestamp. The prepared
Cargo component now checks the directory type and all 32 bytes of the
expected marker on graph reuse.

All seven requests ran the correct test on [WSL2](reset-current-linux.jsonl),
[Windows](reset-current-win.jsonl), and [Windows with MSVC slots](reset-slots-win.jsonl).
The same host reselected the workspace after both resets. The clean
target regained its marker. The copied target kept the peer's marker
and Cargo created a separate local fingerprint directory. Each following
request reported a graph hit. These timings include the actual test.
They check correctness and do not measure a speedup.

To include the MSVC check, use the [prepared bitcode driver](restart.md#scoped-check)
and run `python tools/check_session_reset.py --slots --launcher target/experiment/release/skyforge.exe --cpus 6 12`.

## Closing idle sessions

[`skyforge session shutdown`](../../usage.md#close-idle-sessions)
sends an idle host a file notification in the current user's private
session directory. It never sends a PID or a compiler command. The host
has to withdraw its own idle ticket to shut down, exactly as on idle
expiry. A concurrent client can win the ticket first. The shutdown
command waits up to 15 seconds for the selected directories to disappear.
It reports a timeout if cleanup is still pending. It cannot prevent
another caller from starting a new host.

| Two idle copies after cleaning and replacing a target | Close both, ms | First edited test after restart, ms |
| --- | ---: | ---: |
| [Windows](close-reset-win.jsonl) | 28 | 434 |
| [Windows with MSVC slots](close-reset-slots-win.jsonl) | 32 | 466 |
| [WSL2](close-reset-linux.jsonl) | 26 | 93 |

Each cell is one observation, including command startup. The first
post-shutdown edit ran the new test in a fresh session. A second
shutdown closed that host, then an immediate third found none.
These are restart checks, separate from warm edit measurements.

Both [Windows](close-shutdown-win.jsonl) and [WSL2](close-shutdown-linux.jsonl)
skipped a busy host while its build script waited for the client.
The script ran once, the client got the correct result and the next
shutdown closed the now-idle host. The WSL2 probe also suspended the
idle host, sent shutdown, let another client claim the ticket and
resumed the host. The client completed in 84 ms. The script executed
once and the host then exited. Each profile was disposable.

A [two-target MSVC run](close-pair-slots-win.jsonl) also exercised
early compiler retirement. Explicit shutdown took 48 ms before a
restart and 41 ms before resetting only the saved records. Both
targets linked incrementally on restart, both required a full link
after record removal and both updated incrementally again on the next
edit. All 16 executions matched their independent expected values.

## Resetting saved links

Use [`skyforge session reset`](../../usage.md#reset-a-session) to close idle
sessions and forget the optional MSVC link histories in your user profile.
If any session is busy the command returns an error before clearing
records. An idle session can close even when another one is busy.
The [Windows](reset-busy-win.jsonl) and [WSL2](reset-busy-linux.jsonl)
checks held a build script open during reset, verified that a saved record
was untouched and observed a single script execution.

On Windows the reset opens the current format's recognized files
exclusively before clearing any. It checks for a plain directory, a
single link, a valid length and the `SFLINK05` header. It keeps the
eight-byte header as the compiler does when consuming a record. The
[filesystem test](../../../tests/cargo.rs) checks a locked record,
a hard link, unknown layouts, other files and a second reset.

| One idle session | Reset ms | Preserved files | First edit after reset ms |
| --- | ---: | ---: | ---: |
| [Windows](reset-explicit-win.jsonl) | 25 | 18 | 349 |
| [Windows with MSVC slots](reset-explicit-slots-win.jsonl) | 25 | 20 | 406 |
| [WSL2](reset-explicit-linux.jsonl) | 23 | 18 | 74 |

These are individual observations on small disposable copies. The
checks compared identities, lengths, timestamps and SHA-256 digests
of test executables and incremental objects. The MSVC run also checked
the link databases. The next command used a fresh session and its
executable returned the updated value.

The [two-target check](reset-pair-slots-win.jsonl) exercised the
commands with two retained compiler slots and early worker retirement.
Shutdown took 53 ms and preserved both incremental links through a
restart. Reset took 55 ms and cleared two records. The next edit did
two full links and the following edit did two incremental links.
All 16 executions matched their independent expected results.

## Reproduce

Use a 0.0.2 [prepared component](../../driver.md#isolated-compiler-experiments)
and the [pinned itoa fixture](linux-memory.md#reproduce). The three-host
probe checks that sufficient headroom is available to retain all three.
Choose one or two permitted CPUs and run each command separately.
The final two commands require systemd user scopes and cgroup v2.
Their limits apply only to the disposable scopes they create.

```sh
python tools/check_session_shutdown.py --cpus 6 12
python tools/check_session_reset.py --cpus 6 12
# Windows, using the prepared MSVC bitcode driver
python tools/check_session_reset.py --slots --launcher target/experiment/release/skyforge.exe --cpus 6 12
python tools/check_link_targets.py --share --resume --retire --shutdown --cpus 6 12
python tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --modes auto
python tools/check_session_budget.py --itoa target/rc2-itoa --cpus 6 12 --first auto
python3 tools/check_linux_retention.py --cpus 6 12
python3 tools/check_session_pressure.py --cpus 6 12
```

## Two checkouts under a 3 GiB limit

On two CPUs the glibc Linux executor normally keeps at most one test
compiler per checkout. Charging two for every idle Cargo session used
the full 3 GiB headroom estimate before admitting a second checkout.
In the [earlier ripgrep run](rg-default-paired-linux.jsonl) only one
session stayed warm and a pair of unchanged requests took 44.9 ms.
Both the [archive change](archives.md) and the budget adjustment landed
between that observation and the following comparisons.

A session now records the number of worker slots it reserves in the
existing liveness marker. The launcher reads that byte through the
descriptor already used to check the owner, only when assessing the
idle pool. The allowance is still one eighth of available memory.
With two CPUs and the automatic worker setting, a host now counts as
128 MiB. An eight-worker host counts as 576 MiB even when a project
using one worker is the next to start. The coordinator still limits
active compilations independently.

The [controlled itoa probe](budget-compact-linux.jsonl) compared an
explicit limit of one host with automatic retention, one invocation
at a time under a 3 GiB limit. It requested three Cargo jobs on two
CPUs to test that worker reservation stays bounded. The second copy's
four edits took a median 142 → 110.5 ms, using 144 → 113 ms of CPU.
Unchanged requests went from 26 → 2 ms. The extra host and compiler
cost memory. The sampled anonymous peak rose from 33.3 to 36.7 MiB,
and the idle footprint rose from 9.5 to 20.2 MiB.

> **Benchmark correction.** The two ripgrep runs below charged stock
> Cargo for [three extra compiler probes](probes.md) on each request.
> Use the [updated comparison](dependencies.md) for current timings.

We then compared two simultaneous ripgrep builds with stock incremental
Cargo on WSL2. Each arm had two CPUs, its own 3 GiB cgroup and no swap.
Neither reported a limit event or OOM kill. Both sides used Cargo's
default job count. We excluded initial builds, one priming edit and
the runtime checks. Each row is the median of four pairs.

| Setup order, Cargo → Skyforge | Edited wall ms | Tree CPU ms | Sampled compiler CPU ms | Sampled linker CPU ms | Peak anonymous MiB | Unchanged wall ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Skyforge first](rg-compact-linux.jsonl) | 374.8 → 365.0 | 698.8 → 666.1 | 455 → 480 | 85 → 80 | 225.8 → 201.2 | 42.8 → 8.4 |
| [Cargo first](rg-compact-reverse-linux.jsonl) | 388.1 → 379.5 | 713.3 → 686.3 | 460 → 500 | 90 → 90 | 229.6 → 199.6 | 41.8 → 9.4 |

The earlier measurements suggested a 2–3% edit speedup. With the probe
cache working, one setup order showed a small slowdown and the other
a 3.3% improvement. Unchanged requests benefited in both orders.
Two idle Cargo sessions retained 19.3–19.5 MiB of anonymous memory
after the edits. No build processes remained after expiry. Total
peak cgroup charges went from 843 to 966 MiB with Skyforge first,
and from 1,265 to 862 MiB with Cargo first. The scope starting first
also carried more file cache into the warm edits in each experiment.

The [pressure check](budget-compact-pressure-linux.jsonl) retired the
idle host in 2.04 s after lowering `memory.high` to 1 GiB. An accepted
build completed once under the same pressure. A [worker check](budget-compact-retention-linux.jsonl)
separately confirmed retirement, recovery and respect for an existing
allocator setting.

Use the [ext4 setup and pinned ripgrep fixture](archives.md#reproduce)
and the [pinned itoa fixture](linux-memory.md) with the prepared
components. Run these one at a time. Repeat the ripgrep command with
`--prime-first cargo`.

```sh
taskset -c 6,12 python3 tools/check_session_budget.py --itoa target/rc2-itoa --rounds 4 --cpus 6 12 --compact
taskset -c 6,12 python3 tools/profile_processes.py --fixture target/rc2-rg --share --copies 2 --cpus 6 12 --rounds 4 --prime-first skyforge --prime-edit --cargo-default-jobs --linux-cgroup --scope-memory-mib 3072
```
