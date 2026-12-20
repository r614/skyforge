"""Per-wave CPU and peak charged memory for an isolated cgroup v2 scope."""
from pathlib import Path


def counters(folder):
    cpu = dict(line.split() for line in (folder / "cpu.stat").read_text().splitlines())
    return dict(tree_cpu_us=int(cpu["usage_usec"]), user_cpu_us=int(cpu["user_usec"]),
                kernel_cpu_us=int(cpu["system_usec"]))


class LinuxMeter:
    def __init__(self, unit, scope):
        membership = Path("/proc/self/cgroup").read_text().strip().splitlines()
        path, = [line[3:] for line in membership if line.startswith("0::/")]
        if Path(path).name != unit or ".." in Path(path).parts:
            raise RuntimeError("benchmark worker did not enter its dedicated systemd scope")
        self.folder = Path("/sys/fs/cgroup") / path.lstrip("/")
        # The peak reset is local to the open descriptor. Keep it through finish().
        self.peak = scope.enter_context((self.folder / "memory.peak").open("r+"))

    def sample(self):
        # The caller checks for a resident sccache process before the first build.
        return (len((self.folder / "cgroup.procs").read_text().splitlines()) > 1,)

    def start(self):
        self.peak.seek(0)
        self.peak.write("0")
        self.peak.flush()
        self.initial = counters(self.folder)

    def finish(self):
        usage = {k: v - self.initial[k] for k, v in counters(self.folder).items()}
        self.peak.seek(0)
        usage["cgroup_peak_bytes"] = int(self.peak.read())
        return usage
