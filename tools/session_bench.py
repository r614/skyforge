"""Paired, unrestricted warm Cargo vs fixed-command Skyforge sessions."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import socket
import subprocess
import sys
import tempfile
import threading
from time import perf_counter_ns

import oss
import parallel
from rustc import STABLE, SUFFIX

BIN = oss.ROOT / "target/stable/release"
CARGO = BIN / ("skyforge-cargo" + SUFFIX)
DRIVER = BIN / ("skyforge-rustc" + SUFFIX)
LAUNCHER = BIN / ("skyforge" + SUFFIX)
DEFAULTS = ("cargo", "graph", "worker", "split", "scheduled")
MODES = (*DEFAULTS, "link")


def configure(mode, env, args):
    if mode == "cargo":
        return
    env.update(SKYFORGE_SESSION_TRACE="1", SKYFORGE_SESSION_IDLE="600")
    if mode == "graph":
        return
    env.update(RUSTC=str(DRIVER), SKYFORGE_RUSTC_WORKERS=str(args["workers"]))
    if mode in ("split", "scheduled", "link"):
        env["SKYFORGE_TEST_RUNTIME"] = "1"
    if mode == "link":
        env["SKYFORGE_MSVC_INCREMENTAL"] = "force"
    if mode == "scheduled":
        env.update(SKYFORGE_NATIVE_SCHEDULE="1", SKYFORGE_LINK_JOBS=str(args["links"]),
                   SKYFORGE_PORT=str(args["port"]))
        if args["cargo_jobs"] is not None:
            env["CARGO_BUILD_JOBS"] = str(args["cargo_jobs"])


class Session:
    def __init__(self, mode, *, launcher=LAUNCHER):
        self.mode = mode
        self.launcher = launcher
        self.child = None
        self.cycle = 0
        self.runtime = None
        self.image = None

    def run(self, tree, env, cmd):
        self.cycle += 1
        marker = f"skyforge: ready cycle={self.cycle}".encode()
        lines = []
        marks = {}
        start = perf_counter_ns()
        if not self.child:
            env.pop("SKYFORGE_TRACE_TAG", None)
            first = [CARGO, "test", "--skyforge-session", *cmd[2:]]
            if self.mode == "scheduled":
                # Time the actual user-facing entry point, including the
                # once-per-session version checks and parent launch.
                env.pop("RUSTC", None)
                first = [self.launcher, "session", *cmd[1:]]
            self.child = subprocess.Popen(first,
                                          cwd=tree, env=env, stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        else:
            self.child.stdin.write(b"\n")
            self.child.stdin.flush()
        for line in self.child.stdout:
            if line.strip() == marker:
                break
            oss.mark(marks, line, start)
            lines.append(line)
        else:
            raise RuntimeError(f"session exited in {tree} ({self.child.wait()})\n"
                               + b"".join(lines).decode("utf-8", errors="replace"))
        elapsed = (perf_counter_ns() - start) // 1000
        output = b"".join(lines).decode("utf-8", errors="replace")
        events = [oss.counters(line) for line in output.splitlines()
                  if line.startswith("skyforge: session cycle=")]
        if len(events) != 1 or events[0].get("cycle") != self.cycle:
            raise RuntimeError("ambiguous session counters\n" + output)
        self.events = events[0]
        if sys.platform == "win32":
            launches = re.findall(r"^\s*(?:Running|Executable) .*\((.*\.exe)\)\s*$", output, re.M)
            if len(launches) != 1:
                raise RuntimeError(f"missing unambiguous test image in {output}")
            self.image = tree / launches[0]
        return elapsed, output, marks

    def audit(self):
        # This runs after both the wall and CPU timers, including on edits.
        # Keep storage identity separate from compiler and graph hit counts.
        if self.image is not None:
            data = self.image.read_bytes()
            self.events["image_bytes"] = len(data)
            dlls = [p for p in self.image.parent.glob("sf_test_*.dll") if p.name.encode() in data]
            self.events["runtime_imported"] = len(dlls)
            if len(dlls) == 1:
                info = dlls[0].stat()
                identity = (info.st_dev, info.st_ino, info.st_mtime_ns)
                self.events["runtime_same_file"] = identity == self.runtime
                self.runtime = identity
            else:
                self.runtime = None

    def close(self):
        if self.child:
            self.child.stdin.close()
            tail = self.child.stdout.read()
            if self.child.wait() or tail.strip():
                raise RuntimeError(f"session shutdown failed: {tail!r}")
            self.child.stdout.close()


class Meter:
    """Start one job for the lifetime of each arm after cold preparation."""
    def __init__(self, profiler=None, *, timeline=False, disk_sample=None, attribute_commit=False):
        self.profiler = profiler
        self.timeline = timeline
        self.disk_sample = disk_sample
        if disk_sample and not timeline:
            raise ValueError("disk counters require a timeline")
        self.commit = {} if attribute_commit else None
        self.totals, self.sample = parallel.accounting(live=True, profiler=profiler, commit=self.commit)
        if timeline and (not self.sample or not profiler):
            raise ValueError("timeline requires Windows CPU profiling")

    def start(self):
        if self.sample:
            if self.profiler is not None:
                self.profiler.reset()
                self.sample()
                self.profiler.initial = False
                self.host_start = self.profiler.psutil.cpu_times()
            self.stop = threading.Event()
            self.error = None
            if self.timeline:
                self.series = []
                self.disk_start = self.profiler.psutil.disk_io_counters()
                if self.disk_sample:
                    self.disk_sample(prime=True)
            self.start_usage = self.totals()
            self.at_peak = {}
            self.peak = [0, 0, 0]  # Private commit, working set, optional private working set.
            self.area = [0, 0, 0]  # Twice the trapezoidal integral in byte-nanoseconds.
            self.previous = None
            self.sample_count = 0
            self.last_sample_ns = perf_counter_ns()
            self.origin_ns = self.last_sample_ns
            self.next_ns = self.origin_ns
            self.longest_gap_ns = 0
            self.thread = threading.Thread(target=self.sample_loop, daemon=True)
            self.thread.start()

    def record_sample(self):
        current = self.sample()
        now = perf_counter_ns()
        interval = now - self.last_sample_ns
        self.longest_gap_ns = max(self.longest_gap_ns, interval)
        # Use every memory sample, including the final one. The timeline
        # is deliberately sparser. Approximate the brief interval before
        # the first observation at that observation's value.
        previous = self.previous or current
        for i, size in enumerate(current):
            self.area[i] += interval * (previous[i] + size)
        self.previous = current
        self.last_sample_ns = now
        self.sample_count += 1
        # Save one simultaneous observation. Summing each executable's
        # individual peak would overstate the Job's private commitment.
        if self.commit is not None and current[0] > self.peak[0]:
            self.at_peak = self.commit.copy()
        self.peak = list(map(max, self.peak, current))
        if self.timeline and now >= self.next_ns:
            self.next_ns = now + 250_000_000
            usage = self.totals()
            psutil = self.profiler.psutil
            cpu = psutil.cpu_times()
            disk = psutil.disk_io_counters()
            point = {k: usage[k] - self.start_usage[k]
                     for k in ("tree_cpu_us", "kernel_cpu_us", "read_bytes", "write_bytes")}
            point.update(us=(now - self.origin_ns) // 1000, private_bytes=current[0],
                         ws_bytes=current[1], host_available_bytes=psutil.virtual_memory().available,
                         page_faults=(usage["page_faults"] - self.start_usage["page_faults"]) % 2**32,
                         host_idle_us=round((cpu.idle - self.host_start.idle) * 1e6))
            if len(current) == 3:
                point["private_ws_bytes"] = current[2]
            if disk and self.disk_start:
                # The pinned Windows psutil divides DISK_PERFORMANCE
                # times by 10,000,000. Keep the native values separate
                # from our own microsecond clocks.
                point.update(host_read_bytes=disk.read_bytes - self.disk_start.read_bytes,
                             host_write_bytes=disk.write_bytes - self.disk_start.write_bytes,
                             host_reads=disk.read_count - self.disk_start.read_count,
                             host_writes=disk.write_count - self.disk_start.write_count,
                             host_read_time_raw=disk.read_time - self.disk_start.read_time,
                             host_write_time_raw=disk.write_time - self.disk_start.write_time)
            # Skip the near-zero interval between priming and sample 0.
            if self.disk_sample and self.series:
                point["disk"] = self.disk_sample()
            self.series.append(point)
        return current

    def sample_loop(self):
        try:
            if self.profiler is not None:
                self.profiler.sampling_thread()
            while True:
                self.record_sample()
                if self.stop.wait(0.008):
                    return
        except Exception as exc:
            self.error = exc

    def finish(self):
        if not self.sample:
            # RUSAGE_CHILDREN omits a still-running child. Do not report
            # incomplete CPU/memory totals on platforms without a job.
            return {}
        self.stop.set()
        self.thread.join()
        if self.error:
            raise RuntimeError("resource sampling failed") from self.error
        after = self.totals()
        private, ws, *resident = self.record_sample()
        after["memory_window_us"] = (self.last_sample_ns - self.origin_ns) // 1000
        after["private_byte_seconds"] = self.area[0] // 2_000_000_000
        after["ws_byte_seconds"] = self.area[1] // 2_000_000_000
        if resident:
            after["private_ws_byte_seconds"] = self.area[2] // 2_000_000_000
            after.update(sampled_peak_private_ws_bytes=self.peak[2], retained_private_ws_bytes=resident[0])
        if self.commit is not None:
            after.update(commit_at_peak_bytes=self.at_peak, retained_commit_bytes=self.commit.copy())
        if self.timeline:
            after["timeline"] = self.series
        after["page_faults"] = (after["page_faults"] - self.start_usage["page_faults"]) % 2**32
        for name in ["tree_cpu_us", "user_cpu_us", "kernel_cpu_us", "read_bytes", "write_bytes"]:
            after[name] -= self.start_usage[name]
        if self.profiler is not None:
            # Host counters include the build, other active programs and the OS.
            # Do not attribute an unrelated delay or CPU usage to the compiler.
            host = self.profiler.psutil.cpu_times()
            after["host_busy_us"] = round(1e6 * ((host.user - self.host_start.user)
                                                 + (host.system - self.host_start.system)))
            after["host_idle_us"] = round(1e6 * (host.idle - self.host_start.idle))
            after["observed_cpu_us"] = self.profiler.finish()
            after["sampler_above_normal"] = self.profiler.above_normal
            after["observed_processes"] = self.profiler.process_counts
            after["observed_io_bytes"] = self.profiler.io_bytes
            after["process_spans_us"] = self.profiler.spans
        return dict(after, memory_samples=self.sample_count,
                    max_sample_gap_us=self.longest_gap_ns // 1000,
                    sampled_peak_private_bytes=self.peak[0], sampled_peak_ws_bytes=self.peak[1],
                    retained_private_bytes=private, retained_ws_bytes=ws)


def worker():
    args = json.loads(sys.stdin.readline())
    name, mode = args["project"], args["mode"]
    project = oss.PROJECTS[name]
    trees = list(map(Path, args["trees"]))
    original = (trees[0].parent / "base" / project.source).read_text(encoding="utf-8")
    env = os.environ.copy()
    configure(mode, env, args)
    sessions = {tree: Session(mode) for tree in trees} if mode != "cargo" else {}
    # A disabled rustc probe cache can artificially inflate the stock baseline.
    # Verify it outside timing, with the ordinary Cargo target layout.
    probes = {}
    if not sessions:
        for tree in trees:
            probe = tree / "target/skyforge/.rustc_info.json"
            probes[probe] = probe.read_bytes()
    meter = Meter()

    def invoke(tree, child, cmd):
        if not sessions:
            return oss.timed_test(tree, child, cmd)
        return sessions[tree].run(tree, child, cmd)

    def finish():
        usage = meter.finish()
        for probe, expected in probes.items():
            if probe.read_bytes() != expected:
                raise RuntimeError(f"stock Cargo rewrote its compiler probes in {probe}")
        if sessions:
            for session in sessions.values():
                session.audit()
            usage["session"] = [unit.events for unit in sessions.values()]
        return usage

    try:
        for line in sys.stdin:
            request = json.loads(line)
            label = dict(project=name, mode=mode, agents=len(trees), trial=request["trial"],
                         scenario=request["scenario"])
            meter.start()
            oss.wave(None, env, project, trees, original, label, request["edit"], finish, invoke=invoke)
    finally:
        for session in sessions.values():
            session.close()


def seed(env, args, tree):
    child = env.copy()
    mode, name = args["mode"], args["project"]
    configure(mode, child, args)
    # Run once in a disposable process so no cold build or rustc probe is
    # charged to an arm's windows job peak. Keep the exact per-arm target.
    label = dict(project=name, mode=mode, agents=1, trial=-3, scenario="seed")
    project = oss.PROJECTS[name]
    original = (tree.parent / "base" / project.source).read_text(encoding="utf-8")
    def prepare(tree, env, cmd):
        if mode == "scheduled":
            # Let the same Cargo workspace select its own private directories.
            initial = Session(mode)
            try:
                return initial.run(tree, env, cmd)
            finally:
                initial.close()
        return oss.timed_test(tree, env, cmd)

    oss.wave(None, child, project, [tree], original, label, "seed",
             launcher=CARGO if mode != "cargo" else None, invoke=prepare)


def run(root, name, env, args):
    project = oss.PROJECTS[name]
    count = args.agents * len(args.modes)
    copies, _, sha = oss.prepare(root, name, project, env, count, copies=True)
    with socket.socket() as service:
        service.bind(("127.0.0.1", 0))
        port = service.getsockname()[1]
    configs = {}
    for i, mode in enumerate(args.modes):
        group = copies[1 + i * args.agents:1 + (i + 1) * args.agents]
        configs[mode] = dict(project=name, mode=mode, trees=list(map(str, group)),
                             port=port, workers=args.workers, links=args.links,
                             cargo_jobs=args.cargo_jobs)
    oss.emit(project=name, revision=project.revision, lock_sha256=sha, agents=args.agents,
             modes=args.modes, rounds=args.rounds, platform=platform.platform(),
             logical_cpus=os.cpu_count(), git=oss.command(root, env, "git", "--version").strip(),
             workers=args.workers, links=args.links, scheduled_cargo_jobs=args.cargo_jobs,
             python=platform.python_version(),
             rustc=oss.command(root, env, "rustc", "-vV").strip(),
             cargo=oss.command(root, env, "cargo", "-Vv").strip(),
             fork=oss.command(root, env, CARGO, "-V").strip(),
             launcher_sha256=hashlib.sha256(LAUNCHER.read_bytes()).hexdigest(),
             driver_sha256=hashlib.sha256(DRIVER.read_bytes()).hexdigest(),
             fork_sha256=hashlib.sha256(CARGO.read_bytes()).hexdigest())
    for config in configs.values():
        for tree in config["trees"]:
            seed(env, config, Path(tree))

    arms = {}
    manifest = None

    def wave(mode, trial, scenario):
        nonlocal manifest
        arm = arms[mode]
        arm.stdin.write(json.dumps(dict(scenario=scenario, trial=trial, edit=trial + 10)) + "\n")
        arm.stdin.flush()
        received = arm.stdout.readline()
        if not received:
            raise RuntimeError(f"{name} {mode} lost benchmark worker")
        row = json.loads(received)
        if manifest is None:
            manifest = row["tests_sha256"]
        if manifest != row["tests_sha256"]:
            raise RuntimeError("test names or outcomes differ between trials or modes")
        if scenario != "open" and mode != "cargo" and not all(e["graph_hit"] for e in row["session"]):
            raise RuntimeError(f"expected reuse of the validated graph in {name} {mode}: {row}")
        oss.emit(**row)

    try:
        for mode, config in configs.items():
            arms[mode] = subprocess.Popen([sys.executable, __file__, "--worker"], env=env,
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            arms[mode].stdin.write(json.dumps(config) + "\n")
            wave(mode, -2, "open")
        for trial in range(-1, args.rounds):
            order = args.modes if trial % 2 == 0 else args.modes[::-1]
            for mode in order:
                wave(mode, trial, "edit")
            for mode in order[::-1]:
                wave(mode, trial, "unchanged")
    finally:
        for arm in arms.values():
            arm.stdin.close()
        failures = [mode for mode, arm in arms.items() if arm.wait() != 0]
        if failures and not sys.exc_info()[0]:
            raise RuntimeError(f"benchmark worker failure: {failures}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("projects", nargs="+", choices=oss.PROJECTS)
    parser.add_argument("--modes", nargs="+", choices=MODES, default=list(DEFAULTS))
    parser.add_argument("--agents", type=int, default=3)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--links", type=int, default=2)
    parser.add_argument("--cargo-jobs", type=int,
                        help="per-copy Cargo jobs for scheduled sessions only, leaving stock Cargo unrestricted")
    parser.add_argument("--rounds", type=int, default=5)
    args = parser.parse_args()
    if args.cargo_jobs is not None and ("scheduled" not in args.modes or not 1 <= args.cargo_jobs <= 256):
        parser.error("--cargo-jobs requires scheduled mode and a count from 1 to 256")
    if not (1 <= args.agents <= 32 and 1 <= args.rounds <= 100 and 1 <= args.workers <= 8
            and 1 <= args.links <= 256 and len(set(args.modes)) == len(args.modes)):
        parser.error("invalid count or duplicate mode")
    if sys.platform != "win32" and any(mode in ("split", "scheduled", "link") for mode in args.modes):
        parser.error("the split test runtime currently requires Windows MSVC")
    env = parallel.environment()
    env["CARGO_HOME"] = str(oss.ROOT / "target/benchmark-cargo")
    if (oss.command(oss.ROOT, env, "rustc", "-vV") != oss.command(oss.ROOT, env, DRIVER, "-vV")
            or f"cargo {STABLE} " not in oss.command(oss.ROOT, env, "cargo", "-V")
            or "(Skyforge)" not in oss.command(oss.ROOT, env, CARGO, "-V")):
        parser.error("expected matched, prepared stable toolchains")
    for name in args.projects:
        with tempfile.TemporaryDirectory(prefix="sf-session-") as tmp:
            run(Path(tmp).resolve(), name, env, args)


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker()
    else:
        main()
