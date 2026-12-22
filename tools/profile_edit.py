"""Serial warm itoa edit probes. Compare at most two prepared configurations."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys
from statistics import median
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, environment, itoa, latest_session, products, run, verify_itoa

SCALAR = ("scalar", "scalar-split")
SPLIT = ("data-split", "data-split-buffer", "outline-split", "scalar-split")
DATA = ("data", "data-two", "data-split", "data-split-buffer", "outline-data")
OUTLINE = ("outline", "outline-data", "outline-split", "outline-link")
CLAUSES = "instantiate_and_check_impossible_clauses"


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
    if numbers(log, "runtime_check_us"):
        result["runtime_check"] = one("runtime_check_us") / 1000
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

        for phase in ("start", "expanded", "analyzed", "submitted", "joined", "prelink", "end"):
            sizes = numbers(log, f"anon_swap_{phase}_bytes")
            if len(sizes) == 2:
                result[f"{unit}_{phase}_anon_swap_mib"] = sizes[i] / 2**20
        if numbers(log, "children_prelink_us") and numbers(log, "children_end_us"):
            result[unit + "_link_children_cpu"] = time_ms("children_end_us") - time_ms("children_prelink_us")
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
            result["trait_" + label] = sum(int(row[i]) for row in providers
                                            if row[0] not in ("needs_drop_raw", CLAUSES))
            result["drop_" + label] = sum(int(row[i]) for row in providers if row[0] == "needs_drop_raw")
            result["clause_" + label] = sum(int(row[i]) for row in providers if row[0] == CLAUSES)
    typed = [line for line in log.splitlines() if line.startswith("skyforge: instances ")]
    if typed:
        projections = [line for line in log.splitlines() if line.startswith("skyforge: projections ")]
        result["instance_foreign"] = sum(numbers(log, "foreign"))
        for key in ("written", "payload_bytes", "providers", "restored", "audited"):
            result["instance_" + key] = sum(numbers(line, key)[0] for line in typed)
            result["projection_" + key] = sum(numbers(line, key)[0] for line in projections)
    if numbers(log, "anon_swap_bytes"):
        result["worker_anon_swap_mib"] = sum(numbers(log, "anon_swap_bytes")) / 2**20
    if numbers(log, "private_bytes"):
        result["worker_private_mib"] = sum(numbers(log, "private_bytes")) / 2**20
        probes = re.findall(r"worker reclaim_us=(\d+) reclaim_ok=(\d+) before_bytes=(\d+) after_bytes=(\d+)", log)
        result["heap_calls"] = len(probes)
        result["heap_ok"] = sum(int(p[1]) for p in probes)
        result["heap_ms"] = sum(int(p[0]) for p in probes) / 1000
        result["heap_drop_mib"] = sum(int(p[2]) - int(p[3]) for p in probes if int(p[2]) and int(p[3])) / 2**20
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
        update = itoa(tree, args.itoa.resolve(), body=args.body, logic=args.logic, mask=args.mask)
        env = dict(environment(), SKYFORGE_SESSION_TRACE="1", CARGO_INCREMENTAL="1",
                   CARGO_HOME=str(home), SKYFORGE_PORT=port)
        if args.self_profile:
            env["SKYFORGE_SELF_PROFILE"] = str(tree / "rustc-events")
        if args.proxy:
            env["PATH"] = os.environ["PATH"]
        exe = args.launcher.resolve()
        if mode == "previous":
            exe = args.previous.resolve()
            env["SKYFORGE_PERSIST"] = "1"
        elif mode != "one":
            env.pop("SKYFORGE_RUSTC_WORKERS")
        if mode in ("untuned", "two", "arena", "link-trim", "serial", "data-two"):
            env["SKYFORGE_RUSTC_WORKERS"] = "2"
        if mode in DATA:
            env["SKYFORGE_LITERAL_DATA"] = "1"
        if mode == "outline-link":
            env["SKYFORGE_TRIM_WORKERS"] = "link"
        if mode in OUTLINE:
            env["SKYFORGE_OUTLINE"] = "1"
        if mode in SCALAR:
            env["SKYFORGE_OUTLINE"] = "scalar"
        if mode in SPLIT:
            env["SKYFORGE_TEST_RUNTIME"] = "1"
        if mode == "data-split-buffer":
            env["SKYFORGE_STREAM_RUNTIME"] = "0"
        if mode in ("trim", "arena", "link-trim"):
            env["SKYFORGE_TRIM_WORKERS"] = "link" if mode == "link-trim" else "1"
        if mode in ("arena", "link-trim"):
            env["SKYFORGE_WORKER_ARENAS"] = "1"
        if mode == "untuned":
            env.update(SKYFORGE_WORKER_ARENAS="0", SKYFORGE_TRIM_WORKERS="0", SKYFORGE_STREAM_DRIVER="0")
        if mode == "serial":
            env.update(SKYFORGE_BACKEND_JOBS="1", SKYFORGE_LLD_JOBS="1")
        if mode in ("no-paths", "paths-audit"):
            env["SKYFORGE_VISIBLE_PATHS"] = "0" if mode == "no-paths" else "audit"
        if mode in ("typed", "typed-audit"):
            env["SKYFORGE_TYPED_QUERIES"] = "1" if mode == "typed" else "audit"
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
            if args.self_profile:
                events = tree / "rustc-events"
                events.mkdir(exist_ok=True)
                previous = {p: p.stat().st_mtime_ns for p in events.glob("*.mm_profdata")}
            ms, log = run(cmd, tree, env)
            if args.self_profile:
                # A retained compiler can write the same per-PID name again.
                # Keep each completed trace separate. Profiles contain local paths.
                trace, = (p for p in events.glob("*.mm_profdata")
                          if previous.get(p) != p.stat().st_mtime_ns)
                with trace.open("rb") as source, (args.self_profile / f"{mode}-{n}.mm_profdata").open("xb") as out:
                    shutil.copyfileobj(source, out)
            outlined = sum(numbers(log, "outlined"))
            if n == 0:
                assert bool(outlined) == (mode in OUTLINE), log[-3300:]
            if n == 0 and mode in ("arena", "link-trim"):
                assert numbers(log, "arena_limit_applied") == [1, 1], (
                    "Expected two glibc workers with no inherited allocator overrides", log[-900:])
            unchanged, clean = run(cmd, tree, env)
            assert "resumed prepared session" in clean, clean[-1000:]
            verify_itoa(tree, env, True, split=mode in SPLIT)
            unit, = (tree / "target").glob("**/incremental/test-*")
            current = products(unit)
            if n:
                assert "resumed prepared session" in log, log[-1000:]
                row = metrics(log, ms, unchanged, history[mode], current)
                for key in ("borrowed_objects", "borrowed_bitcode", "checkpoint_step"):
                    row[key] = sum(numbers(log, key))
                if mode == "checkpoint":
                    assert row["borrowed_objects"] > 0, log
                row["returned_literals"] = sum(numbers(log, "returned_literals"))
                trim = re.findall(r"library trim_us=(\d+) before_bytes=(\d+) after_bytes=(\d+)", log)
                row["library_trims"] = len(trim)
                if mode == "outline" and "outline-link" in cases:
                    assert len(trim) == 1, log[-2400:]
                    row["trim_us"], row["before_bytes"], row["after_bytes"] = map(int, trim[0])
                if mode == "no-paths":
                    assert "path_entries=" not in log, log[-3000:]
                if mode == "paths-audit" or (mode == "auto" and "no-paths" in cases):
                    for field in ("path_entries", "path_restored", "path_audited", "path_lookup_us",
                                  "path_total_us", "path_bytes", "path_save_us", "path_forwarded"):
                        row[field] = sum(numbers(log, field))
                    assert row["path_restored" if mode == "auto" else "path_audited"] == 1, log[-3000:]
                row["outlined"] = outlined
                if mode in SCALAR:
                    row["scalar_candidates"] = sum(numbers(log, "scalar_candidates"))
                    row["factored"] = sum(numbers(log, "factored"))
                    if args.logic or args.mask:
                        assert row["factored"] == 1, log[-2800:]
                row["typed_ranges"] = sum(numbers(log, "typed_ranges"))
                if mode in DATA:
                    assert row["returned_literals"] == 1, log[-2800:]
                    assert row["typed_ranges"] == int(args.body), log[-2800:]
                if mode in ("typed", "typed-audit"):
                    assert row["instance_written"] > 0, log[-1500:]
                    assert row["instance_restored" if mode == "typed" else "instance_audited"] > 0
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
                print(json.dumps(dict(mode=mode, edit=n, body=args.body, logic=args.logic, mask=args.mask, cpus_seen=observed, **row)), flush=True)
                samples[mode].append(row)
            history[mode] = current
    for mode, rows in samples.items():
        print(json.dumps(dict(mode=mode, median={
            k: round(median(row[k] for row in rows), 3) for k in rows[0]})), flush=True)
    time.sleep(11)  # allow idle workers to exit before removing Windows mappings


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--itoa", required=True, type=Path)
    edit = parser.add_mutually_exclusive_group()
    edit.add_argument("--mask", action="store_true", help="edit a mask on a byte of the itoa result")
    edit.add_argument("--logic", action="store_true", help="change arithmetic on runtime bytes in the itoa probe")
    edit.add_argument("--body", action="store_true", help="edit slice bounds and keep the returned literal fixed")
    parser.add_argument("--modes", nargs="+", default=["one", "auto"],
                        choices=["previous", "one", "auto", "lld", "resolve", "lto-off",
                                 "hash", "checkpoint", "green", "audit", "typed", "typed-audit",
                                 "no-paths", "paths-audit", "observe", "isolate", "imports", "adaptive", "caller",
                                 "trim", "arena", "link-trim", "untuned", "serial", *sorted(set(DATA + OUTLINE + SCALAR)), "two"])
    parser.add_argument("--launcher", type=Path, default=FOLDER / ("skyforge" + SUFFIX))
    parser.add_argument("--proxy", action="store_true", help="keep the normal PATH for rustup")
    parser.add_argument("--cpus", type=int, nargs="+", help="limit only this probe (requires psutil)")
    parser.add_argument("--self-profile", type=Path, help="save private rustc test profiles in a new directory")
    parser.add_argument("--previous", type=Path, help="prior prepared launcher with one worker")
    args = parser.parse_args()
    if "outline-link" in args.modes and not sys.platform.startswith("linux"):
        parser.error("outline-link needs glibc Linux")
    if len(args.modes) > 2 or len(set(args.modes)) != len(args.modes):
        parser.error("choose one mode or a distinct pair")
    if "previous" in args.modes and not args.previous:
        parser.error("--previous must identify a prepared executable")
    limit_cpus(args.cpus)
    if args.self_profile:
        args.self_profile = args.self_profile.resolve()
        args.self_profile.mkdir()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        profile(Path(tmp), args)
