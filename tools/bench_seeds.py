"""Compare a copied and a directly opened rustc baseline under the same Cargo invocation.

Use a prepared Cargo fixture from scaling.py. This runner warms separate
target/seed directories. Each paired wave starts with no private incremental
history. The original donor is checked outside the timer after every wave.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import platform
import re
from statistics import median
import sys
import tempfile

import benchmark
import compare
import oss
import scaling
from build_experiment import DEST
from rustc import STABLE
from session_bench import Meter


def wrapper_target(roots):
    mappings = os.pathsep.join(map(str, sorted(roots)))
    return "sfm-" + hashlib.sha256(mappings.encode()).hexdigest()[:16]


def inventory(baseline):
    items = {}
    for entry in baseline.rglob("*"):
        if entry.resolve() != entry or entry.is_symlink():
            raise RuntimeError("redirection in seed")
        if entry.is_file():
            meta = entry.stat()
            items[entry.relative_to(baseline)] = (meta.st_ino, meta.st_size, meta.st_mtime_ns, scaling.sha(entry))
    if not any(p.name == "dep-graph.bin" for p in items):
        raise RuntimeError("no published graph")
    return items


def shared(unit, count, snapshot, *, compare_bytes=False):
    """Confirm native file identity and independent writable metadata after publication."""
    trees = list(unit.glob("tree-*"))
    if len(trees) != count:
        raise RuntimeError("wrong number of private histories")
    source = {info[0] for info in snapshot.values()}
    native = {p.name: entry[-1] for p, entry in snapshot.items() if p.suffix in (".o", ".bc")}
    if compare_bytes:
        identical = dict(identical_object=0, identical_bitcode=0)
    private = set()
    counters = dict(objects=0, same_object=0, bitcode=0, same_bitcode=0,
                    native_bytes=0, shared_native_bytes=0, private_metadata_bytes=0)
    for tree in trees:
        session, = (p for p in tree.glob("*/s-*") if p.is_dir() and not p.name.endswith("-working"))
        for name in ("dep-graph.bin", "query-cache.bin", "work-products.bin"):
            meta = (session / name).stat()
            identity = meta.st_ino
            counters["private_metadata_bytes"] += meta.st_size
            if identity in source or identity in private:
                raise RuntimeError("mutable state shared across histories")
            private.add(identity)
        for suffix, event in (("*.o", "object"), ("*.pre-lto.bc", "bitcode")):
            for file in session.glob(suffix):
                counters["objects" if event == "object" else event] += 1
                meta = file.stat()
                counters["native_bytes"] += meta.st_size
                if meta.st_ino in source:
                    counters["same_" + event] += 1
                    counters["shared_native_bytes"] += meta.st_size
                if compare_bytes and scaling.sha(file) == native.get(file.name):
                    identical["identical_" + event] += 1
    if compare_bytes:
        counters.update(identical)
    return counters


def design(first, pairs, alternative="direct"):
    # ABBA / BAAB blocks with the same edit in both modes. The preceding
    # source always differs so Cargo must actually build each harness.
    for block in range(pairs // 2):
        a, b = ("fork", alternative) if block % 2 == 0 else (alternative, "fork")
        for index, mode in enumerate((a, b, b, a)):
            yield mode, first + 2 * block + index % 2


THIN_FIELDS = ("thin_generated", "thin_reoptimized", "thin_restored", "thin_equal",
               "thin_same_key", "thin_checked", "thin_identical")
ASM_FIELDS = ("inspected_units", "assembly_units", "unknown_units")


def inspection(sample):
    if (not isinstance(sample, dict) or sample.keys() != set(ASM_FIELDS)
            or any(type(v) is not int or not 0 <= v <= sample["inspected_units"] for v in sample.values())):
        raise ValueError("missing or inconsistent MIR scan")
    return sample


def causes(output):
    sample = scaling.measurement(output, "observed_cgus", "observed_green")
    if not sample:
        raise ValueError("no compiler invalidation trace")
    sample["paths"] = {}
    for n, path in re.findall(r"^skyforge: previous red path (\d+) ([A-Za-z0-9_.]+)$", output, re.M):
        if path in sample["paths"]:
            raise ValueError("duplicate invalidation path")
        sample["paths"][path] = int(n)
    inputs = re.findall(r"^skyforge: previous red input (\d+) ([A-Za-z0-9_.]+)$", output, re.M)
    if inputs:
        sample["red_inputs"] = {label: int(n) for n, label in inputs}
        if len(sample["red_inputs"]) != len(inputs):
            raise ValueError("duplicate red input")
    if thin := scaling.measurement(output, *THIN_FIELDS):
        sample["thin"] = thin
        sample["mir"] = inspection(scaling.measurement(output, *ASM_FIELDS))
    check_path(sample)
    return sample


def check_path(sample):
    paths = sample["paths"]
    if (any(type(sample[k]) is not int or sample[k] < 0 for k in ("observed_green", "observed_cgus"))
            or not sample["observed_cgus"] or not isinstance(paths, dict)
            or any(not re.fullmatch("[A-Za-z0-9_.]+", k) or type(n) is not int or n <= 0 for k, n in paths.items())
            or sample["observed_green"] + sum(paths.values()) != sample["observed_cgus"]):
        raise ValueError("incomplete compiler invalidation trace")
    inputs = sample.get("red_inputs", {})
    if (not isinstance(inputs, dict)
            or any(not re.fullmatch("[A-Za-z0-9_.]+", k) or type(n) is not int or n <= 0 for k, n in inputs.items())
            or sum(inputs.values()) > sample["observed_green"]):
        raise ValueError("invalid red inputs")
    if "thin" in sample:
        thin = sample["thin"]
        if (not isinstance(thin, dict) or thin.keys() != set(THIN_FIELDS)
                or any(type(n) is not int or n < 0 for n in thin.values())):
            raise ValueError("invalid ThinLTO audit")
        fresh, rerun, copied, equal, keys, checked, same = (thin[k] for k in THIN_FIELDS)
        if inspection(sample["mir"])["inspected_units"] != fresh:
            raise ValueError("MIR scans differ from freshly generated units")
        if fresh + rerun + copied != sample["observed_cgus"] or not same <= checked <= keys <= equal <= fresh:
            raise ValueError("inconsistent ThinLTO audit")


SEED_FIELDS = ("seed_copied_bytes", "seed_bitcode_bytes", "seed_bitcode_links")


def check_stock(row, count, mode, size, transfers=None):
    if (mode not in ("borrowed", "fork") or row.get("graph_reads") != []
            or row.get("selections") != [None] * count
            or type(size) is not int or size <= 0
            or len(row.get("preparation", ())) != count
            or row.get("private_checkpoints") != (count if mode == "borrowed" else 0)):
        raise ValueError("invalid stock compiler trace")
    for sample in row["preparation"]:
        if (not isinstance(sample, dict) or set(sample) != {"seed_prepare_us", "metadata_borrowed_bytes"}
                or any(type(v) is not int for v in sample.values()) or sample["seed_prepare_us"] <= 0
                or sample["metadata_borrowed_bytes"] != (size if mode == "borrowed" else 0)):
            raise ValueError("missing or inconsistent metadata borrowing")
    if transfers is not None:
        if (not isinstance(transfers, dict) or set(transfers) != set(SEED_FIELDS)
                or any(type(v) is not int or v < 0 for v in transfers.values())
                or transfers["seed_copied_bytes"] <= 0
                or bool(transfers["seed_bitcode_links"]) != bool(transfers["seed_bitcode_bytes"])
                or row.get("seed_transfers") != [transfers if mode == "borrowed" else None] * count
                or any(s and any(type(v) is not int for v in s.values()) for s in row["seed_transfers"])):
            raise ValueError("unexpected stock seed transfers")
    elif "seed_transfers" in row:
        raise ValueError("unexpected transfer counts without a checked donor layout")


def check_trial(row, count, mode, trial, edit):
    if ((row["mode"], row["trial"], row["scenario"], row["edit"]) != (mode, trial, "edit", edit)
            or row["donor_unchanged"] is not True or row["tests_passed"] != 187
            or not re.fullmatch("[a-f0-9]{64}", row["tests_sha256"])
            or any(len(row[k]) != count for k in ("events_us", "durations_us", "start_offsets_us"))
            or any(start < 0 or duration <= 0 or start + duration > row["wall_us"]
                   for start, duration in zip(row["start_offsets_us"], row["durations_us"]))
            or any("compile" not in ev or "executable" not in ev or {"run", "harness", "result"} & ev.keys()
                   for ev in row["events_us"])
            or not 0 <= row["same_object"] <= row["objects"]
            or not 0 <= row["same_bitcode"] <= row["bitcode"]):
        raise ValueError(f"invalid {mode} trial {trial}")
    scaling.check_compiler_observations(row, count)
    metrics = scaling.wave_metrics(row)
    metrics.update({k: row[k] for k in ("same_object", "objects", "same_bitcode", "bitcode")})
    return metrics


def summaries(path):
    """Refuse incomplete pairs and mismatched edits before comparing work."""
    with path.open(encoding="utf-8-sig") as stream:
        info, *rows = map(json.loads, stream)
    pairs, count, first = (info[k] for k in ("pairs", "agents", "first_edit"))
    project = oss.PROJECTS["cargo"]
    if (info["project"] != "cargo" or info["revision"] != project.revision
            or info.get("cargo_jobs") is not None and not 1 <= info["cargo_jobs"] <= 1024
            or info["command"] != scaling.command(project)
            or info["graph_read"] not in scaling.GRAPH_READ_MODES
            or any(type(n) is not int for n in (pairs, count, first))
            or pairs not in range(2, 33, 2) or not 1 <= count <= 32
            or not 2 <= first <= 65535 - pairs or len(rows) != 2 * pairs
            or any(not re.fullmatch("[a-f0-9]{64}", info[k]) for k in ("driver", "wrapper", "lock_sha256"))
            or info["baseline_bytes"] <= 0 or info["baseline_files"] < 4):
        raise ValueError(f"invalid or incomplete seed benchmark {path}")
    # The first paired run used the first checkout for the donor and
    # recorded file counts only. New files also pin driver selection and
    # storage counts for every trial.
    storage = "include_producer" in info
    if info.get("thin_audit"):
        inspection(info["donor_mir"])
    if storage and type(info["include_producer"]) is not bool:
        raise ValueError("invalid donor selection")
    if type(info.get("remap_dependencies", False)) is not bool:
        raise ValueError("invalid dependency mapping")
    if (type(info.get("wrapper_maps", False)) is not bool
            or info.get("wrapper_maps") and not info.get("remap_dependencies")):
        raise ValueError("inconsistent wrapper remapping")
    stock = info.get("stock", False)
    if type(stock) is not bool or stock and (info["graph_read"] != "control"
                                              or info.get("observe") or info.get("lean") or not storage):
        raise ValueError("incompatible compiler setup")
    alternative = "borrowed" if stock else "direct"
    transfers = info.get("expected_seed_transfers")
    queued = info.get("queue_seeds", False)
    if type(queued) is not bool or queued and not info.get("borrow_bitcode"):
        raise ValueError("inconsistent preparation queue")
    if (type(info.get("borrow_bitcode", False)) is not bool
            or transfers is not None and (not stock or not isinstance(transfers, dict))
            or info.get("borrow_bitcode", False) != bool((transfers or {}).get("seed_bitcode_links"))):
        raise ValueError("inconsistent seed transfer policy")
    metrics = {"fork": [], alternative: []}
    follow = info.get("follow_up", False)
    if type(follow) is not bool or follow and (not stock or first + 2 * pairs > 65535):
        raise ValueError("invalid follow-up arm")
    tests = set()
    for trial, ((mode, edit), row) in enumerate(zip(design(first, pairs, alternative), rows), 1):
        measured = check_trial(row, count, mode, trial, edit)
        if ("follow_up" in row) != follow:
            raise ValueError("missing or unexpected follow-up arm")
        if follow:
            warm = row["follow_up"]
            if (warm.get("private_candidates") != count or warm.get("seed_preparations") != 0
                    or warm["tests_sha256"] != row["tests_sha256"]):
                raise ValueError("expected a private follow-up build in each checkout")
            measured["warm"] = check_trial(warm, count, mode, trial, edit + pairs)
        if info.get("lean"):
            check_frontend(row, count)
        if info.get("observe"):
            if (len(row["invalidation"]) != count
                    or not 0 <= row["identical_object"] <= row["objects"]
                    or not 0 <= row["identical_bitcode"] <= row["bitcode"]):
                raise ValueError("incomplete graph or work product comparison")
            for observation in row["invalidation"]:
                check_path(observation)
                if info.get("thin_audit") and "thin" not in observation:
                    raise ValueError("missing ThinLTO handoff")
        tests.add(row["tests_sha256"])
        if stock:
            check_stock(row, count, mode, info["metadata_bytes"], transfers)
            if queued and mode == "borrowed":
                times = row.get("seed_wait_us", [])
                if (not isinstance(times, list) or len(times) != count
                        or any(type(t) is not int or t < 0 for t in times)):
                    raise ValueError("missing preparation grant")
                measured["setup_wait_ms"] = median(times) / 1000
            elif "seed_wait_us" in row:
                raise ValueError("unexpected preparation grant")
            if transfers is not None and mode == "borrowed":
                if row["same_bitcode"] > count * transfers["seed_bitcode_links"]:
                    raise ValueError("more shared bitcode than links")
            measured["prepare_ms"] = median(s["seed_prepare_us"] for s in row["preparation"]) / 1000
        else:
            scaling.check_graph_reads(row["graph_reads"], count, info["graph_read"])
            if not all(item["graph_decoded"] for item in row["graph_reads"]):
                raise ValueError("missing graph decode")
        if storage:
            choice = dict(seed_selected=1, seed_loaded=1) if mode == "direct" else None
            if (row.get("selections") != [choice] * count
                    or not 0 <= row["shared_native_bytes"] <= row["native_bytes"]
                    or row["private_metadata_bytes"] <= 0):
                raise ValueError(f"inconsistent donor observations at trial {trial}")
            for k in ("shared_native", "native", "private_metadata"):
                measured[k + "_mib"] = row[k + "_bytes"] / 2**20
        metrics[mode].append(measured)
    if len(tests) != 1:
        raise ValueError("test outcomes differ")
    for mode, samples in metrics.items():
        result = dict(mode=mode, agents=count, pairs=pairs, baseline_mib=info["baseline_bytes"] / 2**20)
        result["include_producer"] = info.get("include_producer", True)
        result["remap_dependencies"] = info.get("remap_dependencies", False)
        result["wrapper_maps"] = info.get("wrapper_maps", False)
        if queued and mode == "borrowed":
            result["setup_wait_ms"] = median(s["setup_wait_ms"] for s in samples)
        result["cargo_jobs"] = info.get("cargo_jobs")
        if stock:
            result["prepare_ms"] = median(s["prepare_ms"] for s in samples)
            if transfers is not None and mode == "borrowed":
                result.update({k: count * v for k, v in transfers.items()})
        if storage:
            for k in ("shared_native_mib", "native_mib", "private_metadata_mib"):
                result[k] = median(s[k] for s in samples)
        for k in ("wall_s", "cpu_s", "compiler_cpu_s", "linker_cpu_s", "peak_private_ws_gib",
                  "peak_private_gib", "private_ws_gib_seconds", "read_mib", "write_mib", "same_object", "objects",
                  "same_bitcode", "bitcode"):
            result[k] = median(s[k] for s in samples)
            if follow:
                result["warm_" + k] = median(s["warm"][k] for s in samples)
        for k in ("wall_s", "cpu_s", "compiler_cpu_s", "linker_cpu_s"):
            result["total_" + k] = sum(s[k] for s in samples)
            if follow:
                result["warm_total_" + k] = sum(s["warm"][k] for s in samples)
        yield result


def check_frontend(row, count):
    if row.get("early_graphs") != count:
        raise ValueError("missing early graph releases")
    scaling.check_views(row["metadata_views"], count, "read")
    scaling.check_resolvers(row["resolver_slots"], count)


def run(args):
    import psutil
    from cpu_profile import CpuProfile
    root = args.root.resolve(strict=True)
    env = scaling.environment(root)
    info, project, original, all_trees = scaling.load(root, env)
    if (sys.platform != "win32" or info["project"] != "cargo"
            or not 1 <= args.count <= min(len(all_trees), 32) or args.pairs not in range(2, 33, 2)
            or not 2 <= args.first_edit <= 65535 - args.pairs):
        raise ValueError("use a Windows Cargo fixture, valid width, unused edit range and 2–32 even pairs")
    trees = all_trees[:args.count]
    if not args.include_producer and len(all_trees) <= len(trees):
        raise ValueError("prepare one extra checkout or request --include-producer")
    roots = all_trees[:len(trees) + int(not args.include_producer)]
    origin = roots[0] if args.include_producer else roots[-1]
    driver = DEST / "skyforge-rustc.exe"
    wrapper = DEST / "cargo-skyforge.exe"
    stock = args.stock_wrapper is not None
    if args.follow_up and (not stock or args.first_edit + 2 * args.pairs > 65535):
        raise ValueError("--follow-up needs a stock wrapper and two edit numbers per pair")
    if args.borrow_bitcode and not stock:
        raise ValueError("--borrow-bitcode needs a stock wrapper")
    if args.queue_seeds and not args.borrow_bitcode:
        raise ValueError("--queue-seeds needs --borrow-bitcode")
    if stock:
        if args.observe or args.lean or args.graph_read != "control":
            raise ValueError("unmodified rustc cannot report compiler experiment counters")
        driver = Path(benchmark.output(env, "rustup", "which", "--toolchain", STABLE, "rustc"))
        wrapper = args.stock_wrapper.resolve(strict=True)
    target = "target/seed"
    mappings = os.pathsep.join(map(str, sorted(roots)))
    if args.wrapper_maps:
        # Exercise the share subcommand's actual wrapper path. Rustflags
        # remain Cargo's. Keep different untracked root lists disjoint.
        target = "target/" + wrapper_target(roots)
        env.update(SKYFORGE_INTERNAL_MAP_DEPS="1", SKYFORGE_INTERNAL_ROOTS=mappings)
    elif args.remap_dependencies:
        # Explicit experiment only. Mapping every crate changes file!()
        # for absolute paths. Use a disjoint target and the very same
        # ordered flags during priming and in both measured arms.
        target = "target/seedmap"
        env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(
            f"--remap-path-prefix={tree}=/skyforge/src" for tree in sorted(roots))
    command = scaling.command(project)
    env.update(CARGO_TARGET_DIR=target, RUSTC=str(driver), RUSTC_WRAPPER=str(wrapper),
               SKYFORGE_PORT=str(compare.port()), SKYFORGE_IDLE_SECS="2")
    for tree in roots:
        out = tree / target
        if out.resolve() != out or out.is_symlink():
            raise RuntimeError("redirected seed target")
    # Keep dependency warmup, producer and oracle work outside each wave.
    # A prepared fixture may already have the stock compiler's dependencies
    # in its isolated disk cache. Never use that server for a measured run.
    warm = dict(env)
    scope = nullcontext()
    if args.prime_cache:
        cache = root / "cache"
        cache.mkdir(exist_ok=True)
        if cache.resolve() != cache or cache.is_symlink():
            raise RuntimeError("redirected cache")
        warm.pop("RUSTC")
        scope = compare.isolated_cache(cache, warm)
    with scope:
        if args.prime_cache and args.wrapper_maps:
            warm.update(SKYFORGE_INNER_WRAPPER=warm["RUSTC_WRAPPER"], RUSTC_WRAPPER=str(wrapper))
        for index, tree in enumerate(roots):
            print(f"Priming checkout {index + 1}", file=sys.stderr, flush=True)
            scaling.edit(tree, project, original, f"{args.first_edit - 2:04x}{index:02x}")
            _, output, _ = oss.timed_test(tree, warm, command)
            oss.verify(tree, warm, oss.image(tree, target, output))
    env.update(SKYFORGE_INTERNAL_ROOTS=mappings,
               SKYFORGE_PORT=str(compare.port()), SKYFORGE_JOBS=str(args.count),
               SKYFORGE_LINK_JOBS=str(args.count),
               SKYFORGE_TRACE="1", SKYFORGE_GRAPH_READ=args.graph_read)
    if args.lean:
        env.update(SKYFORGE_METADATA_VIEW="read", SKYFORGE_COMPACT_RESOLVER="1", SKYFORGE_RELEASE_GRAPH="early")
    if args.observe:
        env["SKYFORGE_OBSERVE_CGUS"] = "1"
    if args.cargo_jobs:
        env["CARGO_BUILD_JOBS"] = str(args.cargo_jobs)

    with tempfile.TemporaryDirectory(dir=root, prefix="seed-") as tmp:
        # Select a private copy of the wrapper's store namespace. Only
        # the producer and this wave's source folders are visible here.
        base = Path(tmp).resolve()
        producer = base / "producer"
        scaling.edit(origin, project, original, f"{args.first_edit - 1:04x}ff")
        donor = dict(env, SKYFORGE_INTERNAL_STORE=str(producer), SKYFORGE_INTERNAL_SOURCE=str(origin))
        _, output, _ = oss.timed_test(origin, donor, command)
        if "source=producer" not in output:
            raise RuntimeError("no baseline producer")
        donor_mir = inspection(scaling.measurement(output, *ASM_FIELDS)) if args.observe else None
        oss.verify(origin, donor, oss.image(origin, target, output))
        baseline, = producer.glob("unit-*/base-*")
        unit_name = baseline.parent.name
        if (not re.fullmatch(r"unit-[0-9a-f]{16}", unit_name)
                or not re.fullmatch(r"base-[0-9a-f]{16}", baseline.name)
                or baseline.resolve() != baseline or base not in baseline.parents):
            raise RuntimeError("unknown producer")
        snapshot = inventory(baseline)
        size = sum(item[1] for p, item in snapshot.items() if p.name in {"dep-graph.bin", "query-cache.bin"})
        transfers = None
        if stock:
            bits = [v[1] for p, v in snapshot.items() if p.name.endswith(".pre-lto.bc")]
            indexes = sum(v[1] for p, v in snapshot.items()
                          if p.name in {"thin-lto-past-keys.bin", "work-products.bin"})
            transfers = dict(seed_copied_bytes=indexes + (0 if args.borrow_bitcode else sum(bits)),
                             seed_bitcode_bytes=sum(bits) if args.borrow_bitcode else 0,
                             seed_bitcode_links=len(bits) if args.borrow_bitcode else 0)
        oss.emit(project=info["project"], revision=info["revision"], lock_sha256=info["lock_sha256"],
                 command=command, rustc=benchmark.output(env, "rustc", "-vV"),
                 cargo=benchmark.output(env, "cargo", "-Vv"), platform=platform.platform(),
                 driver=scaling.sha(driver), wrapper=scaling.sha(wrapper), psutil=psutil.__version__,
                 prime_cache=args.prime_cache, graph_read=args.graph_read, include_producer=args.include_producer,
                 agents=len(trees), first_edit=args.first_edit, pairs=args.pairs, lean=args.lean,
                 baseline_files=len(snapshot), observe=args.observe, thin_audit=args.observe,
                 donor_mir=donor_mir, cargo_jobs=args.cargo_jobs,
                 remap_dependencies=args.remap_dependencies or args.wrapper_maps, wrapper_maps=args.wrapper_maps,
                 stock=stock, metadata_bytes=size, follow_up=args.follow_up,
                 borrow_bitcode=args.borrow_bitcode, expected_seed_transfers=transfers, queue_seeds=args.queue_seeds,
                 baseline_bytes=sum(v[1] for v in snapshot.values()))
        meter = Meter(CpuProfile(), timeline=True)
        alternative = "borrowed" if stock else "direct"
        for trial, (mode, edit) in enumerate(design(args.first_edit, args.pairs, alternative), 1):
            with tempfile.TemporaryDirectory(dir=base, prefix="wave-") as tmp_wave:
                store = Path(tmp_wave).resolve()
                unit = store / unit_name
                unit.mkdir()
                active = unit / baseline.name
                if store.parent != base or unit.resolve() != unit or active.exists():
                    raise RuntimeError("unexpected private store")
                # A same-volume rename preserves all baseline identities.
                baseline.rename(active)
                for i, tree in enumerate(trees):
                    scaling.edit(tree, project, original, f"{edit:04x}{i:02x}")
                child = dict(env, SKYFORGE_INTERNAL_STORE=str(store))
                child["SKYFORGE_BORROW_METADATA" if stock else "SKYFORGE_DIRECT_SEED"] = (
                    "1" if mode == alternative else "0")
                if mode == "borrowed" and args.borrow_bitcode:
                    child["SKYFORGE_BORROW_METADATA"] = "thin"
                    if args.queue_seeds:
                        child["SKYFORGE_QUEUE_SEEDS"] = "1"

                def invoke(tree):
                    return oss.timed_test(tree, dict(child, SKYFORGE_INTERNAL_SOURCE=str(tree)), command)

                stats, outputs = scaling.wave(trees, invoke, meter)
                stats.update(mode=mode, trial=trial, scenario="edit", edit=edit)
                scaling.check_compiler_observations(stats, len(trees))
                scaling.wave_metrics(stats)
                if args.observe:
                    stats["invalidation"] = [causes(log) for log in outputs]
                    if any("thin" not in r for r in stats["invalidation"]):
                        raise RuntimeError(f"no ThinLTO audit in driver output\n{outputs[0][-3100:]}")
                if args.lean:
                    stats.update(early_graphs=sum(scaling.measurement(log, "early_graph") == {"early_graph": 1}
                                                  for log in outputs),
                                 metadata_views=[scaling.metadata_counters(log) for log in outputs],
                                 resolver_slots=[scaling.measurement(log, "detached_slots", "indexed_slots")
                                                 for log in outputs])
                    check_frontend(stats, len(trees))
                reads, selected = [], []
                if stock:
                    waits = [scaling.measurement(out, "seed_queue_us") for out in outputs]
                    if mode == "borrowed" and args.queue_seeds:
                        stats["seed_wait_us"] = [s["seed_queue_us"] for s in waits]
                    elif any(waits):
                        raise RuntimeError("unexpected seed queue")
                    stats.update(preparation=[scaling.measurement(out, "seed_prepare_us", "metadata_borrowed_bytes")
                                              for out in outputs],
                                 seed_transfers=[scaling.measurement(out, *SEED_FIELDS) for out in outputs],
                                 private_checkpoints=sum(scaling.measurement(out, "private_checkpoint")
                                                         == {"private_checkpoint": 1} for out in outputs))
                images = []
                for tree, log, event in zip(trees, outputs, stats["events_us"]):
                    wanted = "baseline" if mode == "fork" else mode
                    chosen = scaling.measurement(log, "seed_selected", "seed_loaded")
                    read = scaling.measurement(log, *scaling.GRAPH_READ_FIELDS)
                    if not stock:
                        scaling.check_graph_reads([read], 1, args.graph_read)
                    if (f"source={wanted}" not in log or "compile" not in event or "executable" not in event
                            or set(event).intersection(("harness", "run", "result"))
                            or (mode == "direct" and chosen != dict(seed_selected=1, seed_loaded=1))
                            or (mode != "direct" and chosen is not None)
                            or (stock and read is not None) or (not stock and not read["graph_decoded"])):
                        raise RuntimeError(f"unexpected {mode} compilation in {tree}\n{log[-3600:]}")
                    if not stock:
                        reads.append(read)
                    selected.append(chosen)
                    images.append(oss.image(tree, target, log))
                if stock:
                    check_stock(dict(stats, graph_reads=reads, selections=selected), len(trees), mode, size, transfers)

                def confirm(row, programs):
                    with ThreadPoolExecutor(max_workers=len(trees)) as pool:
                        results = set(pool.map(lambda t, p: oss.verify(t, env, p, full=True), trees, programs))
                    if len(results) != 1 or next(iter(results))[0] != 187:
                        raise RuntimeError("different tests or outcomes")
                    if active.resolve() != active or unit.resolve() != unit or snapshot != inventory(active):
                        raise RuntimeError("compilation changed the donor")
                    row["tests_passed"], row["tests_sha256"] = results.pop()
                    row.update(donor_unchanged=True, **shared(unit, len(trees), snapshot, compare_bytes=args.observe))

                confirm(stats, images)
                if args.follow_up:
                    # Leave every private history, Cargo target and lock in
                    # place. Give both arms exactly the same second edit.
                    next_edit = edit + args.pairs
                    for i, tree in enumerate(trees):
                        scaling.edit(tree, project, original, f"{next_edit:04x}{i:02x}")
                    warm, logs = scaling.wave(trees, invoke, meter)
                    warm.update(mode=mode, trial=trial, scenario="edit", edit=next_edit,
                                private_candidates=sum(bool(re.search(
                                    r"^skyforge: candidate .+ source=private(?:\s|$)", log, re.M)) for log in logs),
                                seed_preparations=sum("seed_prepare_us=" in log or "seed_queue_us=" in log
                                                      for log in logs))
                    if warm["private_candidates"] != len(trees) or warm["seed_preparations"]:
                        raise RuntimeError("follow-up unexpectedly initialized a new history")
                    confirm(warm, [oss.image(tree, target, log) for tree, log in zip(trees, logs)])
                    check_trial(warm, len(trees), mode, trial, next_edit)
                    if warm["tests_sha256"] != stats["tests_sha256"]:
                        raise RuntimeError("changed test set in follow-up")
                    stats["follow_up"] = warm
                if baseline.exists() or baseline.parent.resolve() != baseline.parent:
                    raise RuntimeError("producer directory changed")
                active.rename(baseline)
                oss.emit(**stats, graph_reads=reads, selections=selected)
                print(f"{trial} {mode} {stats['wall_us'] / 1e6:.3f}s", file=sys.stderr, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--root", type=Path)
    operation.add_argument("--summarize", nargs="+", type=Path, metavar="FILE")
    parser.add_argument("--count", type=int, default=3)
    parser.add_argument("--cargo-jobs", type=int, metavar="N", choices=range(1, 1025),
                        help="set each Cargo jobserver budget on both paths after priming dependencies")
    parser.add_argument("--pairs", type=int, default=4)
    parser.add_argument("--first-edit", type=int)
    parser.add_argument("--prime-cache", action="store_true", help="use fixture sccache only for preparation")
    parser.add_argument("--stock-wrapper", type=Path, metavar="EXE",
                        help="compare metadata links with copies using this wrapper and stock rustc")
    parser.add_argument("--borrow-bitcode", action="store_true",
                        help="also borrow bitcode in a separate pinned stock-compiler history")
    parser.add_argument("--queue-seeds", action="store_true",
                        help="serialize preparation of borrowed bitcode from the same donor")
    parser.add_argument("--follow-up", action="store_true",
                        help="also measure the next edit independently in every stock private history")
    paths = parser.add_mutually_exclusive_group()
    paths.add_argument("--remap-dependencies", action="store_true",
                       help="apply encoded rustflags in an isolated fixture (changes absolute file!())")
    paths.add_argument("--wrapper-maps", action="store_true",
                       help="apply Skyforge wrapper maps including dependencies (changes absolute file!())")
    parser.add_argument("--include-producer", action="store_true",
                        help="let the first measured checkout supply the donor instead of a separate one")
    parser.add_argument("--graph-read", choices=scaling.GRAPH_READ_MODES, default="control")
    parser.add_argument("--observe", action="store_true",
                        help="trace previous red paths after submission and compare native bytes outside timing")
    parser.add_argument("--lean", action="store_true",
                        help="use guarded metadata views, compact resolver and early graph release on both paths")
    options = parser.parse_args()
    if options.summarize:
        for path in options.summarize:
            for result in summaries(path):
                oss.emit(**result)
    elif options.first_edit is None:
        parser.error("--first-edit is required with --root")
    else:
        run(options)
