"""Alternating-order unrestricted warm release tests on the pinned OSS fixtures."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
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
from time import perf_counter_ns

import oss


def accounting(*, live=False, profiler=None, commit=None):
    # One disposable Python worker per wave. All its Cargo descendants inherit
    # the job, including transient linkers that a process sampler can miss.
    if sys.platform != "win32":
        import resource

        initial = resource.getrusage(resource.RUSAGE_CHILDREN)

        def usage():
            r = resource.getrusage(resource.RUSAGE_CHILDREN)
            cpu = r.ru_utime + r.ru_stime - initial.ru_utime - initial.ru_stime
            return {"tree_cpu_us": round(cpu * 1e6)}
        return (usage, None) if live else usage

    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID]
    job = kernel.CreateJobObjectW(None, None)
    if not job or not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
        raise ctypes.WinError(ctypes.get_last_error())

    class Limits(ctypes.Structure):
        _fields_ = [("time", ctypes.c_int64 * 2), ("flags", w.DWORD),
                    ("ws", ctypes.c_size_t * 2), ("active", w.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("class_", w.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("limits", Limits), ("io", ctypes.c_uint64 * 6),
                    ("sizes", ctypes.c_size_t * 3), ("peak", ctypes.c_size_t)]

    def read(kind, data):
        if not kernel.QueryInformationJobObject(job, kind, ctypes.byref(data), ctypes.sizeof(data), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return data

    def usage():
        times = read(1, (ctypes.c_uint64 * 6)())
        return dict(tree_cpu_us=(times[0] + times[1]) // 10,
                    peak_job_commit_bytes=read(9, Extended()).peak)
    if not live:
        return usage

    # Long-lived comparisons need live counters. PeakJobMemoryUsed is
    # cumulative over the job, so sample private memory separately per wave.
    class Processes(ctypes.Structure):
        _fields_ = [("assigned", w.DWORD), ("count", w.DWORD), ("pids", ctypes.c_size_t * 1024)]

    class Memory(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("faults", w.DWORD), ("peak_ws", ctypes.c_size_t),
                    ("ws", ctypes.c_size_t), ("other", ctypes.c_size_t * 6), ("private", ctypes.c_size_t)]

    class MemoryEx2(Memory):
        _fields_ = [("private_ws", ctypes.c_size_t), ("shared_commit", ctypes.c_uint64)]

    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.K32GetProcessMemoryInfo.argtypes = [w.HANDLE, w.LPVOID, w.DWORD]
    # Older Windows can accept a larger buffer but only fill its prefix.
    # Probe once on a live process. Never substitute commit for resident bytes.
    probe = MemoryEx2(size=ctypes.sizeof(MemoryEx2), private_ws=-1)
    extended = (kernel.K32GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(probe), probe.size)
                and probe.size == ctypes.sizeof(MemoryEx2) and 0 < probe.private_ws <= probe.ws)
    counters = MemoryEx2 if extended else Memory

    def totals():
        # JOBOBJECT_BASIC_AND_IO_ACCOUNTING_INFORMATION, including live
        # workers and processes that have exited between samples.
        data = read(8, (ctypes.c_uint64 * 12)())
        # The first DWORD after the four 64-bit time counters contains
        # TotalPageFaultCount, including soft faults.
        return dict(tree_cpu_us=(data[0] + data[1]) // 10, page_faults=data[4] & 0xffff_ffff,
                    user_cpu_us=data[0] // 10, kernel_cpu_us=data[1] // 10, read_bytes=data[9],
                    write_bytes=data[10], job_peak_commit_bytes=read(9, Extended()).peak)

    def sample():
        procs = read(3, Processes())
        private = ws = private_ws = 0
        if commit is not None:
            commit.clear()
        for pid in procs.pids[:procs.count]:
            if pid == os.getpid():
                continue
            handle = kernel.OpenProcess(0x1010, False, pid)
            if not handle:  # A child may already have exited.
                continue
            try:
                name = profiler.observe(pid, handle) if profiler is not None else None
                mem = counters(size=ctypes.sizeof(counters))
                if kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(mem), mem.size):
                    private += mem.private
                    if commit is not None:
                        label = name or "unknown"
                        commit[label] = commit.get(label, 0) + mem.private
                    ws += mem.ws
                    if extended:
                        private_ws += mem.private_ws
            finally:
                kernel.CloseHandle(handle)
        return (private, ws, private_ws) if extended else (private, ws)

    return totals, sample


def prime(tree, env, project):
    # Cargo keeps one rustc fingerprint per target. A compiler change between
    # paired modes must not charge an arm for warming the other arm's probes.
    target = tree / "target/skyforge"
    child = dict(env, CARGO_TARGET_DIR=str(target), CARGO_BUILD_BUILD_DIR=str(target))
    out = oss.command(tree, child, "cargo", "test", "--release", "--offline", "--locked",
                      *project.target, "--no-run")
    cache = target / ".rustc_info.json"
    if "Compiling " in out or not cache.is_file():
        raise RuntimeError(f"expected fresh artifacts and cached compiler probes in {target}\n{out}")
    return cache.read_bytes()


BUNDLES = ("bundle", "bundle-cache", "bundle-direct")
LAUNCH = ("native-wide", "native", "direct", "subcommand", "phased")
EXPERIMENTS = (*LAUNCH, "functions", "msvc", "combined", "compact", *BUNDLES)


def uses_driver(mode):
    return (mode in EXPERIMENTS or mode in ("driver", "trace", "capped", "two")
            or mode.startswith(("lld", "driver-")))


def worker(data):
    name, mode, paths, edit, driver, store, trial, dedicated, bundle = data
    project = oss.PROJECTS[name]
    trees = list(map(Path, paths))
    env = os.environ.copy()
    if mode.startswith(("jobs-", "driver-jobs-")):
        env["CARGO_BUILD_JOBS"] = mode.rsplit("-", 1)[1]
    launcher = None
    if mode in LAUNCH:
        directory = Path(driver).parent
        suffix = ".exe" if os.name == "nt" else ""
        launcher = directory / ("skyforge" + suffix)
        if mode in ("native", "native-wide"):
            launcher = None
            env.update(RUSTC=driver, SKYFORGE_NATIVE_SCHEDULE="1")
            if mode == "native-wide":
                env["SKYFORGE_PORT"] = env["SKYFORGE_WIDE_PORT"]
                env["SKYFORGE_LINK_JOBS"] = env["SKYFORGE_WAVE_WIDTH"]
        if mode == "subcommand":
            launcher = None
            env["PATH"] = str(directory) + os.pathsep + env["PATH"]
        if mode == "phased":
            env.update(RUSTC=driver, SKYFORGE_PHASE_LINK="1")
    elif mode in BUNDLES:
        launcher = bundle
        if mode == "bundle-cache":
            env["SKYFORGE_CARGO_CACHE"] = store
    elif mode in EXPERIMENTS:
        env["RUSTC"] = driver
        if mode in ("functions", "combined", "compact"):
            env["SKYFORGE_FUNCTIONS"] = "1"
        if mode in ("msvc", "combined", "compact"):
            env["SKYFORGE_MSVC_INCREMENTAL"] = "1" if mode == "compact" else "force"
    elif uses_driver(mode):
        env.update(RUSTC=driver, SKYFORGE_SEMANTIC_DIR=store)
        if mode in ("capped", "lld1"):
            env["SKYFORGE_BACKEND_JOBS"] = "1"
        if mode.startswith("lld"):
            env["SKYFORGE_RUST_LLD"] = "1"
        if mode.startswith("lld-"):
            env["SKYFORGE_LLD_JOBS"] = mode.split("-")[1]
        if mode == "trace":
            env["SKYFORGE_TRACE"] = "1"
        if mode == "two":
            env["SKYFORGE_BACKEND_JOBS"] = "2"
    original = (trees[0].parent / "base" / project.source).read_text(encoding="utf-8")
    if trial != -2 and dedicated:
        # One compiler per target. Check its existing fingerprint directly
        # instead of executing a second complete Cargo build before each edit.
        caches = [(tree / "target/skyforge/.rustc_info.json").read_bytes() for tree in trees]
    elif trial != -2:
        with ThreadPoolExecutor(len(trees)) as pool:
            caches = list(pool.map(lambda tree: prime(tree, env, project), trees))
    usage = accounting()
    label = dict(project=name, mode=mode, agents=len(trees), trial=trial)
    oss.wave(None, env, project, trees, original, label, edit, usage,
             launcher=launcher)
    if trial != -2:
        for tree, expected in zip(trees, caches):
            if (tree / "target/skyforge/.rustc_info.json").read_bytes() != expected:
                raise RuntimeError("compiler probe cache changed during trial")


def cargo_phases(launcher, tree, env, project, rounds):
    # Reuse one target without changing any sources. Keep diagnostics out of
    # end-to-end trials. Cargo still checks the real lockfile and fingerprints.
    target = str(tree / "target/skyforge")
    child = dict(env, CARGO_TARGET_DIR=target, CARGO_BUILD_BUILD_DIR=target,
                 SKYFORGE_CARGO_TRACE="1")
    for trial in range(-1, rounds):
        for cached in ([False, True] if trial % 2 else [True, False]):
            current = child.copy()
            if cached:
                current["SKYFORGE_CARGO_CACHE"] = str(tree.parent / "cargo-cache")
            start = perf_counter_ns()
            out = oss.command(tree, current, launcher, "test", "--offline", "--locked",
                              "--release", *project.target, "--no-run")
            elapsed = (perf_counter_ns() - start) // 1000
            marks = {key: int(value) for key, value in re.findall(
                r"skyforge: cargo phase=(\w+) elapsed_us=(\d+)", out)}
            end = "lock_hit" if cached else "lock_uncached"
            if cached and trial == -1:
                end = "lock_miss"
            if ("Compiling " in out or "Executable " not in out or end not in marks
                    or "queue_done" not in marks or "lock_parse_start" not in marks):
                raise RuntimeError(out)
            oss.emit(trial=trial, mode=end, wall_us=elapsed, events_us=marks,
                     lock_us=marks[end] - marks["lock_parse_start"])


def run(args, name, root, env):
    project = oss.PROJECTS[name]
    # A different partition or link plan needs its own uninterrupted history.
    separate = any(mode in EXPERIMENTS for mode in args.modes)
    count = args.agents * (len(args.modes) if separate else 1)
    checkouts, _, sha = oss.prepare(root, name, project, env, count, copies=separate or args.copies)
    groups = {mode: checkouts[1+i*args.agents:1+(i+1)*args.agents] if separate
              else checkouts[1:] for i, mode in enumerate(args.modes)}
    trees = checkouts[1:1+args.agents]
    package = {}
    if any(mode in LAUNCH for mode in args.modes):
        suffix = ".exe" if os.name == "nt" else ""
        for exe in ("skyforge", "cargo-skyforge"):
            path = args.driver.with_name(exe + suffix)
            package[exe + "_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    if args.bundle:
        version = oss.command(root, env, args.bundle, "version", "-v")
        if "(Skyforge)" not in version:
            raise RuntimeError("expected patched Cargo")
        package["bundle_cargo"] = version.strip()
        package["bundle_sha256"] = (args.bundle.parent.parent / ".skyforge-installed").read_text()
    oss.emit(**package, project=name, revision=project.revision, lock_sha256=sha,
             platform=platform.platform(), agents=args.agents, modes=args.modes,
             rustc=oss.command(root, env, "rustc", "-vV").strip(),
             cargo=oss.command(root, env, "cargo", "-V").strip(),
             dedicated_targets=separate, copies=separate or args.copies,
             driver_sha256=hashlib.sha256(args.driver.read_bytes()).hexdigest())

    manifest = None

    def wave(mode, edit, copies, trial):
        nonlocal manifest
        data = [name, mode, list(map(str, copies)), edit, str(args.driver), str(root / "semantic"), trial, separate, str(args.bundle)]
        raw = subprocess.check_output([sys.executable, __file__, "--worker"], input=json.dumps(data),
                                      env=env, text=True)
        record = json.loads(raw)
        if mode in EXPERIMENTS and trial == -1:
            # Audit placement outside the timed worker. Presence alone cannot
            # prove either LLVM reuse or an incremental LINK update.
            targets = [tree / "target/skyforge" for tree in copies]
            record["function_objects"] = [
                sum(len(p.name) == 37 for p in target.rglob("sf1*.o")) for target in targets]
            record["link_databases"] = [len(list(target.rglob("*.ilk"))) for target in targets]
        if "tests_sha256" in record:
            if manifest is None:
                manifest = record["tests_sha256"]
            if record["tests_sha256"] != manifest:
                raise RuntimeError("test names or outcomes changed between waves")
        oss.emit(**record)

    for mode in (args.modes if separate else ["cargo"]):
        for tree in groups.get(mode, trees):
            wave(mode if uses_driver(mode) else "cargo", 0, [tree], -2)
    if args.cargo_phases:
        cargo_phases(args.bundle, trees[0], env, project, args.rounds)
        return
    if args.launchers:
        flag, target = project.target
        subprocess.run(["pwsh", "-NoProfile", "-File", oss.ROOT / "tools/measure-launch.ps1",
                        trees[0], name, flag[2:], target, str(args.rounds)], env=env, check=True)
        return
    for trial in range(-1, args.rounds):
        modes = args.modes if trial % 2 == 0 else args.modes[::-1]
        for i, mode in enumerate(modes):
            edit = 10 + (trial + 1) * len(modes) + (0 if separate else i)
            wave(mode, edit, groups[mode], trial)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("projects", nargs="+", choices=oss.PROJECTS)
    parser.add_argument("--driver", type=Path, required=True)
    parser.add_argument("--bundle", type=Path, help="installed bin/skyforge for bundle modes")
    parser.add_argument("--agents", type=int, default=3)
    parser.add_argument("--copies", action="store_true",
                        help="use independent local clones even for modes sharing warm targets")
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--cargo-phases", action="store_true",
                        help="profile one installed Cargo with and without lockfile caching")
    parser.add_argument("--launchers", action="store_true",
                        help="compare the two Windows launchers on one unchanged checkout")
    parser.add_argument("--modes", nargs="+", default=["cargo", "driver", "capped"],
                        choices=[*EXPERIMENTS, "cargo", "driver", "capped", "two", "lld", "lld1", "lld-1", "lld-4", "trace", "fresh",
                                 "list", "no-run", "threads-1", "threads-4", "threads-8",
                                 "fresh-threads-1", "fresh-threads-4", "fresh-threads-8",
                                 "driver-threads-4", "jobs-1", "jobs-4", "jobs-8", "driver-jobs-4"])
    args = parser.parse_args()
    if args.cargo_phases:
        if args.launchers or not args.bundle:
            parser.error("--cargo-phases needs --bundle and cannot be combined with --launchers")
        args.modes, args.agents = ["bundle"], 1
    if args.launchers and (sys.platform != "win32" or args.agents != 1):
        parser.error("--launchers needs Windows, pwsh, setup and --agents 1")
    if not 1 <= args.agents <= 32 or not 1 <= args.rounds <= 1000:
        parser.error("invalid count")
    if len(set(args.modes)) != len(args.modes):
        parser.error("duplicate mode")
    if any(m in ("msvc", "combined", "compact") for m in args.modes) and sys.platform != "win32":
        parser.error("MSVC modes require Windows")
    if any(m.startswith("lld") for m in args.modes) and sys.platform != "win32":
        parser.error("LLD modes require Windows MSVC")
    args.driver = args.driver.resolve()
    env = environment()
    if any(mode in BUNDLES for mode in args.modes):
        if not args.bundle or not args.bundle.is_file():
            parser.error("bundle modes require --bundle PATH_TO_SKYFORGE")
        args.bundle = args.bundle.resolve()
    if any(mode in (*LAUNCH, *BUNDLES) for mode in args.modes):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            env["SKYFORGE_PORT"] = str(sock.getsockname()[1])
            if "native-wide" in args.modes:
                with socket.socket() as extra:
                    extra.bind(("127.0.0.1", 0))
                    env["SKYFORGE_WIDE_PORT"] = str(extra.getsockname()[1])
                    env["SKYFORGE_WAVE_WIDTH"] = str(args.agents)
    if oss.command(oss.ROOT, env, "rustc", "-vV") != oss.command(oss.ROOT, env, args.driver, "-vV"):
        parser.error("compiler mismatch")
    for name in args.projects:
        with tempfile.TemporaryDirectory(prefix="sf-oss-") as tmp:
            run(args, name, Path(tmp).resolve(), env)


def environment():
    # An empty wrapper value makes pinned Cargo stat an empty path and
    # silently disable its persistent compiler probe cache. Omit the keys.
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("GIT_", "SKYFORGE_", "RUSTC", "CARGO_BUILD_", "CARGO_PROFILE_", "CARGO_TARGET_", "RUST_TEST_"))
        and k not in ("CARGO_TARGET_DIR", "CARGO_ENCODED_RUSTFLAGS", "RUSTFLAGS",
                      "RIPGREP_CONFIG_PATH", "CARGO_CACHE_RUSTC_INFO", "MAKEFLAGS", "MFLAGS",
                      "CARGO_MAKEFLAGS")}
    env.update(CARGO_INCREMENTAL="1", CARGO_TERM_COLOR="never")
    return env


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker(json.load(sys.stdin))
    else:
        main()
