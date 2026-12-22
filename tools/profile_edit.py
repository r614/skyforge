"""Serial warm itoa edit probes. Compare at most two prepared configurations."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
from statistics import median
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, environment, itoa, latest_session, products, run, verify_itoa


def limit_cpus(cpus):
    # Scope only the probe and inherited children. Never change the shell,
    # priority or the machine's power policy. CPU numbers are host-specific.
    if cpus:
        if hasattr(os, "sched_getaffinity"):
            if not set(cpus) <= os.sched_getaffinity(0):
                raise ValueError("pick logical CPUs from the current affinity mask")
            os.sched_setaffinity(0, cpus)
            return
        import psutil
        process = psutil.Process()
        if not set(cpus) <= set(process.cpu_affinity()):
            raise ValueError("pick logical CPUs from the current affinity mask")
        process.cpu_affinity(cpus)


def numbers(log, key):
    return [int(value) for value in re.findall(rf"\b{key}=(\d+)", log)]


def metrics(log, wall, unchanged, previous, current):
    providers = re.findall(r"skyforge: green query=(\w+) runs=(\d+) reused=(\d+) audited=(\d+)", log)
    # The Cargo trace also uses the field 'reused' for worker processes.
    if providers:
        log = "\n".join(line for line in log.splitlines() if "skyforge: green query=" not in line)

    def one(key):
        value, = numbers(log, key)
        return value

    result = {"wall": wall, "unchanged": unchanged, "workers": one("reused"),
              "graph": one("graph_hit"), "prepare": one("prepare_us") / 1000}
    # Jobs=1. Submit and join are caller wall spans. LLVM can also run
    # asynchronously during the gap, so don't label this sum LLVM CPU.
    build = one("build_us")
    result["outside_cycle"] = round(wall - (one("prepare_us") + build + one("test_us")) / 1000, 3)
    totals = numbers(log, "request_us")
    if totals:
        assert len(totals) == 2
        result["other_build"] = (build - sum(totals)) / 1000
    for i, unit in enumerate(("lib", "test")):
        def time_ms(key):
            a, b = numbers(log, key)
            return (a, b)[i] / 1000

        if totals:
            result[unit] = totals[i] / 1000
        result[unit + "_frontend"] = time_ms("through_expansion_us") + time_ms("analysis_us")
        for name in ("submit", "join", "link"):
            result[f"{unit}_{name}"] = time_ms(name + "_us")
        result[unit + "_cpu"] = sum(time_ms(f"{kind}_end_us") - time_ms(f"{kind}_start_us")
                                    for kind in ("user", "kernel"))
    for suffix in (".bc", ".o"):
        names = [n for n in current if n.endswith(suffix)]
        result["files" + suffix] = len(names)
        result["retained" + suffix] = sum(current[n] == previous.get(n) for n in names)
    if providers:
        for i, label in enumerate(("runs", "reused", "audited"), start=1):
            result["trait_" + label] = sum(int(row[i]) for row in providers if row[0] != "needs_drop_raw")
            result["drop_" + label] = sum(int(row[i]) for row in providers if row[0] == "needs_drop_raw")
    if numbers(log, "anon_swap_bytes"):
        result["worker_anon_swap_mib"] = sum(numbers(log, "anon_swap_bytes")) / 2**20
    if numbers(log, "private_bytes"):
        result["worker_private_mib"] = sum(numbers(log, "private_bytes")) / 2**20
    return {k: round(v, 3) for k, v in result.items()}


def profile(root, args):
    import compare
    # Use the prepared/offline index (including optional dependencies).
    # Never rely on a prior global Cargo invocation populating CARGO_HOME.
    home = root / "home"
    shutil.copytree(args.itoa / "home/registry/index", home / "registry/index")
    port = str(compare.port())
    cases = {}
    for mode in args.modes:
        tree = root / mode
        tree.mkdir()
        update = itoa(tree, args.itoa.resolve())
        env = dict(environment(), SKYFORGE_SESSION_TRACE="1", CARGO_INCREMENTAL="1",
                   CARGO_HOME=str(home), SKYFORGE_PORT=port)
        if args.proxy:
            env["PATH"] = os.environ["PATH"]
        exe = args.launcher.resolve()
        if mode == "previous":
            exe = args.previous.resolve()
            env["SKYFORGE_PERSIST"] = "1"
        elif mode != "one":
            env.pop("SKYFORGE_RUSTC_WORKERS")
        if mode in ("green", "audit"):
            env["SKYFORGE_GREEN"] = "1" if mode == "green" else "audit"
        if mode in ("observe", "isolate", "caller"):
            env["SKYFORGE_CGU_GROUPS"] = "caller"
        elif mode == "imports":
            env["SKYFORGE_CGU_GROUPS"] = "imports"
        trace_objects = mode in ("observe", "isolate") or (
            mode in ("imports", "adaptive") and exe.with_name("skyforge-native-session-v1").is_file())
        if trace_objects:
            env["SKYFORGE_OBSERVE_CGUS"] = "1"
            if mode == "isolate":
                env["SKYFORGE_FUNCTIONS"] = "1"
        if mode == "lld":
            env.update(SKYFORGE_RUST_LLD="1", SKYFORGE_LLD_JOBS="1")
        if mode == "lto-off":
            env["CARGO_PROFILE_RELEASE_LTO"] = "off"
        if mode == "checkpoint":
            env.update(SKYFORGE_GRAPH_WRITES="checkpoint", SKYFORGE_CHECKPOINT_INTERVAL="3")
        if mode == "hash":
            env["SKYFORGE_PIN_DRIVER"] = "0"
        flags = ["--offline"] if mode == "resolve" else ["--frozen"]
        cmd = [exe, "test", "--release", *flags, "--test", "test", "--no-run"]
        cases[mode] = (tree, update, env, cmd, trace_objects)
    history = {}
    samples = {mode: [] for mode in cases}
    for n in range(5):
        for mode in (list(cases) if n % 2 else reversed(cases)):
            tree, update, env, cmd, trace_objects = cases[mode]
            update(n)
            ms, log = run(cmd, tree, env)
            unchanged, clean = run(cmd, tree, env)
            assert "resumed prepared session" in clean, clean[-1000:]
            verify_itoa(tree, env, True)
            unit, = (tree / "target").glob("**/incremental/test-*")
            current = products(unit)
            if n:
                assert "resumed prepared session" in log, log[-1000:]
                row = metrics(log, ms, unchanged, history[mode], current)
                for key in ("borrowed_objects", "borrowed_bitcode", "checkpoint_step"):
                    row[key] = sum(numbers(log, key))
                if mode == "checkpoint":
                    assert row["borrowed_objects"] > 0, log
                row["merged_instances"] = sum(numbers(log, "merged_instances"))
                row["kept_import"] = sum(numbers(log, "kept_import"))
                if trace_objects:
                    row["instantiations"] = sum(numbers(log, "instances"))
                    row["dedicated"] = sum(numbers(log, "split"))
                    session = latest_session(unit)
                    row["dirty_bytes"] = sum((session / name).stat().st_size
                                             for name in current if name.endswith(".o")
                                             and current[name] != history[mode].get(name))
                    for field in ("thin_generated", "thin_reoptimized", "thin_restored", "thin_equal",
                                  "thin_same_key", "thin_checked", "thin_identical", "unknown_units", "assembly_units"):
                        row[field], = numbers(log, field)
                observed = sorted(set(map(int, re.findall(r"\blogical_\w+=(\d+)", log))))
                if args.cpus and os.name == "nt":
                    assert observed and set(observed) <= set(args.cpus), observed
                print(json.dumps(dict(mode=mode, edit=n, cpus_seen=observed, **row)), flush=True)
                samples[mode].append(row)
            history[mode] = current
    for mode, rows in samples.items():
        print(json.dumps(dict(mode=mode, median={
            k: round(median(row[k] for row in rows), 3) for k in rows[0]})), flush=True)
    time.sleep(11)  # allow idle workers to exit before removing Windows mappings


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--itoa", required=True, type=Path)
    parser.add_argument("--modes", nargs="+", default=["one", "auto"],
                        choices=["previous", "one", "auto", "lld", "resolve", "lto-off",
                                 "hash", "checkpoint", "green", "audit", "observe", "isolate", "imports", "adaptive", "caller"])
    parser.add_argument("--launcher", type=Path, default=FOLDER / ("skyforge" + SUFFIX))
    parser.add_argument("--proxy", action="store_true", help="keep the normal PATH for rustup")
    parser.add_argument("--cpus", type=int, nargs="+", help="limit only this probe (requires psutil)")
    parser.add_argument("--previous", type=Path, help="prior prepared launcher with one worker")
    args = parser.parse_args()
    if len(args.modes) > 2 or len(set(args.modes)) != len(args.modes):
        parser.error("choose one mode or a distinct pair")
    if "previous" in args.modes and not args.previous:
        parser.error("--previous must identify a prepared executable")
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        profile(Path(tmp), args)
