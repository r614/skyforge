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
python tools/profile_edit.py --itoa target/rc2-itoa --cpus 6 12 --modes auto
python tools/check_session_budget.py --itoa target/rc2-itoa --cpus 6 12 --first auto
python3 tools/check_linux_retention.py --cpus 6 12
python3 tools/check_session_pressure.py --cpus 6 12
```
