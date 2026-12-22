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
    def __init__(self, stack, mode, settings, command, trees, timeout):
        from compare import arm
        cfg = dict(mode=mode, linux_cgroup=True, command=list(map(str, command)),
                   trees=list(map(str, trees)), timeout=timeout)
        self.proc = stack.enter_context(arm(settings, cfg, Path(__file__).with_name("profile_processes.py")))
        self.proc.stdin.flush()
        reply = self.proc.stdout.readline()
        if not reply:
            raise RuntimeError("unable to start cgroup observer")
        folder, self.worker, cpus = json.loads(reply)
        if set(cpus) != os.sched_getaffinity(0):
            raise RuntimeError("scope changed CPU affinity")
        self.members = Path(folder) / "cgroup.procs"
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
        return {"total": int((folder / "memory.current").read_text()),
                "file": int(stats["file"]), "anon": int(stats["anon"])}

    def send(self, request):
        self.resident = self.charged()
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
        return False

    def recv(self):
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("cgroup worker exited without a measurement")
        rss, anon = self.sample()
        row, latencies = json.loads(line)
        for when, values in (("before", self.resident), ("after", self.charged())):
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
