"""Two-copy Linux itoa checks. Each pair gets its own cgroup per arm."""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

from check_persistent import FOLDER
from rustc import STABLE


HERE = Path(__file__).resolve().parent
CASES = {
    "control": ["--two", "--untrimmed", "--system-arenas", "--whole-driver"],
    "idle": ["--two", "--trim", "--system-arenas", "--whole-driver"],
    "arena": ["--two", "--trim", "--single-arena", "--whole-driver"],
    "prelink": ["--two", "--prelink-trim", "--single-arena", "--whole-driver"],
    "auto": [],
    "one": ["--one"],
    "typed": ["--typed-queries"],
    "two": ["--two"],
    "data": ["--literal-data"],
    "data-split": ["--literal-data", "--split-runtime"],
    "body": ["--body"],
    "body-data": ["--body", "--literal-data"],
    "body-split": ["--body", "--literal-data", "--split-runtime"],
    "jobs": ["--cargo-default-jobs"],
    "jobs-link": ["--cargo-default-jobs", "--prelink-trim"],
    "jobs-outline-link": ["--cargo-default-jobs", "--logic", "--outline", "--prelink-trim"],
    "jobs-outline": ["--cargo-default-jobs", "--logic", "--outline"],
    "jobs-outline-split": ["--cargo-default-jobs", "--logic", "--outline", "--split-runtime"],
    "jobs-scalar": ["--cargo-default-jobs", "--logic", "--scalar"],
    "jobs-scalar-split": ["--cargo-default-jobs", "--logic", "--scalar", "--split-runtime"],
    "jobs-mask": ["--cargo-default-jobs", "--mask"],
    "jobs-mask-scalar": ["--cargo-default-jobs", "--mask", "--scalar"],
    "jobs-logic": ["--cargo-default-jobs", "--logic"],
    "jobs-no-paths": ["--cargo-default-jobs", "--logic", "--no-visible-paths"],
    "jobs-logic-data": ["--cargo-default-jobs", "--logic", "--literal-data"],
    "jobs-logic-split": ["--cargo-default-jobs", "--logic", "--literal-data", "--split-runtime"],
    "jobs-body": ["--cargo-default-jobs", "--body"],
    "jobs-bounds": ["--cargo-default-jobs", "--body", "--literal-data"],
    "jobs-bounds-split": ["--cargo-default-jobs", "--body", "--literal-data", "--split-runtime"],
    "jobs-one": ["--cargo-default-jobs", "--one", "--backend-jobs", "1", "--lld-jobs", "1"],
    "jobs-two": ["--cargo-default-jobs", "--two"],
    "jobs-threads": ["--cargo-default-jobs", "--two", "--backend-jobs", "1", "--lld-jobs", "1"],
    "jobs-worker": ["--cargo-default-jobs", "--one"],
    "jobs-split": ["--cargo-default-jobs", "--literal-data", "--split-runtime"],
    "fresh": ["--fresh"],
    "serial": ["--two", "--backend-jobs", "1", "--lld-jobs", "1"],
}


def check(lines, rounds):
    records = [json.loads(s) for s in lines.splitlines()]
    for mode in ("cargo", "skyforge"):
        arm = [r for r in records if r["mode"] == mode]
        for kind in ("edit", "unchanged"):
            waves = [r for r in arm if r["kind"] == kind and "round" in r]
            if [r["round"] for r in waves] != list(range(1, rounds + 1)):
                raise RuntimeError(f"missing {mode} {kind} waves")
            for row in waves:
                if len(row["calls_ms"]) != 2 or row["run_tests"]:
                    raise RuntimeError("expected two simultaneous compile-only requests")
                for field in ("charged_anon_before_mib", "charged_anon_after_mib",
                              "charged_file_before_mib", "charged_file_after_mib",
                              "cgroup_peak_mib", "sampled_peak_anon_mib", "retained_anon_mib"):
                    if row[field] < 0:
                        raise RuntimeError(f"invalid {field}")
        idle, = (r for r in arm if r["kind"] == "shutdown")
        if idle["build_processes"] or bool(idle["idle_processes"]) != (mode == "skyforge"):
            raise RuntimeError(f"unexpected {mode} retention")
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--itoa", type=Path, required=True, help="prepared itoa fixture")
    parser.add_argument("--launcher", type=Path, default=FOLDER / "skyforge")
    parser.add_argument("--cpus", type=int, nargs=2, help="two permitted logical CPUs")
    parser.add_argument("--rounds", type=int, choices=(2, 4), default=4)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=["control", "auto", "auto", "fresh"])
    parser.add_argument("--map-peaks", action="store_true", help="diagnostics only, include smaps snapshots")
    parser.add_argument("--no-prime", action="store_true", help="observe natural first use of the tools")
    parser.add_argument("--prime-first", choices=("cargo", "skyforge"), default="skyforge")
    opts = parser.parse_args()
    if not sys.platform.startswith("linux") or not shutil.which("systemd-run"):
        parser.error("requires Linux with systemd user scopes")
    cpus = opts.cpus or sorted(os.sched_getaffinity(0))[:2]
    if len(set(cpus)) != 2 or not set(cpus) <= os.sched_getaffinity(0):
        parser.error("select two different CPUs from the allowed mask")
    os.sched_setaffinity(0, cpus)
    rustup = shutil.which("rustup")
    if not rustup:
        parser.error("rustup missing")
    # Only the child harness and its descendants see this PATH. Avoid
    # timing cross-filesystem searches for the linker on WSL.
    env = os.environ.copy()
    env.update(PATH=f"{Path(rustup).absolute().parent}:/usr/local/bin:/usr/bin:/bin",
               RAYON_NUM_THREADS="1", CARGO_NET_OFFLINE="true", CARGO_BUILD_JOBS="1")
    if any(k.startswith("MALLOC_") or k in ("GLIBC_TUNABLES", "LD_PRELOAD", "LD_AUDIT") for k in env):
        parser.error("use an environment without allocator overrides for the paired checks")
    common = ["--itoa", str(opts.itoa.resolve()), "--launcher", str(opts.launcher.resolve()),
              "--cpus", *map(str, cpus)]
    if not opts.no_prime:
        # Populate the OS cache outside either measured scope. Never
        # clear system caches. Both measured targets still start empty.
        subprocess.run([sys.executable, HERE / "profile_edit.py", "--modes", "auto", *common],
                       env=env, check=True, stdout=subprocess.DEVNULL, timeout=180)
    first = opts.prime_first
    for pair, case in enumerate(opts.cases, start=1):
        print(f"Checking {case} with {first} setup first", file=sys.stderr)
        cmd = [sys.executable, HERE / "profile_processes.py", "--linux-cgroup", "--share",
               "--rounds", str(opts.rounds), "--copies", "2", "--prime-first", first,
               *common, *CASES[case]]
        if opts.map_peaks:
            cmd.append("--map-peaks")
        result = subprocess.check_output(cmd, env=env, text=True, timeout=240)
        for row in check(result, opts.rounds):
            print(json.dumps(dict(pair=pair, case=case, primed=not opts.no_prime,
                                  kernel=platform.release(), rust=STABLE, **row)), flush=True)
        first = "cargo" if first == "skyforge" else "skyforge"


if __name__ == "__main__":
    main()
