"""Linux cgroup accounting for profile_processes. Sample from outside the measured scope."""
from collections import Counter
from contextlib import AbstractContextManager, ExitStack
import json
import os
from pathlib import Path
import select
import sys
import time

from linux_meter import LinuxMeter


class Channel(AbstractContextManager):
    def send(self, payload):
        print(json.dumps(payload), flush=True)

    def recv(self):
        line = sys.stdin.readline()
        return json.loads(line) if line else None

    def __exit__(self, *args):
        pass


def worker(measure):
    cfg = json.loads(sys.stdin.readline())
    with ExitStack() as stack:
        meter = LinuxMeter(cfg["unit"], stack)
        channel = Channel()
        channel.send((str(meter.folder), os.getpid(), sorted(os.sched_getaffinity(0))))
        measure(channel, cfg["command"], list(map(Path, cfg["trees"])), os.environ,
                cfg["timeout"], linux=meter)


class Observer:
    def __init__(self, stack, mode, settings, command, trees, timeout, mappings=False, memory_mib=None):
        self.mappings = mappings
        from compare import arm
        cfg = dict(mode=mode, linux_cgroup=True, command=list(map(str, command)),
                   trees=list(map(str, trees)), timeout=timeout, scope_memory_mib=memory_mib)
        self.proc = stack.enter_context(arm(settings, cfg, Path(__file__).with_name("profile_processes.py")))
        self.proc.stdin.flush()
        reply = self.proc.stdout.readline()
        if not reply:
            raise RuntimeError("unable to start cgroup observer")
        folder, self.worker, cpus = json.loads(reply)
        if set(cpus) != os.sched_getaffinity(0):
            raise RuntimeError("scope changed CPU affinity")
        self.members = Path(folder) / "cgroup.procs"
        self.memory_mib = memory_mib
        if memory_mib is not None:
            # Fail before issuing the first build if systemd did not
            # actually apply the requested per-arm budget.
            limit = (Path(folder) / "memory.max").read_text().strip()
            swap = (Path(folder) / "memory.swap.max").read_text().strip()
            if limit != str(memory_mib * 2**20) or swap != "0":
                raise RuntimeError(f"unexpected memory limits {limit}, swap {swap}")
        self.page = os.sysconf("SC_PAGE_SIZE")
        self.tick_ms = 1000 / os.sysconf("SC_CLK_TCK")

    def sample(self):
        rss = anon = compiler = cargo = 0
        for pid in self.members.read_text().split():
            if int(pid) == self.worker:
                continue
            folder = Path("/proc") / pid
            try:
                stat = (folder / "stat").read_text().rsplit(")", 1)
                name, fields = stat[0].split("(", 1)[1], stat[1].split()
                status = (folder / "status").read_text()
            except (FileNotFoundError, ProcessLookupError):
                continue
            if name == "cargo" and int(fields[1]) != self.worker:
                # A child can still have Cargo's name between fork and exec.
                # The direct Cargo command is a child of the observer.
                name = "cargo/child"
            elif name in ("skyforge-rustc", "rustc"):
                name = "rustc/compiler"
            elif name in ("rust-lld", "ld.lld", "ld", "cc", "collect2", "gcc", "ld.bfd"):
                name = "link"
            # stat fields 14/15 include all threads. Track start time too,
            # and subtract idle workers' accumulated ticks once per wave.
            key = pid, fields[19]
            ticks = int(fields[11]) + int(fields[12])
            self.names[key] = name
            self.ticks[key] = ticks
            rss += int(fields[21]) * self.page
            for line in status.splitlines():
                if line.startswith("RssAnon:"):
                    size = int(line.split()[1]) * 1024
                    anon += size
                    if name == "rustc/compiler":
                        compiler += size
                    elif name in ("cargo", "skyforge-cargo"):
                        cargo += size
                    break
        self.peak = max(self.peak, rss)
        self.peak_anon = max(self.peak_anon, anon)
        self.peak_compiler = max(self.peak_compiler, compiler)
        self.peak_cargo = max(self.peak_cargo, cargo)
        self.samples += 1
        return rss, anon

    def charged(self):
        # memory.peak includes the page cache, kernel and supervisor. Track
        # charges before and after the command without subtracting them
        # from the kernel's peak. Sampling alone cannot split that peak.
        folder = self.members.parent
        stats = dict(line.split() for line in (folder / "memory.stat").read_text().splitlines())
        # mapped and dirty are subsets of file. Do not add any of those
        # subcategories to memory.current or infer peak RSS from its value.
        values = {key: int(stats[key]) for key in
                  ("anon", "file", "file_mapped", "file_dirty", "shmem", "kernel", "pagetables")
                  if key in stats}
        values["total"] = int((folder / "memory.current").read_text())
        return values

    def mapping_detail(self):
        # Diagnostic only. Reading page tables takes time and the processes
        # may change between the memory.stat read and the last mapping.
        groups = dict.fromkeys(("supervisor", "cargo", "library", "test", "link", "other"), 0)
        missing = 0
        for pid in self.members.read_text().split():
            path = Path("/proc") / pid
            try:
                name = (path / "comm").read_text().strip()
                if int(pid) == self.worker:
                    group = "supervisor"
                elif name in ("skyforge-rustc", "rustc"):
                    argv = (path / "cmdline").read_bytes().split(b"\0")
                    group = "test" if b"--test" in argv else "library"
                elif name in ("cargo", "skyforge-cargo"):
                    group = "cargo"
                elif name in ("rust-lld", "ld.lld", "ld", "cc", "collect2", "gcc", "ld.bfd"):
                    group = "link"
                else:
                    group = "other"
                rollup = (path / "smaps_rollup").read_text()
                anonymous = next(line for line in rollup.splitlines() if line.startswith("Anonymous:"))
                groups[group] += int(anonymous.split()[1])
            except (OSError, StopIteration):
                missing += 1
        end = int(self.members.with_name("memory.current").read_text())
        return dict(maps_missing=missing, maps_end_mib=end / 2**20,
                    **{f"maps_{key}_anon_mib": value / 1024 for key, value in groups.items()})

    def wait_for_shutdown(self):
        # Read PSS only after the last timed wave. Do not charge the
        # Python supervisor or double-count shared libraries as private.
        processes = set(map(int, self.members.read_text().split())) - {self.worker}
        sizes = Counter()
        for pid in processes:
            try:
                lines = (Path("/proc") / str(pid) / "smaps_rollup").read_text().splitlines()
            except OSError:
                sizes.clear()
                break
            for line in lines:
                key, _, value = line.partition(":")
                if key in {"Pss", "Pss_Anon", "Pss_File", "Private_Dirty", "Private_Clean"}:
                    sizes[f"idle_{key.lower()}_mib"] += int(value.split()[0]) / 1024
        # The supervisor stays in the scope through this check. It reads
        # stdin, using no CPU to poll the processes that are exiting.
        deadline = time.monotonic() + 16
        while True:
            members = set(map(int, self.members.read_text().split()))
            if members == {self.worker}:
                break
            if self.worker not in members or time.monotonic() >= deadline:
                raise RuntimeError("observer disappeared or build processes outlived the idle deadline")
            time.sleep(.1)
        pressure = {}
        if self.memory_mib is not None:
            events = (self.members.parent / "memory.events").read_text().splitlines()
            counts = dict(line.split() for line in events)
            pressure = dict(scope_memory_mib=self.memory_mib, limit_events=int(counts["max"]),
                            oom_kills=int(counts["oom_kill"]))
        return dict(idle_processes=len(processes), build_processes=0, **pressure,
                    **{key: round(size, 3) for key, size in sizes.items()},
                    **{f"charged_{key}_mib": round(n / 2**20, 3) for key, n in self.charged().items()})

    def send(self, request):
        self.resident = self.charged()
        self.high = self.resident
        if self.mappings:
            self.detail = self.mapping_detail()
        self.names, self.ticks = {}, {}
        self.peak = self.peak_anon = self.peak_compiler = self.peak_cargo = self.samples = 0
        self.sample()
        self.before = self.ticks.copy()
        self.proc.stdin.write(json.dumps(request) + "\n")
        self.proc.stdin.flush()

    def poll(self, timeout):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            if select.select([self.proc.stdout], [], [], .004)[0]:
                return True
            self.sample()
            # Read smoothed category values only on a new high. This is
            # an observed point, distinct from the kernel's exact peak.
            current = int(self.members.with_name("memory.current").read_text())
            if current > self.high["total"]:
                values = self.charged()
                if values["total"] > self.high["total"]:
                    self.high = values
                    if self.mappings:
                        self.detail = self.mapping_detail()
        return False

    def recv(self):
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("cgroup worker exited without a measurement")
        rss, anon = self.sample()
        row, latencies = json.loads(line)
        after = self.charged()
        high = max(self.high, after, key=lambda v: v["total"])
        if self.mappings:
            row.update(self.detail if high is self.high else self.mapping_detail())
        for when, values in (("before", self.resident), ("observed", high), ("after", after)):
            row.update({f"charged_{key}_{when}_mib": n / 2**20 for key, n in values.items()})
        # Short-lived processes can be missed. Keep sampled per-process
        # attribution distinct from the kernel's full cgroup CPU count.
        def cpu(label):
            return self.tick_ms * sum(self.ticks[k] - self.before.get(k, 0)
                                      for k, name in self.names.items() if name == label)
        row.update(sampled_peak_rss_mib=self.peak / 2**20, retained_rss_mib=rss / 2**20,
                   sampled_peak_anon_mib=self.peak_anon / 2**20, retained_anon_mib=anon / 2**20,
                   sampled_rustc_cpu_ms=cpu("rustc/compiler"), sampled_linker_cpu_ms=cpu("link"),
                   sampled_rustc_anon_mib=self.peak_compiler / 2**20,
                   sampled_cargo_anon_mib=self.peak_cargo / 2**20, samples=self.samples)
        return row, Counter(self.names.values()), latencies
