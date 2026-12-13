"""Alternating-order unrestricted warm release tests on the pinned OSS fixtures."""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile

import oss


def accounting():
    # One disposable Python worker per wave. All its Cargo descendants inherit
    # the job, including transient linkers that a process sampler can miss.
    if sys.platform != "win32":
        import resource

        def usage():
            r = resource.getrusage(resource.RUSAGE_CHILDREN)
            return {"tree_cpu_us": round((r.ru_utime + r.ru_stime) * 1e6)}
        return usage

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
    return usage


def worker(data):
    name, mode, paths, edit, driver, store, trial = data
    project = oss.PROJECTS[name]
    trees = list(map(Path, paths))
    env = os.environ.copy()
    if mode not in ("cargo", "fresh"):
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
    usage = accounting()
    label = dict(project=name, mode=mode, agents=len(trees), trial=trial)
    oss.wave(None, env, project, trees, original, label, edit, usage)


def run(args, name, root, env):
    project = oss.PROJECTS[name]
    checkouts, _, sha = oss.prepare(root, name, project, env, args.agents)
    trees = checkouts[1:]
    oss.emit(project=name, revision=project.revision, lock_sha256=sha,
             platform=platform.platform(), agents=args.agents, modes=args.modes,
             rustc=oss.command(root, env, "rustc", "-vV").strip(),
             cargo=oss.command(root, env, "cargo", "-V").strip(),
             driver_sha256=hashlib.sha256(args.driver.read_bytes()).hexdigest())

    def wave(mode, edit, copies, trial):
        data = [name, mode, list(map(str, copies)), edit, str(args.driver), str(root / "semantic"), trial]
        subprocess.run([sys.executable, __file__, "--worker"], input=json.dumps(data),
                       env=env, text=True, check=True)

    for tree in trees:
        wave("cargo", 0, [tree], -2)
    for trial in range(-1, args.rounds):
        modes = args.modes if trial % 2 == 0 else args.modes[::-1]
        for i, mode in enumerate(modes):
            wave(mode, 10 + (trial + 1) * len(modes) + i, trees, trial)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("projects", nargs="+", choices=oss.PROJECTS)
    parser.add_argument("--driver", type=Path, required=True)
    parser.add_argument("--agents", type=int, default=3)
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--modes", nargs="+", default=["cargo", "driver", "capped"],
                        choices=["cargo", "driver", "capped", "two", "lld", "lld1", "lld-1", "lld-4", "trace", "fresh"])
    args = parser.parse_args()
    if not 1 <= args.agents <= 32 or not 1 <= args.rounds <= 1000:
        parser.error("invalid count")
    if len(set(args.modes)) != len(args.modes):
        parser.error("duplicate mode")
    if any(m.startswith("lld") for m in args.modes) and sys.platform != "win32":
        parser.error("LLD modes require Windows MSVC")
    args.driver = args.driver.resolve()
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("GIT_", "SKYFORGE_", "RUSTC", "CARGO_BUILD_", "CARGO_PROFILE_"))
        and k not in ("CARGO_TARGET_DIR", "CARGO_ENCODED_RUSTFLAGS", "RUSTFLAGS", "RIPGREP_CONFIG_PATH")}
    env.update(CARGO_INCREMENTAL="1", CARGO_TERM_COLOR="never", RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="")
    if oss.command(oss.ROOT, env, "rustc", "-vV") != oss.command(oss.ROOT, env, args.driver, "-vV"):
        parser.error("compiler mismatch")
    for name in args.projects:
        with tempfile.TemporaryDirectory(prefix="sf-oss-") as tmp:
            run(args, name, Path(tmp).resolve(), env)


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker(json.load(sys.stdin))
    else:
        main()
