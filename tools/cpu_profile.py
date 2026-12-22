"""Optional CPU attribution for the Windows Job used by tools/compare.py."""
from collections import Counter
import ctypes
from ctypes import wintypes as w
import ntpath
import re
import time
from weakref import finalize


def label(image, cmdline):
    """Only expose executable names and crate names, never paths or arguments."""
    exe = ntpath.basename(image).lower().removesuffix(".exe")
    if exe.startswith(("build-script-", "build_script_")):
        return "build-script"
    if exe not in ("rustc", "skyforge-rustc"):
        return exe if re.fullmatch("[a-z0-9_-]{1,80}", exe) else "other"
    args = cmdline()[1:]
    if "--crate-name" in args:
        name = args[args.index("--crate-name") + 1:][:1]
        if name and re.fullmatch("[A-Za-z0-9_]{1,128}", name[0]):
            return "rustc/" + name[0]
    if any(s.startswith("@") for s in args):
        return "rustc/@file"
    return "rustc/probe"


def _release(handles, close):
    for handle in handles.values():
        close(handle)
    handles.clear()


def _filetime():
    # Windows FILETIME has 100 ns ticks since January 1, 1601.
    return time.time_ns() // 100 + 116444736000000000


def link_children(parents, samples):
    """Count an observed LINK inside another LINK only with both lifetimes."""
    # A parent PID alone is insufficient. Check the creation and exit times
    # read through the handles we kept for the two process instances.
    links = {}
    for key in parents:
        sample = samples.get(key)
        if sample and sample[0] == key[1] and sample[2] > key[1]:
            links[key] = sample[2]
    return {key for key, end in links.items()
            if parents[key] != key[0] and any(pid == parents[key] and start <= key[1] and end <= stop
                                             for (pid, start), stop in links.items())}


class CpuProfile:
    """Track process CPU counters at each sample, independent of Job totals.

    Hold a non-inheritable handle for each observed process so its final CPU
    counters survive exit. Processes that run entirely between samples are
    still missed. The initial sample excludes earlier work by persistent
    sessions. Process counts include every observed instance, even if idle.
    """

    def __init__(self):
        import psutil
        self.psutil = psutil
        api = ctypes.WinDLL("kernel32")
        self.image = api.QueryFullProcessImageNameW
        self.image.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
        self.image_buffer = ctypes.create_unicode_buffer(32768)
        self.thread = api.GetCurrentThread
        self.thread.restype = w.HANDLE
        self.priority = api.SetThreadPriority
        self.priority.argtypes = [w.HANDLE, ctypes.c_int]
        self.times = api.GetProcessTimes
        self.times.argtypes = [w.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4
        self.io = api.GetProcessIoCounters
        self.io.argtypes = [w.HANDLE, w.LPVOID]
        api.GetCurrentProcess.restype = w.HANDLE
        self.owner = api.GetCurrentProcess()
        self.duplicate = api.DuplicateHandle
        self.duplicate.argtypes = [w.HANDLE, w.HANDLE, w.HANDLE, ctypes.POINTER(w.HANDLE),
                                   w.DWORD, w.BOOL, w.DWORD]
        self.close = api.CloseHandle
        self.close.argtypes = [w.HANDLE]
        self.handles = {}
        finalize(self, _release, self.handles, self.close)
        self.reset()

    def reset(self):
        _release(self.handles, self.close)
        self.records = {}
        self.link_parents = {}
        self.process_counts = {}
        self.io_base = {}
        self.io_bytes = {}
        self.spans = []
        self.start = _filetime()
        self.initial = True
        self.above_normal = False

    def sampling_thread(self):
        # An unrestricted wave can occupy hundreds of LLVM threads.
        # Only the short-lived sampler gets one extra priority level.
        # Never change the process or any build thread's priority.
        self.above_normal = bool(self.priority(self.thread(), 1))  # THREAD_PRIORITY_ABOVE_NORMAL

    def _label(self, pid, handle):
        # Read the image through the same handle used for CPU accounting.
        # A short-lived linker can exit before psutil opens the PID again.
        length = w.DWORD(len(self.image_buffer))
        try:
            if self.image(handle, 0, self.image_buffer, ctypes.byref(length)):
                return label(self.image_buffer.value, lambda: self.psutil.Process(pid).cmdline())
            process = self.psutil.Process(pid)
            return label(process.name(), process.cmdline)
        except (self.psutil.Error, OSError, ValueError):
            return "unknown"

    def _read(self, handle):
        start, end, kernel, user = (ctypes.c_uint64() for _ in range(4))
        if self.times(handle, start, end, kernel, user):
            return start.value, (kernel.value + user.value) // 10, end.value

    def _transfers(self, handle):
        counters = (ctypes.c_uint64 * 6)()
        if self.io(handle, counters):
            return counters[3:5]

    def observe(self, pid, handle):
        sample = self._read(handle)
        if sample is None:
            return
        start, cpu, _ = sample
        key = pid, start
        if key not in self.records:
            name = self._label(pid, handle)
            if name == "link":
                try:
                    self.link_parents[key] = self.psutil.Process(pid).ppid()
                except (self.psutil.Error, OSError, ValueError):
                    pass  # Leave ambiguous observations in the top-level count.
            self.records[key] = [name, cpu if self.initial else 0, cpu]
            # Keep the exact object the sampler opened, even if its PID is
            # later recycled. If duplication fails, use the last live sample.
            saved = w.HANDLE()
            if self.duplicate(self.owner, handle, self.owner, saved, 0, False, 2):  # DUPLICATE_SAME_ACCESS
                self.handles[key] = saved
                if self.initial:
                    self.io_base[key] = self._transfers(saved)
        else:
            self.records[key][2] = cpu
        return self.records[key][0]

    def finish(self):
        stopped = _filetime()
        try:
            samples = {key: self._read(handle) for key, handle in self.handles.items()}
            for key in link_children(self.link_parents, samples):
                self.records[key][0] = "link/child"
            for key, handle in self.handles.items():
                sample = samples[key]
                base = self.io_base.get(key, (0, 0))
                transfers = self._transfers(handle)
                if base and transfers:
                    io = self.io_bytes.setdefault(self.records[key][0], [0, 0])
                    for i in range(2):
                        io[i] += transfers[i] - base[i]
                if sample is not None:
                    self.records[key][2] = sample[1]
                    # Show overlap for processes which both started and
                    # stopped in this window. Persistent servers contribute
                    # CPU deltas only. Never publish wall-clock timestamps.
                    start, cpu, end = sample
                    if self.start <= start <= end <= stopped:
                        self.spans.append([self.records[key][0], (start - self.start) // 10,
                                           (end - self.start) // 10, cpu])
        finally:
            _release(self.handles, self.close)
        by_name = Counter()
        counts = Counter()
        for name, initial, last in self.records.values():
            by_name[name] += last - initial
            counts[name] += 1
        self.process_counts = dict(counts.most_common())
        return dict(by_name.most_common())
