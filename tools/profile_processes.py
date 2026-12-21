"""One checkout, one job, two Windows Jobs. Time separate CLI processes on itoa."""
import argparse
import json
import multiprocessing
import os
from pathlib import Path
from statistics import median
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, cargo, environment, itoa, run, verify_itoa
from profile_edit import limit_cpus
from session_bench import Meter


def measure(channel, command, tree, env):
    # Each observer owns its Job for the whole trial. This includes persistent
    # children but excludes the other arm, even during the host's idle window.
    from cpu_profile import CpuProfile
    meter = Meter(CpuProfile())
    with channel:
        while channel.recv():
            meter.start()
            try:
                wall, _ = run(command, tree, env)
            finally:
                usage = meter.finish()
            cpu = usage["observed_cpu_us"]
            procs = usage["observed_processes"]
            row = dict(wall_ms=wall, tree_cpu_ms=usage["tree_cpu_us"] / 1000,
                       rustc_cpu_ms=sum(v for k, v in cpu.items() if k.startswith("rustc/")) / 1000,
                       linker_cpu_ms=sum(v for k, v in cpu.items() if k.startswith("link")) / 1000,
                       faults=usage["page_faults"], samples=usage["memory_samples"],
                       read_mib=usage["read_bytes"] / 2**20, write_mib=usage["write_bytes"] / 2**20)
            for field in ("sampled_peak_private", "sampled_peak_ws", "sampled_peak_private_ws",
                          "retained_private", "retained_ws", "retained_private_ws"):
                if field + "_bytes" in usage:
                    row[field + "_mib"] = usage[field + "_bytes"] / 2**20
            channel.send((row, procs))


def profile(root, args):
    import compare
    ctx = multiprocessing.get_context("spawn")
    env = dict(environment(), CARGO_INCREMENTAL="1")
    env.pop("SKYFORGE_TRACE")
    if args.proxy:
        env["PATH"] = os.environ["PATH"]
    if not args.one:
        env.pop("SKYFORGE_RUSTC_WORKERS")
    edit = itoa(root, args.itoa.resolve())
    observers = {}
    samples = {}
    try:
        for name in ("cargo", "skyforge"):
            settings = dict(env)
            if name == "skyforge":
                settings["SKYFORGE_PORT"] = str(compare.port())
            if name == "skyforge" and args.checkpoint:
                settings.update(SKYFORGE_GRAPH_WRITES="checkpoint", SKYFORGE_CHECKPOINT_INTERVAL="3")
            if name == "skyforge" and args.hash_driver:
                settings["SKYFORGE_PIN_DRIVER"] = "0"
            exe = cargo(settings) if name == "cargo" else args.launcher.resolve()
            command = [exe, "test", "--release", "--frozen", "--test", "test", "--no-run"]
            caller, child = ctx.Pipe()
            proc = ctx.Process(target=measure, args=(child, command, root, settings))
            proc.start()
            child.close()
            observers[name] = (caller, proc)
        for n in range(5):
            edit(n)
            for name in list(observers) if n % 2 else reversed(observers):
                for kind in ("edit", "unchanged"):
                    caller, _ = observers[name]
                    caller.send(True)
                    if not caller.poll(75):
                        raise TimeoutError(f"{name} observer did not report")
                    row, procs = caller.recv()
                    if not n:
                        continue
                    if name == "skyforge" and not procs.get("skyforge-cargo"):
                        raise RuntimeError("prepared Cargo missing from the Job")
                    if name == "cargo" and not args.proxy and procs.get("cargo", 0) > 1:
                        raise RuntimeError("unexpected second Cargo process on the direct path")
                    if kind == "edit" and not any(k.startswith("rustc/") for k in procs):
                        raise RuntimeError(f"no compiler observed in {procs}")
                    samples.setdefault((name, kind), []).append(row)
                    print(json.dumps(dict(mode=name, kind=kind, round=n, processes=procs,
                                          **{k: round(v, 3) for k, v in row.items()})), flush=True)
                verify_itoa(root, env, name == "skyforge")
        for (name, kind), rows in samples.items():
            result = {k: round(median(r[k] for r in rows), 3) for k in rows[0]}
            print(json.dumps(dict(mode=name, kind=kind, median=result)), flush=True)
    finally:
        for caller, proc in observers.values():
            with caller:
                if proc.is_alive():
                    caller.send(False)
            proc.join(5)
        time.sleep(11)  # release mapped files after the automatic host expires


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--itoa", type=Path, required=True)
    parser.add_argument("--proxy", action="store_true")
    parser.add_argument("--one", action="store_true", help="retain just one rustc worker")
    parser.add_argument("--cpus", type=int, nargs="+", help="limit both arms to the same logical CPUs")
    parser.add_argument("--launcher", type=Path, default=FOLDER / ("skyforge" + SUFFIX))
    parser.add_argument("--checkpoint", action="store_true", help="use every third full save on the native driver")
    parser.add_argument("--hash-driver", action="store_true", help="reread the driver for every command")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("process-tree accounting uses Windows Jobs")
    if args.checkpoint and not args.launcher.with_name("skyforge-native-session-v1").is_file():
        parser.error("--checkpoint needs the experimental --bitcode build")
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        profile(Path(tmp), args)
