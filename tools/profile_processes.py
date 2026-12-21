"""One or two itoa checkouts, one job each. Separate Windows Jobs per arm."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
import os
from pathlib import Path
import shutil
from statistics import median
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, cargo, environment, itoa, products, run, verify_itoa
from profile_edit import limit_cpus
from session_bench import Meter


def measure(channel, command, trees, env):
    # Each observer owns its Job for the whole trial. This includes persistent
    # children but excludes the other arm, even during the host's idle window.
    from cpu_profile import CpuProfile
    meter = Meter(CpuProfile())
    def invoke(tree):
        expected = None if "--no-run" in command else "test result: ok. 11 passed"
        return run(command, tree, env, required_stdout=expected)[0]

    with channel, ThreadPoolExecutor(max_workers=len(trees)) as pool:
        while request := channel.recv():
            meter.start()
            try:
                if isinstance(request, int):
                    # Keep cold setup serial and out of warm distributions.
                    latencies = [invoke(trees[request - 1])]
                    wall = latencies[0]
                elif len(trees) == 1:
                    latencies = [invoke(trees[0])]
                    wall = latencies[0]
                else:
                    before = time.monotonic_ns()
                    latencies = list(pool.map(invoke, trees))
                    wall = (time.monotonic_ns() - before) / 1_000_000
            finally:
                usage = meter.finish()
            cpu = usage["observed_cpu_us"]
            procs = usage["observed_processes"]
            row = dict(wall_ms=wall, tree_cpu_ms=usage["tree_cpu_us"] / 1000,
                       rustc_cpu_ms=sum(v for k, v in cpu.items() if k.startswith("rustc/")) / 1000,
                       linker_cpu_ms=sum(v for k, v in cpu.items() if k.startswith("link")) / 1000,
                       faults=usage["page_faults"], samples=usage["memory_samples"],
                       read_mib=usage["read_bytes"] / 2**20, write_mib=usage["write_bytes"] / 2**20)
            transfers = usage["observed_io_bytes"]
            for label, match in (("cargo", lambda n: n in ("cargo", "skyforge-cargo")),
                                 ("compiler", lambda n: n.startswith("rustc/")),
                                 ("linker", lambda n: n in ("link", "link/child"))):
                counters = [v for name, v in transfers.items() if match(name)]
                row[label + "_read_mib"] = sum(v[0] for v in counters) / 2**20
                row[label + "_write_mib"] = sum(v[1] for v in counters) / 2**20
            for field in ("sampled_peak_private", "sampled_peak_ws", "sampled_peak_private_ws",
                          "retained_private", "retained_ws", "retained_private_ws"):
                if field + "_bytes" in usage:
                    row[field + "_mib"] = usage[field + "_bytes"] / 2**20
            channel.send((row, procs, latencies))


def retained_objects(home):
    """Observe physical sharing separately from timings and compiler work."""
    result = dict(units=0, baseline_objects=0, private_objects=0, linked_objects=0,
                  private_bc=0, linked_bc=0)
    for unit in home.glob("skyforge/v3/copies-*/unit-*"):
        for crate in (unit / "base-cwd-v1").glob("*-*"):
            if not crate.is_dir():
                continue
            baseline = products(crate)
            result["units"] += 1
            result["baseline_objects"] += sum(k.endswith(".o") for k in baseline)
            for private in unit.glob("tree-*.cwd-v1"):
                if not (private / crate.name).is_dir():
                    continue
                for key, value in products(private / crate.name).items():
                    if key.endswith(".o"):
                        result["private_objects"] += 1
                        result["linked_objects"] += int(value == baseline.get(key))
                    elif key.endswith(".pre-lto.bc"):
                        result["private_bc"] += 1
                        result["linked_bc"] += int(value == baseline.get(key))
    if not result["units"]:
        raise RuntimeError("no shared incremental unit was published")
    return result


def profile(root, args):
    import compare
    ctx = multiprocessing.get_context("spawn")
    env = dict(environment(), CARGO_INCREMENTAL="1")
    env.pop("SKYFORGE_TRACE")
    if args.proxy:
        env["PATH"] = os.environ["PATH"]
    if not args.one:
        env.pop("SKYFORGE_RUSTC_WORKERS")
    trees = [root / f"copy-{i}" for i in range(args.copies)]
    if args.share:
        # Keep the store and Cargo's cache local to this trial. The optional
        # no-panic dependency needs an offline index but is never compiled.
        home = root / "home"
        shutil.copytree(args.itoa / "home/registry/index", home / "registry/index")
        env["CARGO_HOME"] = str(home)
    edits = []
    for tree in trees:
        tree.mkdir()
        edits.append(itoa(tree, args.itoa.resolve()))
    env.update(SKYFORGE_JOBS=str(args.copies), RUST_TEST_THREADS="1")
    observers = {}
    samples = {}
    try:
        for name in ("cargo", "skyforge"):
            settings = dict(env)
            if name == "skyforge":
                settings["SKYFORGE_PORT"] = str(compare.port())
                if args.frontend:
                    settings["SKYFORGE_FRONTEND_DIR"] = str(root / "queries")
                if args.share:
                    settings["SKYFORGE_COPIES"] = os.pathsep.join(map(str, trees))
            if name == "skyforge" and args.checkpoint:
                settings.update(SKYFORGE_GRAPH_WRITES="checkpoint", SKYFORGE_CHECKPOINT_INTERVAL="3")
            if name == "skyforge" and args.hash_driver:
                settings["SKYFORGE_PIN_DRIVER"] = "0"
            if name == "skyforge" and args.trim:
                settings["SKYFORGE_TRIM_WORKERS"] = "1"
            exe = cargo(settings) if name == "cargo" else args.launcher.resolve()
            command = [exe, "test", "--release", "--frozen", "--test", "test"]
            if args.share and name == "skyforge":
                command.insert(1, "share")
            if not args.run_tests:
                command.append("--no-run")
            caller, child = ctx.Pipe()
            proc = ctx.Process(target=measure, args=(child, command, trees, settings))
            proc.start()
            child.close()
            observers[name] = (caller, proc)
        for n in range(5):
            for i, edit in enumerate(edits):
                edit(n + 100 * i)
            for name in list(observers) if n % 2 else reversed(observers):
                for kind in ("edit", "unchanged"):
                    caller, _ = observers[name]
                    if not n:
                        for index in range(len(trees)):
                            caller.send(index + 1)
                            if not caller.poll(75):
                                raise TimeoutError(f"{name} setup did not report")
                            row, procs, latencies = caller.recv()
                            if args.share and kind == "edit":
                                sharing = retained_objects(home) if name == "skyforge" else {}
                                print(json.dumps(dict(mode=name, kind="serial_setup", copy=index,
                                                      processes=procs, share=name == "skyforge",
                                                      objects=sharing, calls_ms=latencies,
                                                      **{k: round(v, 3) for k, v in row.items()})), flush=True)
                        continue
                    caller.send("wave")
                    if not caller.poll(75):
                        raise TimeoutError(f"{name} observer did not report")
                    row, procs, latencies = caller.recv()
                    sharing = {}
                    if args.share and name == "skyforge" and kind == "edit":
                        sharing = retained_objects(home)
                    if name == "skyforge" and procs.get("skyforge-cargo", 0) < len(trees):
                        raise RuntimeError(f"prepared Cargo missing from the Job: {procs}")
                    if name == "cargo" and not args.proxy and procs.get("cargo", 0) > len(trees):
                        raise RuntimeError("unexpected second Cargo process on the direct path")
                    if kind == "edit" and sum(v for k, v in procs.items() if k.startswith("rustc/")) < len(trees):
                        raise RuntimeError(f"no compiler observed in {procs}")
                    samples.setdefault((name, kind), []).append(row)
                    print(json.dumps(dict(mode=name, kind=kind, round=n, processes=procs,
                                          copies=len(trees), run_tests=args.run_tests, calls_ms=latencies,
                                          share=args.share and name == "skyforge", objects=sharing,
                                          trim=args.trim and name == "skyforge",
                                          cpus=args.cpus, frontend=args.frontend and name == "skyforge",
                                          checkpoint=args.checkpoint and name == "skyforge",
                                          **{k: round(v, 3) for k, v in row.items()})), flush=True)
                if not args.run_tests:
                    for tree in trees:
                        verify_itoa(tree, env, name == "skyforge")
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
    parser.add_argument("--trim", action="store_true", help="request allocator trimming between compilations")
    parser.add_argument("--copies", type=int, choices=[1, 2], default=1,
                        help="prime separately, then measure simultaneous divergent edits")
    parser.add_argument("--run-tests", action="store_true", help="include the 11 tests in every timed command")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--frontend", action="store_true", help="seed from a shared rustc query store")
    group.add_argument("--share", action="store_true", help="combine private histories and persistent sessions")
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
