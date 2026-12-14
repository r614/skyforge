"""Optional CPU attribution for the Windows Job used by tools/compare.py."""
from collections import Counter
import ctypes
from ctypes import wintypes as w
from pathlib import Path
import re


def label(process):
    """Only expose executable names and crate names, never paths or arguments."""
    exe = process.name().lower().removesuffix(".exe")
    if exe.startswith(("build-script-", "build_script_")):
        return "build-script"
    if exe not in ("rustc", "skyforge-rustc"):
        return exe if re.fullmatch("[a-z0-9_-]{1,80}", exe) else "other"
    args = process.cmdline()[1:]
    if "--crate-name" in args:
        name = args[args.index("--crate-name") + 1:][:1]
        if name and re.fullmatch("[A-Za-z0-9_]{1,128}", name[0]):
            return "rustc/" + name[0]
    if any(s.startswith("@") for s in args):
        return "rustc/@file"
    return "rustc/probe"


class CpuProfile:
    """Track process CPU counters at each sample, independent of Job totals.

    This misses processes shorter than the sample period and the final
    interval before exit. Never extrapolate the missing time. Creation time
    distinguishes recycled PIDs, and the initial sample excludes CPU already
    charged to an earlier wave (including persistent sessions).
    """

    def __init__(self):
        import psutil
        self.psutil = psutil
        self.times = ctypes.WinDLL("kernel32").GetProcessTimes
        self.times.argtypes = [w.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4
        self.reset()

    def reset(self):
        self.records = {}
        self.initial = True

    def observe(self, pid, handle):
        start, end, kernel, user = (ctypes.c_uint64() for _ in range(4))
        if not self.times(handle, start, end, kernel, user):
            return
        key = pid, start.value
        cpu = (kernel.value + user.value) // 10
        if key not in self.records:
            try:
                name = label(self.psutil.Process(pid))
            except (self.psutil.Error, OSError, ValueError):
                name = "unknown"
            self.records[key] = [name, cpu if self.initial else 0, cpu]
        else:
            self.records[key][2] = cpu

    def finish(self):
        by_name = Counter()
        for name, initial, last in self.records.values():
            by_name[name] += last - initial
        return dict(by_name.most_common())
