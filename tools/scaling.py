"""Measure concurrent warm release test compilation, excluding test execution."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
from statistics import median
import sys
import tempfile
import threading
from time import perf_counter_ns

import benchmark
import compare
import oss
import rotating
from oss import image, verify
from rustc import STABLE
from session_bench import CARGO, DRIVER, LAUNCHER, Meter, Session

TARGETS = {"cargo": "a", "sccache": "b", "session": "c"}
ALL_TARGETS = {**TARGETS, "cli": "d", "share": "skyforge", "prepared": "e"}
ROOT = Path(__file__).resolve().parents[1]
SUFFIX = ".exe" if os.name == "nt" else ""
CLI = ROOT / "target/release" / ("skyforge" + SUFFIX)
PREPARED = ROOT / "target" / ("partition" if SUFFIX else "experiment") / "release" / CLI.name
FEEDBACK_LAYOUTS = ("feedback", "pool")
NAMED_LAYOUTS = ("adapt", "focus", "caller", *FEEDBACK_LAYOUTS)
GROUP_LAYOUTS = ("record", "keep", *NAMED_LAYOUTS)


def cargo_tests(system):
    return 186 if system.startswith("Linux") else 187


def sha(path):
    # Some inputs are 100+ MiB dep graphs. Keep validation outside the wave
    # and stream from a bounded buffer, even for a single large file.
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def environment(root, host_opt_level=None, codegen_units=None, lto_off=False):
    env = {k: v for k, v in benchmark.environment(STABLE).items()
           if not k.startswith("SCCACHE") and k != "RUST_LOG"}
    home = root / "home"
    if any((home / name).exists() for name in ("config", "config.toml")):
        raise RuntimeError("expected an isolated Cargo home")
    env.update(CARGO_HOME=str(home), CARGO_BUILD_INCREMENTAL="true")
    if host_opt_level is not None:
        env["CARGO_PROFILE_RELEASE_BUILD_OVERRIDE_OPT_LEVEL"] = str(host_opt_level)
    if codegen_units is not None:
        if not 1 <= codegen_units <= 1024:
            raise ValueError("expected 1..1024 codegen units")
        env["CARGO_PROFILE_RELEASE_CODEGEN_UNITS"] = str(codegen_units)
    if lto_off:
        env["CARGO_PROFILE_RELEASE_LTO"] = "off"
    return env


def prepare(args):
    if args.copies and args.worktrees_root:
        raise ValueError("--copies and --worktrees-root are mutually exclusive")
    root = args.root
    root.mkdir(parents=True, exist_ok=False)
    if args.worktrees_root:
        args.worktrees_root.mkdir(parents=True, exist_ok=True)
    env = environment(root)
    project = oss.PROJECTS[args.project]
    trees, original, lock = oss.prepare(
        root, args.project, project, env, args.count,
        worktree_root=args.worktrees_root, copies=args.copies)
    manifest = dict(project=args.project, revision=project.revision, lock_sha256=lock,
                    original_sha256=hashlib.sha256(original.encode()).hexdigest(),
                    copies=args.copies, trees=[str(tree) for tree in trees[1:]])
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(*trees[1:], sep="\n")


def load(root, env):
    info = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    project = oss.PROJECTS[info["project"]]
    original = (root / "base" / project.source).read_text(encoding="utf-8")
    trees = list(map(Path, info["trees"]))
    if (info["revision"] != project.revision or len(set(trees)) != len(trees)
            or info["original_sha256"] != hashlib.sha256(original.encode()).hexdigest()):
        raise RuntimeError("benchmark fixture changed")
    for index, tree in enumerate(trees):
        expected = root / "base/.git"
        if info.get("copies"):
            expected = tree / ".git"
            if tree != root / f"a{index}" or expected.resolve() != expected or not expected.is_dir():
                raise RuntimeError("unexpected benchmark copy path")
        common = oss.command(tree, env, "git", "rev-parse", "--path-format=absolute", "--git-common-dir")
        changes = oss.command(tree, env, "git", "-c", "core.autocrlf=false", "diff",
                              "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames",
                              "-z", "HEAD", "--")
        if (Path(common.strip()).resolve() != expected.resolve()
                or oss.command(tree, env, "git", "rev-parse", "HEAD").strip() != project.revision
                or set(changes.split("\0")) - {"", "Cargo.lock", project.tests, project.source}
                or sha(tree / "Cargo.lock") != info["lock_sha256"]
                or sha(tree / project.tests) != sha(root / "base" / project.tests)):
            raise RuntimeError(f"unexpected benchmark checkout at {tree}")
    return info, project, original, trees


def edit(tree, project, original, token):
    def variant(value):
        return original.replace(project.needle, project.replacement.replace("@value", value))

    source = tree / project.source
    expected = tree / "skyforge.expected"
    for dest in (source, expected):
        if dest.resolve() != dest or dest.is_symlink() or (dest.exists() and dest.stat().st_nlink > 1):
            raise RuntimeError(f"refusing to edit a redirected path: {dest}")
    old = expected.read_text("ascii") if expected.exists() else None
    if (old is not None and not re.fullmatch("[0-9a-f]{6}", old)
            or source.read_text(encoding="utf-8") != (variant(old) if old else original)):
        raise RuntimeError(f"refusing to overwrite an unexpected edit in {source}")
    source.write_bytes(variant(token).encode())
    expected.write_text(token, encoding="ascii")


def configure(mode, root, scope, env):
    env["CARGO_TARGET_DIR"] = "target/" + ALL_TARGETS[mode]
    if mode == "session":
        env.update(SKYFORGE_SESSION_TRACE="1", SKYFORGE_SESSION_IDLE="3600",
                   SKYFORGE_PORT=str(compare.port()))
    if mode in ("cli", "share", "prepared"):
        env["SKYFORGE_PORT"] = str(compare.port())
    if mode == "share":
        info = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        if info.get("copies"):
            env["SKYFORGE_COPIES"] = os.pathsep.join(info["trees"])
    if mode == "sccache":
        cache = root / "cache"
        cache.mkdir(exist_ok=True)
        return scope.enter_context(compare.isolated_cache(cache, env))[0]


def command(project):
    return ["cargo", "test", "--release", "--offline", "--locked", *project.target, "--no-run"]


def invocation(project, mode, cli):
    args = command(project)
    if mode in ("cli", "share"):
        return [cli] + (["share"] if mode == "share" else []) + args[1:]
    if mode == "prepared":
        return [PREPARED, *args[1:]]
    return args


def identity(env, path, prepared=False):
    files = [path, path.with_name("cargo-skyforge" + SUFFIX)]
    if prepared:
        files.extend([path.with_name("skyforge-rustc" + SUFFIX),
                      path.with_name("skyforge-partition-v2")])
    return dict(version=benchmark.output(env, path, "--version"),
                sha256={p.name: sha(p) for p in files})


def experiment(args):
    options = {}
    if getattr(args, "prepared_session", False):
        options["SKYFORGE_BENCH_PREPARED"] = "1"
    if args.graph_writes:
        if (args.graph_writes == "checkpoint" and args.incremental_link
                and args.stage_objects not in ("digest", "journal")):
            raise ValueError("incremental checkpoints require --stage-objects digest or journal")
        options["SKYFORGE_GRAPH_WRITES"] = args.graph_writes
    if getattr(args, "checkpoint_interval", None) is not None:
        if args.graph_writes != "checkpoint" or args.checkpoint_interval not in CHECKPOINT_INTERVALS:
            raise ValueError("--checkpoint-interval requires --graph-writes checkpoint and 1, 3, 6 or 12")
        options["SKYFORGE_CHECKPOINT_INTERVAL"] = str(args.checkpoint_interval)
    if getattr(args, "graph_delta", None):
        if args.graph_writes != "checkpoint":
            raise ValueError("--graph-delta requires --graph-writes checkpoint")
        options["SKYFORGE_GRAPH_DELTA"] = args.graph_delta
    if getattr(args, "spread_checkpoints", False):
        if args.graph_writes != "checkpoint" or getattr(args, "resume_checkpoint", False):
            raise ValueError("--spread-checkpoints requires new checkpoint sessions")
        options["SKYFORGE_CHECKPOINT_SPREAD"] = "1"
    if args.stage_objects:
        if not args.incremental_link:
            raise ValueError("--stage-objects needs --incremental-link")
        if args.stage_objects in ("group", "delta") and args.cgu_groups not in NAMED_LAYOUTS:
            raise ValueError(f"--stage-objects {args.stage_objects} needs a named --cgu-groups layout")
        options["SKYFORGE_OBJECT_STAGE"] = "1" if args.stage_objects == "directory" else args.stage_objects
    if args.object_batch:
        if args.object_batch == "slots" and args.stage_objects != "journal":
            raise ValueError("--object-batch slots requires --stage-objects journal")
        if args.object_batch == "retain" and args.stage_objects not in ("digest", "journal"):
            raise ValueError("--object-batch retain requires --stage-objects digest or journal")
        if args.object_batch in ("fused", "scratch") and args.stage_objects != "digest":
            raise ValueError(f"--object-batch {args.object_batch} requires --stage-objects digest")
        options["SKYFORGE_BATCH_CGU"] = args.object_batch
    if getattr(args, "borrow_bitcode", False):
        if args.graph_writes != "checkpoint" or args.object_batch in (None, "control"):
            raise ValueError("--borrow-bitcode requires checkpoint writes and a batched backend")
        options["SKYFORGE_BORROW_BITCODE"] = "1"
    if getattr(args, "recycle_inputs", None):
        if (not args.borrow_bitcode or args.object_batch != "retain" or args.stage_objects != "digest"
                or args.cgu_groups):
            raise ValueError("--recycle-inputs needs borrowed bitcode and retained digest staging without groups")
        options["SKYFORGE_RECYCLE_INPUTS"] = "1"
    if getattr(args, "unify_objects", None):
        if not args.recycle_inputs:
            raise ValueError("--unify-objects needs --recycle-inputs")
        options["SKYFORGE_UNIFY_OBJECTS"] = "1"
    if getattr(args, "resume_checkpoint", False):
        if (args.graph_writes, args.stage_objects, args.object_batch) != ("checkpoint", "digest", "retain"):
            raise ValueError("--resume-checkpoint requires checkpoint writes and retained digest staging")
        options["SKYFORGE_RESUME_CHECKPOINT"] = "1"
    if args.isolate_cgu:
        options["SKYFORGE_CGU_ISOLATION"] = args.isolate_cgu
    if args.cgu_groups:
        if args.isolate_cgu:
            raise ValueError("choose either --cgu-groups or --isolate-cgu")
        options["SKYFORGE_CGU_GROUPS"] = args.cgu_groups
    if args.prefetch_hir:
        if args.frontend_jobs is None or args.frontend_jobs < 2:
            raise ValueError("--prefetch-hir requires at least two --frontend-jobs")
        options["SKYFORGE_PREFETCH_HIR"] = "1"
    if options and "session" not in args.modes:
        raise ValueError("compiler experiments require session mode")
    return options


def launcher(options):
    switches = {"SKYFORGE_GRAPH_WRITES", "SKYFORGE_OBJECT_STAGE", "SKYFORGE_BATCH_CGU",
                "SKYFORGE_PREFETCH_HIR", "SKYFORGE_CGU_ISOLATION", "SKYFORGE_CGU_GROUPS",
                "SKYFORGE_PHASE_PROFILE", "SKYFORGE_METADATA_VIEW", "SKYFORGE_PHASE_LIMIT",
                "SKYFORGE_RELEASE_GRAPH", "SKYFORGE_COMPACT_RESOLVER", "SKYFORGE_TRAIT_CANDIDATES",
                "SKYFORGE_OWNER_HASH", "SKYFORGE_EXPANSION", "SKYFORGE_PARSER",
                "SKYFORGE_GRAPH_READ", "SKYFORGE_QUERY_VIEW"}
    switches.update("SKYFORGE_" + feature.upper() for feature in TABLE_FIELDS)
    if switches.isdisjoint(options):
        return PREPARED if options.get("SKYFORGE_BENCH_PREPARED") == "1" else LAUNCHER
    if options.get("SKYFORGE_BENCH_PREPARED") == "1":
        raise ValueError("prepared session cannot select other experimental drivers")
    from build_experiment import DEST
    path = DEST / LAUNCHER.name
    if sys.platform == "linux" and (switches.intersection(options) - {
            "SKYFORGE_CGU_GROUPS", "SKYFORGE_CGU_ISOLATION", "SKYFORGE_EXPANSION"} or
            options.get("SKYFORGE_CGU_GROUPS") in FEEDBACK_LAYOUTS):
        raise ValueError("Linux supports local partitioning without Windows feedback or pooling")
    if not all((DEST / p.name).is_file() for p in (LAUNCHER, DRIVER, CARGO)):
        raise RuntimeError("run python tools/build_experiment.py first")
    return path


def prime(args):
    env = environment(args.root, args.host_opt_level, args.codegen_units, args.lto_off)
    _, project, original, trees = load(args.root, env)
    if not 0 <= args.start < args.count <= len(trees):
        raise ValueError("expected 0 <= start < count <= number of worktrees")
    if args.incremental_link and (os.name != "nt" or "session" not in args.modes):
        raise ValueError("incremental links require a Windows MSVC session")
    options = experiment(args)
    for mode in args.modes:
        with ExitStack() as scope:
            child = env.copy()
            configure(mode, args.root, scope, child)
            if mode == "session" and args.incremental_link:
                child["SKYFORGE_MSVC_INCREMENTAL"] = "force"
            if mode == "session":
                child.update(options)

            def build(i):
                tree = trees[i]
                edit(tree, project, original, f"0000{i:02x}")
                print(f"Priming {mode} {i + 1}", flush=True)
                if mode == "session":
                    session = Session("scheduled", launcher=launcher(child))
                    try:
                        us, out, _ = session.run(tree, child.copy(), command(project))
                    finally:
                        session.close()
                else:
                    us, out, _ = oss.timed_test(tree, child, invocation(project, mode, args.cli.resolve()))
                verify(tree, child, image(tree, child["CARGO_TARGET_DIR"], out))
                print(f"Verified {mode} {i + 1} in {us / 1e6:.2f}s", flush=True)

            with ThreadPoolExecutor(max_workers=args.batch) as pool:
                list(pool.map(build, range(args.start, args.count)))


def storage(args):
    env = environment(args.root)
    info, _, _, trees = load(args.root, env)
    if not 1 <= args.count <= len(trees):
        raise ValueError("choose a measured worktree count")
    trees = trees[:args.count]
    for mode in args.modes:
        name = ALL_TARGETS[mode]
        outputs = [tree / "target" / name for tree in trees]
        if not all(p.is_dir() for p in outputs):
            raise ValueError(f"missing targets for {mode}")
        cache = {"cargo": [], "sccache": [args.root / "cache"],
                 "session": [args.root / "home/skyforge"]}[mode]
        detail = {}
        if args.checkpoints:
            import checkpoint_storage
            retained = checkpoint_storage.measure(outputs)
            detail["link_pool"] = retained.pop("pool")
            detail["combined"] = retained.pop("combined")
            detail["retired"] = retained
        oss.emit(project=info["project"], agents=args.count, mode=mode,
                 targets=oss.disk_bytes(outputs), cache=oss.disk_bytes(cache), **detail)


def wave(trees, invoke, meter):
    """Release workers together after all source IO, stop before any verification."""
    ready = threading.Barrier(len(trees) + 1)
    gate = threading.Event()

    def worker(tree):
        ready.wait()
        gate.wait()
        offset = (perf_counter_ns() - begin) // 1000
        return offset, *invoke(tree)

    with ThreadPoolExecutor(max_workers=len(trees)) as pool:
        tasks = [pool.submit(worker, t) for t in trees]
        ready.wait()
        try:
            meter.start()
        finally:
            begin = perf_counter_ns()
            gate.set()
        try:
            samples = [task.result() for task in tasks]
            wall = (perf_counter_ns() - begin) // 1000
        finally:
            usage = meter.finish()
    starts, elapsed, outputs, events = zip(*samples)
    usage.update(wall_us=wall, start_offsets_us=starts, durations_us=elapsed, events_us=events)
    return usage, outputs


def object_sessions(tree, env):
    # Different release settings can leave several incremental unit keys.
    # Use publication of a new finalized session, never directory timestamps.
    root = tree / env["CARGO_TARGET_DIR"]
    prefix = "skyforge-session*/*/" if root.name == TARGETS["session"] else ""
    return {p for p in root.glob(prefix + "release/incremental/cargo-*/s-*")
            if p.is_dir() and not p.name.endswith("-working")}


def thin_lto_keys(directory):
    """Read the pinned LLVM backend's diagnostic map outside the timer."""
    path = directory / "thin-lto-past-keys.bin"
    try:
        with path.open("rb") as stream:
            data = stream.read(1024 * 1024 + 1)
    except FileNotFoundError:
        return None
    if len(data) > 1024 * 1024:
        raise RuntimeError("unexpected ThinLTO key map size")
    keys = {}
    for line in data.splitlines():
        fields = line.split(b" ")
        if len(fields) != 2 or not all(fields) or fields[0] in keys:
            raise RuntimeError("unexpected ThinLTO key record")
        keys[fields[0]] = fields[1]
    return keys


def hold_objects(tree, env, temp):
    """Keep old file IDs alive across rustc's garbage collection."""
    prior = {}
    for directory in sorted(object_sessions(tree, env)):
        objects = {}
        for path in directory.glob("*.o"):
            # Short names keep this probe usable on Windows.
            held = temp / f"{len(prior)}-{len(objects)}.o"
            os.link(path, held)
            objects[path.name] = held
        prior[directory] = objects, thin_lto_keys(directory)
    if not prior:
        raise RuntimeError(f"missing finalized Cargo sessions in {tree}")
    return prior


def reused_objects(tree, env, prior):
    published = object_sessions(tree, env) - prior.keys()
    if len(published) != 1:
        raise RuntimeError(f"expected one new Cargo session in {tree}, saw {len(published)}")
    directory, = published
    current = list(directory.glob("*.o"))
    previous = [pair for path, pair in prior.items() if path.parent == directory.parent and pair[0]]
    if not current or not previous:
        raise RuntimeError(f"missing warm objects for the measured profile in {directory.parent}")
    reused = sum(any(p.name in files and p.samefile(files[p.name]) for files, _ in previous)
                 for p in current)
    common = sum(any(p.name in files for files, _ in previous) for p in current)
    stats = dict(objects=len(current), same_object=reused, common_names=common,
                 bitcode_files=sum(1 for _ in directory.glob("*.bc")))
    # Without a unique predecessor we cannot attribute changes to one map.
    new = thin_lto_keys(directory)
    if new is not None and len(previous) == 1 and previous[0][1] is not None:
        old = previous[0][1]
        stats.update(lto_keys=len(new), common_lto_modules=len(old.keys() & new.keys()),
                     same_lto_key=sum(old.get(name) == key for name, key in new.items()))
    return stats


def retained_checkpoint(tree, env, prior):
    """A deferred publication leaves the previous session in place.

    The old objects being present is not evidence that LLVM reused them.
    """
    completed = object_sessions(tree, env)
    if completed - prior.keys() or not completed:
        raise RuntimeError(f"checkpoint baseline was replaced in {tree}")
    for directory in completed:
        objects, keys = prior[directory]
        if (not objects or keys != thin_lto_keys(directory)
                or {p.name for p in directory.glob("*.o")} != objects.keys()
                or any(not (directory / name).samefile(ref) for name, ref in objects.items())):
            raise RuntimeError(f"checkpoint contents changed in {tree}")


def diagnostics(out, tree, env, held, *, compiler_trace):
    events = {}
    passes = {}
    for line in out.splitlines():
        if line.startswith(("skyforge: backend ", "skyforge: frontend ", "skyforge: queries ",
                            "skyforge: incremental ", "skyforge: measurements ",
                            "skyforge: functions ", "skyforge: msvc ", "skyforge: test_runtime ")):
            events.update(oss.counters(line))
        elif line.startswith("time: {"):
            data = json.loads(line[6:])
            passes[data["pass"]] = data["time"]
    if compiler_trace and ("through_expansion_us" not in events or "green_cgus" not in events):
        raise RuntimeError(f"incomplete rustc trace at {tree}\n{out[-1500:]}")
    if "stable_objects" in events:
        # English MSVC messages are the evidence of an actual update. An
        # existing database, or stable object paths alone, prove neither.
        message = out.lower()
        full = "performing full link" in message
        events.update(full_link=int(full), link_update=int(
            not full and "modules have changed" in message),
            link_added_files=message.count("link : new file:"),
            link_removed_files=message.count("link : removed file:"),
            link_added_fallback=int("object file added; performing full link" in message))
    if held is not None and events.get("checkpoint_step"):
        retained_checkpoint(tree, env, held)
    elif held is not None:
        events.update(reused_objects(tree, env, held))
    return dict(counters=events, pass_seconds=passes)


CPU_MARKS = ("start", "expanded", "analyzed", "submitted", "joined", "prelink", "end")


def compiler_cpu(row):
    """Sum process CPU deltas, including every concurrent compiler thread.

    Phase names denote callback boundaries. Backend work can overlap query
    serialization. A missing counter makes the breakdown unavailable.
    """
    phases = {phase: 0 for phase in CPU_MARKS[1:]}
    probes = row.get("diagnostics", [])
    if len(probes) != len(row["durations_us"]):
        return None
    for probe in probes:
        events = probe["counters"]
        for kind in ("user", "kernel"):
            values = [events.get(f"{kind}_{mark}_us") for mark in CPU_MARKS]
            if None in values:
                return None
            for mark, before, after in zip(CPU_MARKS[1:], values, values[1:]):
                if after < before:
                    raise ValueError(f"non-monotonic {kind} CPU at {mark}")
                phases[mark] += after - before
    return phases


def worker(cfg):
    mode = cfg["mode"]
    env = os.environ.copy()
    project = oss.PROJECTS[cfg["project"]]
    trees = list(map(Path, cfg["trees"]))
    profiler = None
    if cfg["cpu_profile"]:
        from cpu_profile import CpuProfile
        profiler = CpuProfile()
    with ExitStack() as scope:
        disk_sample = None
        trace = mode == "session" and cfg["diagnose"]
        if mode == "session":
            env.update(cfg["options"])
        elif mode in ("cli", "share", "prepared"):
            env.update({k: v for k, v in cfg["options"].items()
                        if k in ("SKYFORGE_JOBS", "SKYFORGE_LINK_JOBS")})
        if cfg.get("disk_profile"):
            import disk_profile
            drives = ((tree / "target" / ALL_TARGETS[mode]).resolve().drive for tree in trees)
            disk_sample = scope.enter_context(disk_profile.counters(drives))
        # Create the Job before configure() can launch sccache.
        if cfg.get("linux_cgroup"):
            from linux_meter import LinuxMeter
            meter = LinuxMeter(cfg["unit"], scope)
        else:
            meter = Meter(profiler, timeline=cfg.get("timeline", False), disk_sample=disk_sample)
        snapshot = configure(mode, Path(cfg["root"]), scope, env)
        if snapshot and meter.sample and not meter.sample()[0]:
            raise RuntimeError("sccache escaped its measurement job")
        sessions = {}
        probes = {}
        images = {}
        if mode == "session":
            start = launcher(cfg["options"])
            for tree in trees:
                sessions[tree] = Session("scheduled", launcher=start)
                scope.callback(sessions[tree].close)

        def invoke(tree):
            if sessions:
                return sessions[tree].run(tree, env.copy(), command(project))
            return oss.timed_test(tree, env, invocation(project, mode, cfg["cli"]))

        for line in sys.stdin:
            request = json.loads(line)
            case = request["scenario"]
            if snapshot:
                before = snapshot()
            with ExitStack() as links:
                held = {}
                if cfg["diagnose"] and case != "unchanged" and cfg["project"] == "cargo":
                    for tree in trees:
                        temp = Path(links.enter_context(tempfile.TemporaryDirectory(
                            dir=tree / "target", prefix="sf-observe-")))
                        held[tree] = hold_objects(tree, env, temp)
                usage, outputs = wave(trees, invoke, meter)
                if held or (trace and case != "unchanged"):
                    usage["diagnostics"] = [
                        diagnostics(out, t, env, held.get(t), compiler_trace=trace)
                        for t, out in zip(trees, outputs)
                    ]
            if snapshot:
                delta = {k: v - before[k] for k, v in snapshot().items()}
                errors = ("cache_errors", "cache_read_errors", "cache_write_errors")
                if any(v < 0 for v in delta.values()) or any(delta[k] for k in errors):
                    raise RuntimeError(f"invalid sccache counters: {delta}")
                usage["sccache"] = delta
            paths = {}
            for tree, out, event in zip(trees, outputs, usage["events_us"]):
                paths[tree] = image(tree, env["CARGO_TARGET_DIR"], out)
                if sessions and cfg["options"].get("SKYFORGE_MOLD") and case != "unchanged":
                    comments = benchmark.output(env, "readelf", "-p", ".comment", str(paths[tree]))
                    if not re.search(r"\]\s+mold [0-9]", comments):
                        raise RuntimeError(f"missing mold linker identification in {tree}")
                if (("compile" in event) != (case != "unchanged") or "executable" not in event
                        or set(event).intersection(("harness", "run", "result"))):
                    raise RuntimeError(f"unexpected {case} build in {tree}\n{out}")
                if cfg["project"] == "cargo" and case != "unchanged":
                    compiled = re.findall(r"^\s*Compiling (\S+)", out, re.M)
                    if compiled != ["cargo"]:
                        raise RuntimeError(f"expected only cargo to be dirty, saw {compiled}")
                digest = sha(paths[tree])
                if case == "unchanged" and images[tree] != digest:
                    raise RuntimeError(f"unexpected image change at {tree}")
                images[tree] = digest
                if sessions:
                    session = sessions[tree]
                    session.audit()
                    if case != "open" and not session.events.get("graph_hit"):
                        raise RuntimeError(f"lost prepared graph in {tree}\n{out}")
                else:
                    probe = (tree / env["CARGO_TARGET_DIR"] / ".rustc_info.json").read_bytes()
                    if probes.setdefault(tree, probe) != probe:
                        raise RuntimeError(f"compiler probes regenerated in {tree}")
            if sessions:
                usage["session"] = [sessions[t].events for t in trees]
                if cfg["options"].get("SKYFORGE_GRAPH_WRITES") == "checkpoint" and case != "unchanged":
                    period = checkpoint_interval(cfg["options"])
                    usage["checkpoint_steps"] = [checkpoint_step(out, period) for out in outputs]
                    if delta := cfg["options"].get("SKYFORGE_GRAPH_DELTA"):
                        usage["graph_deltas"] = [delta_counters(out) for out in outputs]
                        check_deltas(usage["graph_deltas"], usage["checkpoint_steps"], delta)
                elif "SKYFORGE_GRAPH_WRITES" in cfg["options"] and case != "unchanged":
                    usage["graph_writes"] = [graph_counters(out) for out in outputs]
                if "SKYFORGE_BATCH_CGU" in cfg["options"] and case != "unchanged":
                    usage["object_batches"] = [object_counters(out) for out in outputs]
                if "SKYFORGE_BORROW_BITCODE" in cfg["options"] and case != "unchanged":
                    usage["bitcode_inputs"] = [measurement(out, "borrowed_bitcode") for out in outputs]
                    check_bitcode(dict(usage, scenario=case), len(trees))
                if "SKYFORGE_CGU_ISOLATION" in cfg["options"] and case != "unchanged":
                    usage["isolations"] = [measurement(out, "isolated_cgu", "retained_cgu", "inline_copies")
                                           for out in outputs]
                if "SKYFORGE_CGU_GROUPS" in cfg["options"] and case != "unchanged":
                    usage["layouts"] = [group_counters(out) for out in outputs]
                if ("SKYFORGE_CGU_GROUPS" in cfg["options"]
                        and cfg["options"].get("SKYFORGE_OBJECT_STAGE") in ("group", "delta", "journal")
                        and case != "unchanged"):
                    usage["link_inputs"] = [measurement(out, "anchors", "planned") for out in outputs]
                if cfg["options"].get("SKYFORGE_OBJECT_STAGE") == "digest" and case != "unchanged":
                    usage["digest_inputs"] = [measurement(out, "digested", "generated") for out in outputs]
                if cfg["options"].get("SKYFORGE_OBJECT_STAGE") == "journal" and case != "unchanged":
                    usage["input_history"] = [input_history(out) for out in outputs]
                if "SKYFORGE_PHASE_PROFILE" in cfg["options"] and case != "unchanged":
                    import phase_costs
                    usage["compiler_phases"] = [phase_costs.parse(out) for out in outputs]
                    if "object_batches" in usage:
                        tasks = [phase_costs.parse_tasks(out) for out in outputs]
                        if any(tasks):
                            usage["backend_tasks"] = tasks
                            phase_costs.check_tasks(usage)
                    if "SKYFORGE_INPUT_IO" in cfg["options"]:
                        import input_costs
                        usage["input_costs"] = [measurement(out, *input_costs.FIELDS) for out in outputs]
                        input_costs.check(usage, len(trees))
                        if cfg["options"]["SKYFORGE_INPUT_IO"] == "detail":
                            usage["input_waits"] = [input_costs.waits(out) for out in outputs]
                            input_costs.check_waits(usage, len(trees))
                if "SKYFORGE_METADATA_VIEW" in cfg["options"] and case != "unchanged":
                    usage["metadata_views"] = [metadata_counters(out) for out in outputs]
                    check_views(usage["metadata_views"], len(trees), cfg["options"]["SKYFORGE_METADATA_VIEW"])
                for option, (key, fields) in MAPPINGS.items():
                    if option in cfg["options"] and case != "unchanged":
                        usage[key] = [measurement(out, *fields) for out in outputs]
                        check_mapping(usage[key], len(trees), cfg["options"][option], fields)
                if "SKYFORGE_RELEASE_GRAPH" in cfg["options"] and case != "unchanged":
                    usage["early_graphs"] = sum(measurement(out, "early_graph") == {"early_graph": 1}
                                                for out in outputs)
                    if usage["early_graphs"] != len(trees):
                        raise RuntimeError("compiler retained the dependency graph until linking")
                if "SKYFORGE_COMPACT_RESOLVER" in cfg["options"] and case != "unchanged":
                    usage["resolver_slots"] = [measurement(out, "detached_slots", "indexed_slots")
                                               for out in outputs]
                    check_resolvers(usage["resolver_slots"], len(trees))
                if "SKYFORGE_TRAIT_CANDIDATES" in cfg["options"] and case != "unchanged":
                    usage["trait_candidates"] = [measurement(out, *TRAIT_FIELDS) for out in outputs]
                    check_candidates(usage["trait_candidates"], len(trees), cfg["options"]["SKYFORGE_TRAIT_CANDIDATES"])
                if "SKYFORGE_OWNER_HASH" in cfg["options"] and case != "unchanged":
                    usage["owner_hashes"] = [measurement(out, *OWNER_FIELDS) for out in outputs]
                    check_owners(usage["owner_hashes"], len(trees), cfg["options"]["SKYFORGE_OWNER_HASH"])
                if "SKYFORGE_EXPANSION" in cfg["options"] and case != "unchanged":
                    usage["expansions"] = [measurement(out, *EXPANSION_FIELDS) for out in outputs]
                    check_expansion(usage["expansions"], len(trees), cfg["options"]["SKYFORGE_EXPANSION"])
                if "SKYFORGE_PARSER" in cfg["options"] and case != "unchanged":
                    usage["parser_cursors"] = [measurement(out, *PARSER_FIELDS) for out in outputs]
                    check_parser(usage["parser_cursors"], len(trees), cfg["options"]["SKYFORGE_PARSER"])
                    if cfg["options"]["SKYFORGE_PARSER"] in LAZY_MODES:
                        usage["lazy_cursors"] = [measurement(out, *LAZY_FIELDS) for out in outputs]
                        check_lazy(usage["lazy_cursors"], len(trees), cfg["options"]["SKYFORGE_PARSER"])
                for feature, fields in TABLE_FIELDS.items():
                    setting = cfg["options"].get("SKYFORGE_" + feature.upper())
                    if setting and case != "unchanged":
                        usage[feature] = [measurement(out, *fields) for out in outputs]
                        check_tables(feature, usage[feature], len(trees), setting)
                if "recycle_inputs" in usage:
                    check_recycled_inputs(usage)
                if "SKYFORGE_PHASE_LIMIT" in cfg["options"] and case != "unchanged":
                    usage["phase_limits"] = [measurement(out, *LIMIT_FIELDS) for out in outputs]
                    check_limits(usage["phase_limits"], usage["durations_us"], cfg["options"]["SKYFORGE_PHASE_LIMIT"])
                if "SKYFORGE_PREFETCH_HIR" in cfg["options"] and case != "unchanged":
                    usage["hir_prefetch"] = [measurement(out, "hir_prefetched", "index_us", "prefetch_us")
                                             for out in outputs]
            if case != "unchanged" or request["full"]:
                with ThreadPoolExecutor(max_workers=len(trees)) as pool:
                    outcomes = set(pool.map(lambda t: verify(t, env, paths[t], request["full"]), trees))
                if len(outcomes) != 1:
                    raise RuntimeError("different successful tests across worktrees")
                usage["tests_passed"], usage["tests_sha256"] = outcomes.pop()
                if (request["full"] and cfg["project"] == "cargo"
                        and usage["tests_passed"] != cargo_tests(platform.system())):
                    raise RuntimeError(f"unexpected Cargo test count: {usage['tests_passed']}")
            usage["image_bytes"] = [p.stat().st_size for p in paths.values()]
            if mode == "session" and "SKYFORGE_MSVC_INCREMENTAL" in cfg["options"]:
                usage["ilk_bytes"] = [p.with_suffix(".ilk").stat().st_size for p in paths.values()]
            oss.emit(mode=mode, **request, **usage)


def measurement(output, *fields):
    prefix = "skyforge: measurements "
    rows = [line[len(prefix):] for line in output.splitlines()
            if line.startswith(prefix + fields[0] + "=")]
    if not rows:
        return None  # The driver can legitimately take the ordinary path.
    line, = rows
    if not re.fullmatch(" ".join(name + "=[0-9]+" for name in fields), line):
        raise ValueError(f"invalid compiler measurement: {line}")
    return oss.counters(line)


VIEW_FIELDS = ("mapped_rlibs", "verified_rlibs", "fallback_rlibs", "archive_bytes", "section_bytes")
REUSE_FIELDS = ("view_hits", "view_misses", "view_hit_bytes")
METADATA_MODES = ("read", "verify", "reuse", "check-reuse")
GRAPH_READ_FIELDS = ("graph_read_bytes", "graph_read_only", "graph_read_verified", "graph_read_fallback",
                     "graph_decoded", "graph_decode_us", "graph_before_private", "graph_mapped_private")
GRAPH_READ_MODES = ("control", "read", "verify")
QUERY_VIEW_FIELDS = ("query_view_bytes", "query_view_read", "query_view_verified", "query_view_fallback",
                     "query_cache_loaded", "query_index_us", "query_before_private", "query_mapped_private")
MAPPINGS = {"SKYFORGE_GRAPH_READ": ("graph_reads", GRAPH_READ_FIELDS),
            "SKYFORGE_QUERY_VIEW": ("query_views", QUERY_VIEW_FIELDS)}
LIMIT_FIELDS = ("limited_phase", "phase_wait_us", "phase_hold_us")
PHASE_LIMITS = {"expansion": 1, "analysis": 2, "backend": 3}


def check_graph_reads(samples, count, mode):
    check_mapping(samples, count, mode, GRAPH_READ_FIELDS)


def check_mapping(samples, count, mode, fields):
    query = fields == QUERY_VIEW_FIELDS
    label = "query cache" if query else "graph"
    if mode not in GRAPH_READ_MODES or not isinstance(samples, list) or len(samples) != count:
        raise ValueError(f"missing {label} read measurements")
    for sample in samples:
        if (not isinstance(sample, dict) or sample.keys() != set(fields)
                or any(type(v) is not int or v < 0 for v in sample.values())):
            raise ValueError(f"missing {label} read measurements, update the experimental driver")
        size, direct, checked, fallback, decoded, micros, before, mapped = (sample[k] for k in fields)
        # The query index can be rejected after opening a valid header.
        # Only successful graph decodes have a timing in the graph trace.
        if (direct + fallback > 1 or decoded > 1 or checked != int(mode == "verify" and direct)
                or mode == "control" and (direct or fallback)
                or mode != "control" and size and not (direct or fallback)
                or not size and (direct or decoded or mapped)
                or query and fallback and size
                or micros and not (decoded or query and size)):
            raise ValueError(f"inconsistent {label} read measurements")


def check_limits(observations, durations, phase):
    if len(observations) != len(durations) or phase not in PHASE_LIMITS:
        raise ValueError("unexpected phase limit configuration")
    for sample, elapsed in zip(observations, durations):
        if (not isinstance(sample, dict) or set(sample) != set(LIMIT_FIELDS)
                or any(type(x) is not int or x < 0 for x in sample.values())
                or sample["limited_phase"] != PHASE_LIMITS[phase] or not sample["phase_hold_us"]
                or sample["phase_wait_us"] + sample["phase_hold_us"] > elapsed):
            raise ValueError("missing or inconsistent phase limit data")


def check_resolvers(samples, count):
    if len(samples) != count or any(
            not isinstance(s, dict) or set(s) != {"detached_slots", "indexed_slots"}
            or any(type(v) is not int for v in s.values())
            or not 0 <= s["detached_slots"] < s["indexed_slots"] for s in samples):
        raise ValueError("missing or inconsistent AST index measurements")


TABLE_FIELDS = {
    "lookups": ("defpath_calls", "defpath_fills", "defpath_hits", "defpath_verified",
                "import_calls", "import_slots", "import_hits", "import_saved_slots", "import_verified"),
    "unify_objects": ("unify_checked", "unify_objects", "unify_bytes"),
    "leaf_index": ("leaf_walks", "leaf_candidates", "leaf_verified", "leaf_skipped",
                   "leaf_replayed", "leaf_complete", "leaf_index_ns"),
    "move_scan": ("move_scans", "move_candidates", "move_verified", "move_skipped", "move_scan_ns"),
    "recycle_inputs": ("recycle_claimed", "recycled_bitcode", "recycled_objects", "recycle_fallback",
                       "recycle_discard", "recycle_merge_us", "recycle_missed", "recycle_moved"),
    "sysroot_view": ("sysroot_files", "sysroot_read", "sysroot_verified", "sysroot_fallback",
                     "sysroot_bytes", "sysroot_us", "sysroot_before", "sysroot_after"),
    "module_profile": ("module_files", "module_bytes", "module_scan_us", "module_parse_us", "frontend_us",
                       "module_scan_cycles", "module_parse_cycles", "frontend_cycles", "module_cycles_valid"),
    "bridge": ("bridge_runs", "bridge_spans", "bridge_span_reads", "bridge_streams",
               "bridge_stream_hits", "bridge_checked"),
    "decoded": ("decoded_roots", "decoded_tables", "decoded_filenames", "decoded_spans", "decoded_verified"),
    "capacity": ("initial_nodes", "final_nodes", "partial_hint", "partial_entries", "owner_hint", "owner_entries",
                 "pattern_hint", "pattern_entries", "block_hint", "block_entries"),
}
TABLE_MODES = {"lookups": ("control", "reuse", "verify"),
               "bridge": ("spans", "streams", "both", "verify"), "decoded": ("roots", "spans", "both", "verify"),
               "leaf_index": ("verify", "reuse"), "move_scan": ("verify", "reuse"),
               "capacity": ("measure", "partial", "all", "large"), "sysroot_view": GRAPH_READ_MODES,
               "module_profile": ("1",), "recycle_inputs": ("1",), "unify_objects": ("1",)}


def check_tables(feature, samples, count, mode):
    fields = TABLE_FIELDS[feature]
    if mode not in TABLE_MODES[feature] or not isinstance(samples, list) or len(samples) != count:
        raise ValueError(f"missing {feature} measurements")
    for s in samples:
        if (not isinstance(s, dict) or set(s) != set(fields)
                or any(type(v) is not int or v < 0 for v in s.values())):
            flag = "--frontend"
            if feature in ("sysroot_view", "recycle_inputs", "lookups"):
                flag = "--" + feature.replace("_", "-")
            elif feature == "unify_objects":
                flag = "--recycle-inputs"
            elif feature in ("leaf_index", "move_scan"):
                flag = "--walks"
            raise ValueError(f"expected {feature} measurements, build with {flag}")
        if feature == "lookups":
            calls, fills, hits, checked, imports, slots, repeated, saved, verified = (s[k] for k in fields)
            if (hits + fills > calls or fills > 2048 or hits and not fills
                    or repeated > imports or saved > slots or not repeated and saved
                    or not imports and slots or mode == "control" and (fills or hits or repeated)
                    or checked != (hits if mode == "verify" else 0)
                    or verified != (repeated if mode == "verify" else 0)):
                raise ValueError("inconsistent foreign definition or source import measurements")
        elif feature == "leaf_index":
            walks, candidates, verified, skipped, replayed, complete, _ = (s[k] for k in fields)
            if (complete > 1 or candidates > walks or skipped + replayed != candidates
                    or verified != (candidates if mode == "verify" else 0)
                    or replayed != (candidates if mode == "verify" or not complete else 0)):
                raise ValueError("inconsistent syntax owner walk measurements")
        elif feature == "move_scan":
            scans, candidates, verified, skipped, _ = (s[k] for k in fields)
            if (candidates > scans or verified + skipped != candidates
                    or verified != (candidates if mode == "verify" else 0)):
                raise ValueError("inconsistent move initializer measurements")
        elif feature == "unify_objects":
            checked, objects, size = (s[k] for k in fields)
            if not objects <= checked <= 512 or not objects <= size <= (64 << 20):
                raise ValueError("inconsistent detached object links")
            if not objects and size:
                raise ValueError("bytes without detached object links")
        elif feature == "recycle_inputs":
            claimed, bitcode, objects, fallback, discard, micros, missed, moved = (s[k] for k in fields)
            if (claimed > 1 or fallback > 1 or discard > claimed or max(bitcode, objects) > 4096
                    or max(missed, moved) > 8192 or not claimed and (micros or missed or moved)
                    or (bitcode or objects) and (not claimed or fallback or discard)):
                raise ValueError("inconsistent recycled checkpoint inputs")
        elif feature == "sysroot_view":
            files, read, checked, fallback, size, micros, before, after = (s[k] for k in fields)
            if (read + fallback != (0 if mode == "control" else files)
                    or checked != (read if mode == "verify" else 0)
                    or size < files or not files and (size or micros or before or after)):
                raise ValueError("inconsistent sysroot measurements")
        elif feature == "module_profile":
            files, size, scan, parse, total, scan_cycles, parse_cycles, cycles, valid = (s[k] for k in fields)
            if (scan + parse > total or scan_cycles + parse_cycles > cycles or valid > 1
                    or not valid and cycles or not files and (size or scan or parse or scan_cycles or parse_cycles)):
                raise ValueError("inconsistent external module profile")
        elif feature == "bridge":
            runs, spans, reads, streams, hits, checked = (s[k] for k in fields)
            if (spans > 2048 * runs or (not runs and streams)
                    or (not spans and reads) or (not streams and hits)
                    or (mode == "streams" and spans) or (mode == "spans" and streams)
                    or checked != (reads + hits if mode == "verify" else 0)):
                raise ValueError("inconsistent macro bridge measurements")
        elif feature == "capacity":
            nodes = min(s["initial_nodes"], 1 << 20) if s["initial_nodes"] >= 16384 else 0
            partial = nodes // 4 if mode != "measure" else 0
            more = nodes if mode == "all" else 0
            largest = min(nodes, 1 << 18)
            hints = ((largest, largest // 16, largest // 8, largest // 64) if mode == "large"
                     else (partial, more // 128, more // 32, more // 128))
            if (s["final_nodes"] < s["initial_nodes"]
                    or any(s[k] not in (0, limit) for k, limit in zip(fields[2::2], hints, strict=True))):
                raise ValueError("inconsistent resolver allocation measurements")
        else:
            roots, tables, filenames, spans, checked = (s[k] for k in fields)
            if ((mode == "spans" and (roots or tables or filenames)) or (mode == "roots" and spans)
                    or (not tables and filenames)
                    or checked != (roots + tables + spans if mode == "verify" else 0)):
                raise ValueError("inconsistent decoded metadata measurements")


PARSER_FIELDS = ("parser_statements", "parser_expressions", "cursor_avoided", "cursor_verified")
LAZY_MODES = ("lazy", "lazy-verify")
LAZY_FIELDS = ("lazy_attempted", "lazy_avoided", "lazy_replayed", "lazy_verified", "lazy_steps")


def check_lazy(samples, count, mode):
    if mode not in LAZY_MODES or not isinstance(samples, list) or len(samples) != count:
        raise ValueError("missing deferred cursor measurements")
    for s in samples:
        if (not isinstance(s, dict) or set(s) != set(LAZY_FIELDS)
                or any(type(v) is not int or v < 0 for v in s.values())):
            raise ValueError("expected deferred cursor measurements, build with --lazy-cursor")
        total, avoided, replayed, verified, steps = (s[k] for k in LAZY_FIELDS)
        if (replayed > total or steps > 128 * replayed
                or verified != (total if mode == "lazy-verify" else 0)
                or avoided != (total - replayed if mode == "lazy" else 0)):
            raise ValueError("inconsistent deferred cursor measurements")


def check_parser(samples, count, mode):
    if mode not in ("cursor", "verify", *LAZY_MODES) or not isinstance(samples, list) or len(samples) != count:
        raise ValueError("missing parser measurements")
    for s in samples:
        if (not isinstance(s, dict) or set(s) != set(PARSER_FIELDS)
                or any(type(v) is not int or v < 0 for v in s.values())):
            raise ValueError("expected parser measurements, build with --parser")
        stmts, exprs, saved, checked = (s[k] for k in PARSER_FIELDS)
        if (not stmts + exprs <= saved + checked <= 2 * stmts + exprs
                or (checked if mode in ("cursor", "lazy") else saved)):
            raise ValueError("inconsistent parser measurements")


EXPANSION_MODES = ("leaves", "tokens", "both", "verify")
EXPANSION_FIELDS = ("expansion_walks", "expansion_leaves", "expansion_saved", "expansion_checked",
                    "token_streams", "token_trees", "token_checked")


def check_expansion(samples, count, mode):
    if mode not in EXPANSION_MODES or not isinstance(samples, list) or len(samples) != count:
        raise ValueError("missing expansion measurements")
    for s in samples:
        if (not isinstance(s, dict) or set(s) != set(EXPANSION_FIELDS)
                or any(type(v) is not int or v < 0 for v in s.values())):
            raise ValueError("expected macro expansion measurements, build with --expansion")
        walks, leaves, saved, checked, streams, trees, verified = (s[k] for k in EXPANSION_FIELDS)
        if (not walks or leaves > walks
                or saved != (leaves if mode in ("leaves", "both") else 0)
                or checked != (leaves if mode == "verify" else 0)
                or (mode == "leaves" and streams) or streams > trees or (not streams and trees)
                or verified != (streams if mode == "verify" else 0)):
            raise ValueError("inconsistent expansion measurements")


OWNER_FIELDS = ("owners_hashed", "spans_direct", "spans_fallback", "hashes_verified")


def check_owners(samples, count, mode):
    if mode not in ("reuse", "verify") or len(samples) != count or any(
            not isinstance(s, dict) or set(s) != set(OWNER_FIELDS)
            or any(type(v) is not int or v < 0 for v in s.values())
            or not s["owners_hashed"]
            or s["hashes_verified"] != (s["owners_hashed"] if mode == "verify" else 0)
            for s in samples):
        raise ValueError("missing or inconsistent HIR owner measurements, build with --owners")


TRAIT_FIELDS = ("trait_queries", "trait_hits", "trait_nonempty", "trait_checked", "trait_indexed", "trait_symbols")
TRAIT_MODES = ("reuse", "index", "both", "verify")


def check_candidates(samples, count, mode):
    if mode not in TRAIT_MODES or len(samples) != count or any(
            not isinstance(s, dict) or set(s) != set(TRAIT_FIELDS)
            or any(type(v) is not int for v in s.values())
            or not 0 <= s["trait_nonempty"] <= s["trait_hits"] <= s["trait_queries"]
            or s["trait_checked"] != (s["trait_hits"] if mode == "verify" else 0)
            or not 0 <= s["trait_symbols"] <= 2048 or s["trait_indexed"] < 0
            or (mode == "reuse" and (s["trait_symbols"] or s["trait_indexed"]))
            or (mode == "index" and s["trait_hits"])
            for s in samples):
        raise ValueError("invalid trait measurements, build the experiment with --candidates")


def metadata_counters(output):
    view = measurement(output, *VIEW_FIELDS)
    counts = measurement(output, *REUSE_FIELDS)
    if counts:
        if not view:
            raise ValueError("unexpected mapping reuse measurements")
        view.update(counts)
    return view


def check_views(views, count, mode):
    if len(views) != count or mode not in METADATA_MODES:
        raise ValueError("unexpected metadata view configuration")
    verify = mode in ("verify", "check-reuse")
    reuse = mode in ("reuse", "check-reuse")
    fields = set(VIEW_FIELDS + (REUSE_FIELDS if reuse else ()))
    for view in views:
        if (not isinstance(view, dict) or set(view) != fields
                or any(type(x) is not int or x < 0 for x in view.values())
                or view["verified_rlibs"] != (view["mapped_rlibs"] if verify else 0)
                or not 0 < view["mapped_rlibs"] <= view["section_bytes"] < view["archive_bytes"]):
            raise ValueError("missing or inconsistent rlib measurements")
        if reuse and (view["view_hits"] + view["view_misses"] != view["mapped_rlibs"]
                      or not view["view_misses"] or view["view_hit_bytes"] >= view["archive_bytes"]
                      or bool(view["view_hits"]) != bool(view["view_hit_bytes"])):
            raise ValueError("inconsistent mapping reuse measurements")


def check_bitcode(row, count):
    fields = ("checkpoint_steps", "object_batches", "bitcode_inputs")
    if any(len(row.get(field, [])) != count for field in fields):
        raise ValueError("incomplete bitcode measurements")
    for step, batch, sample in zip(*(row[field] for field in fields)):
        if sample is None and batch is None and not step and row.get("scenario") == "open":
            continue
        if (not isinstance(sample, dict) or set(sample) != {"borrowed_bitcode"}
                or type(sample["borrowed_bitcode"]) is not int
                or not 0 <= sample["borrowed_bitcode"] <= (4096 if step else 0)):
            raise ValueError("invalid bitcode measurement, build the experiment with --bitcode")


def check_recycled_inputs(row):
    # Skipping a failed checkpoint would unfairly reduce the measured
    # cost. A successful restoration or an ordinary save is acceptable.
    for step, batch, sample in zip(row["checkpoint_steps"], row["object_batches"],
                                   row["recycle_inputs"], strict=True):
        if (sample["recycle_discard"] or step and any(sample.values())
                or sample["recycled_objects"] > (batch or {}).get("batched_cgus", 0)):
            raise ValueError("invalid or incomplete checkpoint during input recycling")
    if "unify_objects" in row:
        for batch, sample, links in zip(row["object_batches"], row["recycle_inputs"],
                                        row["unify_objects"], strict=True):
            # These are physical operations. The current linker run can
            # still compare both files. A later run checks for the same ID.
            batch = batch or {}
            if (links["unify_checked"] > batch.get("equal_aliases", 0)
                    or links["unify_checked"] and not sample["recycle_claimed"]
                    or links["unify_objects"] + sample["recycled_objects"] > batch.get("batched_cgus", 0)):
                raise ValueError("unverified detached checkpoint link")


def object_counters(output):
    row = measurement(output, "batched_cgus", "batch_cgu_us")
    if row and row["batched_cgus"] == 0:
        raise ValueError("invalid batched object counts")
    scratch = measurement(output, "scratch_objects")
    if scratch:
        if not row or scratch["scratch_objects"] != row["batched_cgus"]:
            raise ValueError("inconsistent temporary object counts")
        row.update(scratch)
    kept = measurement(output, "retained_objects", "new_aliases", "equal_aliases")
    if kept:
        if not row or scratch or not valid_aliases({**row, **kept}):
            raise ValueError("inconsistent retained object counts")
        row.update(kept)
    return row


def valid_aliases(batch):
    counts = [batch.get(k) for k in ("retained_objects", "new_aliases", "equal_aliases", "batched_cgus")]
    if any(type(x) is not int or x < 0 for x in counts):
        return False
    retained, new, equal, total = counts
    return total > 0 and new + equal <= retained <= min(total, 512)


def check_slots(batches, histories):
    if len(batches) != len(histories):
        raise ValueError("slot counts need a link history for each compiler")
    for batch, history in zip(batches, histories):
        # A failed reservation or a full rebuild can have no slots.
        retained = (batch or {}).get("retained_objects", 0)
        if retained and (not history or retained + history["renamed"] + history.get("refreshed", 0)
                         > history["compared"]):
            raise ValueError("retained linker inputs missing from the journal")


CHECKPOINT_INTERVALS = (1, 3, 6, 12)


def checkpoint_interval(options):
    if "SKYFORGE_CHECKPOINT_INTERVAL" not in options:
        return 3
    interval = options["SKYFORGE_CHECKPOINT_INTERVAL"]
    if options.get("SKYFORGE_GRAPH_WRITES") != "checkpoint" or interval not in tuple(map(str, CHECKPOINT_INTERVALS)):
        raise ValueError("invalid checkpoint interval")
    return int(interval)


def checkpoint_step(output, period=3):
    item = measurement(output, "checkpoint_step")
    if not item or period not in CHECKPOINT_INTERVALS or not 0 <= item["checkpoint_step"] < period:
        raise ValueError("missing or invalid checkpoint step")
    return item["checkpoint_step"]


DELTA_FIELDS = ("delta_claimed", "delta_views", "delta_matched_bytes", "delta_changed_bytes", "delta_fallback")
DELTA_MODES = ("stream", "window", "verify")


def delta_counters(output):
    delta = measurement(output, *DELTA_FIELDS)
    encoded = graph_counters(output)
    if delta is None and encoded is None:
        return None
    return {**(delta or {}), **(encoded or {})}


def check_deltas(samples, steps, mode):
    if mode not in DELTA_MODES or not isinstance(samples, list) or len(steps) != len(samples):
        raise ValueError("invalid delta samples")
    for sample, step in zip(samples, steps):
        if step:
            if sample is not None:
                raise ValueError("delta counters on a deferred step")
            continue
        if (not isinstance(sample, dict) or not set(DELTA_FIELDS).issubset(sample)
                or any(type(v) is not int or v < 0 for v in sample.values())):
            raise ValueError("missing delta measurements")
        claimed, views, same, changed, fallback = (sample[k] for k in DELTA_FIELDS)
        if not claimed:
            if sample.keys() != set(DELTA_FIELDS) or (views, same, changed, fallback) != (0, 0, 0, 1):
                raise ValueError("invalid scratch rejection")
            continue
        fields = ("graph_bytes", "graph_written", "graph_verified")
        if sample.keys() != set(DELTA_FIELDS + fields):
            raise ValueError("missing delta encoder counts")
        size, written, verified = (sample[k] for k in fields)
        if (claimed != 1 or fallback > 1 or verified != int(mode == "verify")
                or size == 0 or changed > written or written + same > size
                or views > 0 and mode == "stream" or not views and (same or changed)
                or mode == "stream" and fallback
                or mode != "stream" and not fallback and (same + changed != size or written != changed)):
            raise ValueError("inconsistent delta measurements")


def graph_counters(output):
    row = measurement(output, "graph_bytes", "graph_written", "graph_verified")
    if row and (not row["graph_bytes"] or row["graph_written"] > row["graph_bytes"]
                or row["graph_verified"] not in (0, 1)):
        raise ValueError("invalid graph encoder counts")
    return row


def workspace_space(trees, modes, project):
    # One copy of the active graph and query cache per concurrent build.
    # Link outputs, temporary objects and other programs need additional space.
    volumes = {}
    for mode in modes:
        amounts = {}
        pattern = "skyforge-session*/*/release" if mode == "session" else "release"
        for tree in trees:
            root = tree / "target" / ALL_TARGETS[mode]
            profiles = [p for p in root.glob(pattern) if p.is_dir()]
            if not profiles:
                raise RuntimeError(f"prime {mode} in {tree} before timing")
            volume = root.stat().st_dev
            volumes.setdefault(volume, root)
            if project == "cargo":
                for profile in profiles:
                    for folder in (profile / "incremental").glob("cargo-*/s-*"):
                        if folder.name.endswith("-working") or not folder.is_dir():
                            continue
                        for name in ("dep-graph.bin", "query-cache.bin"):
                            path = folder / name
                            if path.is_file():
                                amounts[volume] = amounts.get(volume, 0) + path.stat().st_size
        for volume, size in amounts.items():
            free = shutil.disk_usage(volumes[volume]).free
            if free < 2 * size:
                print(f"Warning: {free / 2**30:.2f} GiB free for {mode}. "
                      f"The previous incremental graphs and queries alone total {size / 2**30:.2f} GiB. "
                      "A full disk can leave incomplete rustc caches.", file=sys.stderr, flush=True)
    return list(volumes.values())


def run(args):
    env = environment(args.root, args.host_opt_level, args.codegen_units, args.lto_off)
    info, project, original, trees = load(args.root, env)
    trees = trees[:args.count]
    if (len(trees) != args.count or not 1 <= args.count <= 32 or args.rounds < 1 or args.first_edit < 1
            or args.first_edit + args.rounds > 65535 or len(set(args.modes)) != len(args.modes)):
        raise ValueError("invalid worktree, round, edit or mode selection")
    if args.edit_pattern != "single" and info["project"] != "cargo":
        raise ValueError("the rotating edits require the pinned Cargo fixture")
    if args.linux_cgroup and (sys.platform != "linux" or not shutil.which("systemd-run")):
        raise ValueError("--linux-cgroup requires Linux and systemd-run")
    if args.timeline and not args.cpu_profile:
        raise ValueError("--timeline requires --cpu-profile")
    if args.disk_profile and not args.timeline:
        raise ValueError("--disk-profile requires --timeline")
    if args.cpu_profile:
        if sys.platform != "win32":
            raise ValueError("CPU attribution requires Windows")
        import psutil
    options = {}
    if args.diagnose and "session" in args.modes:
        options.update(SKYFORGE_TRACE="1", SKYFORGE_TIME_PASSES="1")
    elif args.diagnose and info["project"] != "cargo":
        raise ValueError("object identity probes require the Cargo fixture")
    if args.self_profile:
        if not args.diagnose or "session" not in args.modes:
            raise ValueError("--self-profile requires --diagnose and session mode")
        # The pass reporter samples RSS for scopes as small as an individual
        # AST owner. That reporting cost is visible inside the profile.
        if args.self_profile != "both":
            options.pop("SKYFORGE_TIME_PASSES")
        options["SKYFORGE_SELF_PROFILE"] = "target/skyforge-profile"
    for key in ("jobs", "link_jobs", "frontend_jobs", "backend_jobs", "lld_jobs"):
        value = getattr(args, key)
        if value is not None:
            if not 1 <= value <= 255:
                raise ValueError("invalid compiler job count")
            options["SKYFORGE_" + key.upper()] = str(value)
    if args.lld_jobs:
        options["SKYFORGE_RUST_LLD"] = "1"
    if args.mold:
        if sys.platform != "linux" or args.lld_jobs or not shutil.which("ld.mold"):
            raise ValueError("--mold needs Linux, ld.mold on PATH and no --lld-jobs")
        options["SKYFORGE_MOLD"] = "1"
    if args.incremental_link:
        if os.name != "nt" or args.lld_jobs:
            raise ValueError("incremental links require native Windows MSVC")
        options["SKYFORGE_MSVC_INCREMENTAL"] = "force"
    if args.batch_validation is not None:
        options["SKYFORGE_BATCH_VALIDATION"] = str(args.batch_validation)
    if args.fresh_units:
        options["SKYFORGE_FRESH_UNITS"] = "1"
    if args.stream_driver:
        options["SKYFORGE_STREAM_DRIVER"] = "1"
    if args.batch_driver:
        if not args.stream_driver or args.batch_validation == 0 or os.name != "nt":
            raise ValueError("--batch-driver needs --stream-driver and validation batching on Windows")
        options["SKYFORGE_BATCH_DRIVER"] = "1"
    options.update(experiment(args))
    if args.phase_profile:
        options["SKYFORGE_PHASE_PROFILE"] = "1"
    if args.input_io or args.input_waits:
        if not args.phase_profile or args.object_batch in (None, "control"):
            raise ValueError("--input-io requires --phase-profile and active --object-batch")
        options["SKYFORGE_INPUT_IO"] = "detail" if args.input_waits else "1"
    if args.release_graph:
        options["SKYFORGE_RELEASE_GRAPH"] = "early"
    if args.compact_resolver:
        options["SKYFORGE_COMPACT_RESOLVER"] = "1"
    if args.trait_candidates:
        options["SKYFORGE_TRAIT_CANDIDATES"] = args.trait_candidates
    if args.owner_hash:
        options["SKYFORGE_OWNER_HASH"] = args.owner_hash
    if args.expansion:
        options["SKYFORGE_EXPANSION"] = args.expansion
    if args.parser:
        options["SKYFORGE_PARSER"] = args.parser
    for feature in TABLE_FIELDS:
        if requested := getattr(args, feature, None):
            options["SKYFORGE_" + feature.upper()] = requested
    if args.metadata_view:
        options["SKYFORGE_METADATA_VIEW"] = args.metadata_view
    if getattr(args, "graph_read", None):
        options["SKYFORGE_GRAPH_READ"] = args.graph_read
    if getattr(args, "query_view", None):
        options["SKYFORGE_QUERY_VIEW"] = args.query_view
    if args.phase_limit:
        options["SKYFORGE_PHASE_LIMIT"] = args.phase_limit
    if options and "session" not in args.modes and (
            set(options) - {"SKYFORGE_JOBS", "SKYFORGE_LINK_JOBS"}
            or not set(args.modes).intersection(("cli", "share", "prepared"))):
        raise ValueError("session options need session mode")
    data = dict(project=info["project"], revision=project.revision, lock_sha256=info["lock_sha256"],
                modes=args.modes, agents=args.count, rounds=args.rounds, first_edit=args.first_edit,
                edit_pattern=args.edit_pattern, copies=info.get("copies", False),
                session_options=options, diagnostics=args.diagnose, host_opt_level=args.host_opt_level,
                timeline=args.timeline, disk_profile=args.disk_profile, linux_cgroup=args.linux_cgroup,
                codegen_units=args.codegen_units, lto_off=args.lto_off,
                profile="incremental", command=command(project), cpu_profile=args.cpu_profile,
                logical_cpus=os.cpu_count(), platform=platform.platform(), python=platform.python_version(),
                git=benchmark.output(env, "git", "--version"),
                cargo=benchmark.output(env, "cargo", "-Vv"), rustc=benchmark.output(env, "rustc", "-vV"))
    if args.cpu_profile:
        data.update(psutil=psutil.__version__, memory_bytes=psutil.virtual_memory().total)
    if {"cli", "share"}.intersection(args.modes):
        data["cli"] = identity(env, args.cli.resolve())
    if "prepared" in args.modes:
        data["prepared"] = identity(env, PREPARED, True)
    if "sccache" in args.modes:
        data["sccache"] = benchmark.output(env, "sccache", "--version")
    if args.mold:
        data["mold"] = benchmark.output(env, "ld.mold", "--version")
    if "session" in args.modes:
        start = launcher(options)
        broker = start.with_name("cargo-skyforge" + start.suffix)
        data["binaries"] = {p.name: sha(start.with_name(p.name)) for p in (start, DRIVER, CARGO, broker)}
    volumes = workspace_space(trees, args.modes, info["project"])
    oss.emit(**data)
    arms = {}
    results = {}
    stages = []

    def sample(mode, scenario, trial):
        number = args.first_edit + trial
        if scenario != "unchanged":
            if stages:
                for stage in stages:
                    stage(trial)
            else:
                for i, tree in enumerate(trees):
                    edit(tree, project, original, f"{number:04x}{i:02x}")
        full = scenario == "unchanged" and trial == args.rounds
        request = dict(scenario=scenario, trial=trial, edit=number, full=full)
        free = min(shutil.disk_usage(path).free for path in volumes)
        proc = arms[mode]
        proc.stdin.write(json.dumps(request) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError(f"{mode} exited without a result ({proc.wait()})")
        row = json.loads(line)
        if stages and scenario == "edit":
            row["edited_sites"] = [rotating.SITES[rotating.site(i, trial)] for i in range(len(trees))]
            if args.edit_pattern == "mixed":
                row["module_tree"] = rotating.module_tree(len(trees), trial)
        row["min_volume_free_bytes_before"] = free
        if "tests_sha256" in row and results.setdefault(full, row["tests_sha256"]) != row["tests_sha256"]:
            raise RuntimeError("different successful tests across modes or trials")
        print(f"{args.count} {mode} {scenario} {trial} {row['wall_us'] / 1e6:.3f}s",
              file=sys.stderr, flush=True)
        oss.emit(**row)

    with ExitStack() as scope:
        if args.edit_pattern != "single":
            for index, tree in enumerate(trees):
                stages.append(scope.enter_context(rotating.rotation(
                    args.root / "base", tree, project, original, index, args.first_edit,
                    args.edit_pattern, len(trees))))
        for mode in args.modes:
            cfg = dict(project=info["project"], root=str(args.root), mode=mode, cli=str(args.cli.resolve()),
                       trees=list(map(str, trees)), cpu_profile=args.cpu_profile,
                       diagnose=args.diagnose, timeline=args.timeline, linux_cgroup=args.linux_cgroup,
                       disk_profile=args.disk_profile, options=options)
            arms[mode] = scope.enter_context(compare.arm(env, cfg, __file__))
            sample(mode, "open", 0)
        for trial in range(1, args.rounds + 1):
            shift = (trial - 1) % len(args.modes)
            for mode in args.modes[shift:] + args.modes[:shift]:
                sample(mode, "edit", trial)
                sample(mode, "unchanged", trial)


def wave_metrics(row):
    """Use the same per-wave units and process groups in JSON and HTML."""
    if "memory_window_us" in row:
        window = row["memory_window_us"]
        if type(window) is not int or window <= 0:
            raise ValueError("invalid memory sampling interval")
        for label in ("private", "ws", "private_ws"):
            if label == "private_ws" and "sampled_peak_private_ws_bytes" not in row:
                continue
            peak = row.get(f"sampled_peak_{label}_bytes")
            area = row.get(f"{label}_byte_seconds")
            # Duration is truncated to microseconds, area to byte-seconds.
            if (type(peak) is not int or type(area) is not int
                    or not 0 <= area * 1_000_000 <= peak * (window + 1)):
                raise ValueError("memory integral exceeds the observed peak")
        if row.get("private_ws_byte_seconds", 0) > row["ws_byte_seconds"]:
            raise ValueError("private resident integral exceeds total resident memory")
    stats = {}
    if any("disk" in point for point in row.get("timeline", [])):
        import disk_profile
        stats.update(disk_profile.peaks(row["timeline"]))
    for label, name, divisor in (
            ("wall_s", "wall_us", 1e6), ("cpu_s", "tree_cpu_us", 1e6),
            ("cgroup_peak_gib", "cgroup_peak_bytes", 2**30),
            ("user_cpu_s", "user_cpu_us", 1e6), ("kernel_cpu_s", "kernel_cpu_us", 1e6),
            ("peak_private_gib", "sampled_peak_private_bytes", 2**30),
            ("peak_working_set_gib", "sampled_peak_ws_bytes", 2**30),
            ("peak_private_ws_gib", "sampled_peak_private_ws_bytes", 2**30),
            ("memory_window_s", "memory_window_us", 1e6),
            ("private_gib_seconds", "private_byte_seconds", 2**30),
            ("working_set_gib_seconds", "ws_byte_seconds", 2**30),
            ("private_ws_gib_seconds", "private_ws_byte_seconds", 2**30),
            ("retained_private_ws_mib", "retained_private_ws_bytes", 2**20),
            ("sample_gap_ms", "max_sample_gap_us", 1000),
            ("retained_private_mib", "retained_private_bytes", 2**20),
            ("read_mib", "read_bytes", 2**20), ("write_mib", "write_bytes", 2**20)):
        if name in row:
            stats[label] = row[name] / divisor
    if "observed_cpu_us" in row:
        for component, names in (("compiler", ()), ("cargo", ("cargo", "skyforge-cargo")),
                                 ("linker", ("link", "link/child", "lld-link", "rust-lld"))):
            stats[component + "_cpu_s"] = sum(
                v for k, v in row["observed_cpu_us"].items()
                if (k in names if names else k.startswith("rustc/"))) / 1e6
    return stats


def check_compiler_observations(row, count):
    # This applies to Cargo's single large library test target only.
    # Windows may launch the compiler with a response file. Count the
    # real compilation, excluding rustc probes and Cargo's dummy crate.
    procs = row.get("observed_processes", {})
    cpu = row.get("observed_cpu_us", {})
    compilers = ("rustc/cargo", "rustc/@file")
    linkers = ("link", "lld-link", "rust-lld")
    # Some opening commands also link compiler probes.
    links = sum(procs.get(k, 0) for k in linkers)
    # LINK may run a second LINK inside the first when an incremental
    # update falls back to a full link. Its CPU belongs in the total.
    if procs.get("link/child", 0) and (not procs.get("link") or "link/child" not in cpu):
        raise ValueError("incomplete nested linker attribution")
    if (sum(procs.get(k, 0) for k in compilers) != count or links < count
            or (links != count and row["scenario"] == "edit")
            or sum(cpu.get(k, 0) for k in compilers) <= 0
            or sum(cpu.get(k, 0) for k in linkers) <= 0):
        raise ValueError(f"incomplete compiler or linker CPU attribution for {count} worktrees")


def group_counters(out):
    layout = measurement(out, "group_inputs", "group_count", "plan_reused", "plan_bytes")
    changes = measurement(out, "added_inputs", "removed_inputs", "focused_module")
    colocated = measurement(out, "colocated_inputs")
    if colocated:
        if changes is None:
            raise ValueError("colocation without module changes")
        changes.update(colocated)
    if changes:
        if layout is None:
            raise ValueError("changes without a codegen layout")
        layout.update(changes)
    if layout:
        layout.update(measurement(out, "lto_optimize", "lto_copy") or {})
        for field in ("layout_shared", "layout_published"):
            layout.update(measurement(out, field) or {})
    return layout


def check_layouts(layouts, count, mode):
    if len(layouts) != count or mode not in GROUP_LAYOUTS:
        raise ValueError("incomplete grouping counters")
    for sample in layouts:
        if sample is None:
            continue  # Outside the experimental driver's eligibility rules.
        inputs, groups = sample["group_inputs"], sample["group_count"]
        named = mode in NAMED_LAYOUTS
        expected = 12 + 2 * (inputs + groups) + (25 * inputs if named else 0)
        if (not 2 <= groups < inputs <= 8192 or sample["plan_reused"] not in (0, 1)
                or (sample["plan_reused"] and mode == "record")
                or sample["plan_bytes"] not in (0, expected)):
            raise ValueError("inconsistent grouping counters")
        fields = ("added_inputs", "removed_inputs", "focused_module")
        if any((field in sample) != named for field in fields):
            raise ValueError("incomplete layout changes")
        if "lto_optimize" in sample or "lto_copy" in sample:
            optimized, copied = sample.get("lto_optimize", -1), sample.get("lto_copy", -1)
            if mode not in FEEDBACK_LAYOUTS or min(optimized, copied) < 0 or optimized + copied != groups:
                raise ValueError("inconsistent LLVM decisions")
        for field in ("layout_shared", "layout_published"):
            if field in sample and (mode != "pool" or sample[field] != 1 or (
                    field == "layout_shared" and not sample["plan_reused"])):
                raise ValueError("invalid shared layout counter")
        if named:
            added, removed, focused = (sample[field] for field in fields)
            colocated = sample.get("colocated_inputs", 0)
            if (min(added, removed) < 0 or added + removed > 16 or focused not in (0, 1)
                    or not groups < inputs - added + removed <= 8192
                    or (focused and (mode not in ("focus", *FEEDBACK_LAYOUTS) or added or removed))
                    or not 0 <= colocated <= added or (colocated and mode not in ("caller", *FEEDBACK_LAYOUTS))
                    or ((added or removed or focused) and not sample["plan_reused"])):
                raise ValueError("inconsistent layout changes")


def check_link_inputs(inputs, layouts):
    if (len(inputs) != len(layouts) or any(
            entry is not None and (not layout or not 0 <= entry["anchors"] <= entry["planned"] <= layout["group_count"])
            for entry, layout in zip(inputs, layouts))):
        raise ValueError("invalid temporary object counts")


def check_digest_inputs(inputs, count):
    if (len(inputs) != count or any(
            part is not None and (set(part) != {"digested", "generated"}
                                  or any(type(n) is not int or n < 0 for n in part.values())
                                  or not sum(part.values()))
            for part in inputs)):
        raise ValueError("invalid digest staging counts")


def input_history(output):
    names = measurement(output, "compared", "matching", "renamed")
    refreshed = measurement(output, "refreshed")
    overlap = measurement(output, "refreshed_matches")
    if bool(names) != bool(refreshed) or (overlap and not refreshed):
        raise ValueError("incomplete link input comparison")
    return {**names, **refreshed, **(overlap or {})} if names else None


def check_history(inputs, count):
    if len(inputs) != count:
        raise ValueError("missing link histories")
    for part in inputs:
        if part is None:
            continue
        # Early records predate private copies for modified paths.
        if (not isinstance(part, dict)
                or set(part) - {"refreshed", "refreshed_matches"} != {"compared", "matching", "renamed"}
                or any(type(n) is not int or n < 0 for n in part.values())
                or not part["compared"]
                or part.get("refreshed_matches", 0) > min(part["matching"], part.get("refreshed", 0))
                or part["matching"] + part["renamed"] + part.get("refreshed", 0)
                - part.get("refreshed_matches", 0) > part["compared"]):
            raise ValueError("invalid input comparison counters")


def summaries(path):
    with path.open(encoding="utf-8-sig") as stream:
        info, *rows = map(json.loads, stream)
    count = info["agents"]
    pattern = info.get("edit_pattern", "single")
    if (info["rounds"] < 1 or not 1 <= count <= 32 or not info["modes"]
            or pattern not in rotating.PATTERNS
            or (pattern != "single" and info["project"] != "cargo")
            or len(set(info["modes"])) != len(info["modes"])
            or not set(info["modes"]).issubset(ALL_TARGETS)
            or info["command"] != command(oss.PROJECTS[info["project"]])):
        raise ValueError(f"invalid comparison header in {path}")
    expected = {(mode, trial, case) for mode in info["modes"]
                for trial in range(info["rounds"] + 1)
                for case in (("edit", "unchanged") if trial else ("open",))}
    period = checkpoint_interval(info.get("session_options", {}))
    tests, oracles = set(), set()
    for row in rows:
        key = row["mode"], row["trial"], row["scenario"]
        if info.get("linux_cgroup") and (not row.get("cgroup_peak_bytes") or any(
                type(row.get(k)) is not int or row[k] < 0 for k in
                ("tree_cpu_us", "user_cpu_us", "kernel_cpu_us", "cgroup_peak_bytes"))):
            raise ValueError(f"invalid Linux scope counters: {key}")
        edited = row["scenario"] != "unchanged"
        if (key not in expected or any(len(row[k]) != count for k in (
                "durations_us", "start_offsets_us", "events_us", "image_bytes"))
                or min(row["durations_us"]) <= 0 or min(row["image_bytes"]) <= 0
                or any(offset < 0 or offset + elapsed > row["wall_us"]
                       for offset, elapsed in zip(row["start_offsets_us"], row["durations_us"]))
                or any(("compile" in events) != edited or "executable" not in events
                       or set(events).intersection(("run", "result", "harness"))
                       for events in row["events_us"])
                or row["edit"] != info["first_edit"] + row["trial"]
                or row["full"] != (key[1:] == (info["rounds"], "unchanged"))):
            raise ValueError(f"unexpected record in {path}: {key}")
        expected.remove(key)
        if pattern != "single" and row["scenario"] == "edit":
            sites = [rotating.SITES[rotating.site(i, row["trial"])] for i in range(count)]
            if row.get("edited_sites") != sites:
                raise ValueError(f"incorrect edit sequence in {path}: {key}")
        elif "edited_sites" in row:
            raise ValueError(f"unexpected edit sequence in {path}: {key}")
        if pattern == "mixed" and row["scenario"] == "edit":
            if row.get("module_tree") != rotating.module_tree(count, row["trial"]):
                raise ValueError(f"incorrect module worktree in {path}: {key}")
        elif "module_tree" in row:
            raise ValueError(f"unexpected module worktree in {path}: {key}")
        if info.get("cpu_profile") and info["project"] == "cargo" and edited:
            check_compiler_observations(row, count)
        if info.get("disk_profile"):
            import disk_profile
            disk_profile.peaks(row.get("timeline"))
        if row["mode"] == "session" and (len(row.get("session", [])) != count or (
                row["trial"] and not all(s["graph_hit"] for s in row["session"]))):
            raise ValueError(f"missing session or graph hit in {path}: {key}")
        if row["mode"] == "session" and info.get("session_options", {}).get("SKYFORGE_BATCH_DRIVER"):
            if (not info["session_options"].get("SKYFORGE_STREAM_DRIVER")
                    or any(s.get("driver_guard") not in (0, 1) or s["driver_guard"] > s["graph_hit"]
                           or s["validator"] + s["validated_peer"] > 1 for s in row["session"])):
                raise ValueError(f"inconsistent driver validation in {path}: {key}")
        if edited and row["mode"] == "session" and "SKYFORGE_CGU_ISOLATION" in info.get("session_options", {}):
            isolation = info["session_options"]["SKYFORGE_CGU_ISOLATION"]
            choices = row.get("isolations", [])
            if (len(choices) != count or isolation not in ("one", "control")
                    or any(c is not None and (isolation == "control" or c.get("isolated_cgu") != 1
                           or c.get("retained_cgu") not in (0, 1) or c.get("inline_copies", -1) < 0)
                           for c in choices)):
                raise ValueError(f"invalid placement counters in {path}: {key}")
        if edited and row["mode"] == "session" and "SKYFORGE_CGU_GROUPS" in info.get("session_options", {}):
            check_layouts(row.get("layouts", []), count, info["session_options"]["SKYFORGE_CGU_GROUPS"])
            if "link_inputs" in row:
                check_link_inputs(row["link_inputs"], row["layouts"])
        should_record = (edited and row["mode"] == "session"
                         and info.get("session_options", {}).get("SKYFORGE_GRAPH_WRITES") == "checkpoint")
        steps = row.get("checkpoint_steps", [])
        if (should_record != ("checkpoint_steps" in row) or (should_record and len(steps) != count)
                or any(type(s) is not int or not 0 <= s < period for s in steps)):
            raise ValueError(f"unexpected checkpoint data in {path}: {key}")
        delta = info.get("session_options", {}).get("SKYFORGE_GRAPH_DELTA")
        if (should_record and delta is not None) != ("graph_deltas" in row):
            raise ValueError(f"unexpected graph delta data in {path}: {key}")
        if should_record and delta is not None:
            check_deltas(row["graph_deltas"], steps, delta)
        digest = (edited and row["mode"] == "session"
                  and info.get("session_options", {}).get("SKYFORGE_OBJECT_STAGE") == "digest")
        if digest != ("digest_inputs" in row):
            raise ValueError(f"unexpected digest data in {path}: {key}")
        if digest:
            check_digest_inputs(row["digest_inputs"], count)
            if any(step and not part for step, part in zip(steps, row["digest_inputs"])):
                raise ValueError(f"deferred checkpoint without protected inputs in {path}: {key}")
        history = (edited and row["mode"] == "session"
                   and info.get("session_options", {}).get("SKYFORGE_OBJECT_STAGE") == "journal")
        if history != ("input_history" in row):
            raise ValueError(f"unexpected input history in {path}: {key}")
        if history:
            check_history(row["input_history"], count)
            if any(step and not part for step, part in zip(steps, row["input_history"])):
                raise ValueError(f"deferred checkpoint without link history in {path}: {key}")
        profiled = (edited and row["mode"] == "session"
                    and "SKYFORGE_PHASE_PROFILE" in info.get("session_options", {}))
        if profiled != ("compiler_phases" in row):
            raise ValueError(f"unexpected compiler phase data in {path}: {key}")
        if profiled:
            import phase_costs
            phase_costs.check(row["compiler_phases"], count)
        if "backend_tasks" in row:
            if not profiled or "object_batches" not in row:
                raise ValueError(f"unexpected backend task data in {path}: {key}")
            phase_costs.check_tasks(row)
        scratch = (edited and row["mode"] == "session"
                   and info.get("session_options", {}).get("SKYFORGE_BATCH_CGU") == "scratch")
        batches = row.get("object_batches", [])
        if (scratch and len(batches) != count) or any(
                scratch != bool(b and "scratch_objects" in b)
                or (scratch and (type(b["scratch_objects"]) is not int
                                 or not 0 < b["scratch_objects"] == b.get("batched_cgus")))
                for b in batches):
            raise ValueError(f"unexpected temporary object counts in {path}: {key}")
        retain = (edited and row["mode"] == "session"
                  and info.get("session_options", {}).get("SKYFORGE_BATCH_CGU") in ("retain", "slots"))
        if retain and len(batches) != count:
            raise ValueError(f"missing retained object samples in {path}: {key}")
        for batch in batches:
            b = batch or {}
            if retain:
                if batch is None and row["scenario"] == "open":
                    continue  # Changing compiler options may rebuild every unit.
                if not valid_aliases(b):
                    raise ValueError(f"invalid retained object counts in {path}: {key}")
            elif any(k in b for k in ("new_aliases", "retained_objects", "equal_aliases")):
                raise ValueError(f"unexpected retained object counts in {path}: {key}")
        if retain and info["session_options"]["SKYFORGE_BATCH_CGU"] == "slots":
            if not history:
                raise ValueError(f"expected journal staging for linker slots in {path}: {key}")
            check_slots(batches, row["input_history"])
        borrow = (edited and row["mode"] == "session"
                  and info.get("session_options", {}).get("SKYFORGE_BORROW_BITCODE") == "1")
        if borrow != ("bitcode_inputs" in row):
            raise ValueError(f"unexpected bitcode measurements in {path}: {key}")
        if borrow:
            check_bitcode(row, count)
        view_mode = info.get("session_options", {}).get("SKYFORGE_METADATA_VIEW")
        early = (edited and row["mode"] == "session"
                 and info.get("session_options", {}).get("SKYFORGE_RELEASE_GRAPH") == "early")
        if (early != ("early_graphs" in row)
                or early and (type(row["early_graphs"]) is not int or row["early_graphs"] != count)):
            raise ValueError(f"unexpected graph lifetime in {path}: {key}")
        compact = (edited and row["mode"] == "session"
                   and info.get("session_options", {}).get("SKYFORGE_COMPACT_RESOLVER") == "1")
        if compact != ("resolver_slots" in row):
            raise ValueError(f"unexpected AST index measurements in {path}: {key}")
        if compact:
            check_resolvers(row["resolver_slots"], count)
        candidate_mode = info.get("session_options", {}).get("SKYFORGE_TRAIT_CANDIDATES")
        candidates = edited and row["mode"] == "session" and candidate_mode is not None
        if candidates != ("trait_candidates" in row):
            raise ValueError(f"unexpected trait candidate measurements in {path}: {key}")
        if candidates:
            check_candidates(row["trait_candidates"], count, candidate_mode)
        owner_mode = info.get("session_options", {}).get("SKYFORGE_OWNER_HASH")
        owners = edited and row["mode"] == "session" and owner_mode is not None
        if owners != ("owner_hashes" in row):
            raise ValueError(f"unexpected HIR owner measurements in {path}: {key}")
        if owners:
            check_owners(row["owner_hashes"], count, owner_mode)
        expansion = info.get("session_options", {}).get("SKYFORGE_EXPANSION")
        expanded = edited and row["mode"] == "session" and expansion is not None
        if expanded != ("expansions" in row):
            raise ValueError(f"unexpected macro expansion measurements in {path}: {key}")
        if expanded:
            check_expansion(row["expansions"], count, expansion)
        parser = info.get("session_options", {}).get("SKYFORGE_PARSER")
        parsed = edited and row["mode"] == "session" and parser is not None
        if parsed != ("parser_cursors" in row):
            raise ValueError(f"unexpected parser measurements in {path}: {key}")
        if parsed:
            check_parser(row["parser_cursors"], count, parser)
        if (parsed and parser in LAZY_MODES) != ("lazy_cursors" in row):
            raise ValueError(f"unexpected deferred snapshots in {path}: {key}")
        if "lazy_cursors" in row:
            check_lazy(row["lazy_cursors"], count, parser)
        for feature in TABLE_FIELDS:
            setting = info.get("session_options", {}).get("SKYFORGE_" + feature.upper())
            required = edited and row["mode"] == "session" and setting is not None
            if required != (feature in row):
                raise ValueError(f"unexpected {feature} measurements in {path}: {key}")
            if required:
                check_tables(feature, row[feature], count, setting)
        if "unify_objects" in row and "recycle_inputs" not in row:
            raise ValueError("detached object links require checkpoint rotation")
        if "recycle_inputs" in row:
            if not borrow:
                raise ValueError("recycling requires guarded bitcode inputs")
            check_recycled_inputs(row)
        inputs = edited and row["mode"] == "session" and "SKYFORGE_INPUT_IO" in info.get("session_options", {})
        detailed = inputs and info["session_options"]["SKYFORGE_INPUT_IO"] == "detail"
        if inputs != ("input_costs" in row) or detailed != ("input_waits" in row):
            raise ValueError(f"unexpected object I/O measurements in {path}: {key}")
        if inputs:
            import input_costs
            if "compiler_phases" not in row or "object_batches" not in row:
                raise ValueError(f"object I/O requires batch and phase measurements in {path}: {key}")
            input_costs.check(row, count)
            if detailed:
                input_costs.check_waits(row, count)
        views = edited and row["mode"] == "session" and view_mode is not None
        if views != ("metadata_views" in row):
            raise ValueError(f"unexpected metadata view data in {path}: {key}")
        if views:
            check_views(row["metadata_views"], count, view_mode)
        for option, (field, fields) in MAPPINGS.items():
            mapping = info.get("session_options", {}).get(option)
            reads = edited and row["mode"] == "session" and mapping is not None
            if reads != (field in row):
                raise ValueError(f"unexpected {field} in {path}: {key}")
            if reads:
                check_mapping(row[field], count, mapping, fields)
        limit = info.get("session_options", {}).get("SKYFORGE_PHASE_LIMIT")
        limited = edited and row["mode"] == "session" and limit is not None
        if limited != ("phase_limits" in row):
            raise ValueError(f"unexpected phase limits in {path}: {key}")
        if limited:
            check_limits(row["phase_limits"], row["durations_us"], limit)
        if row["full"]:
            if row["tests_passed"] < 2 or (info["project"] == "cargo"
                    and row["tests_passed"] != cargo_tests(info.get("platform", ""))):
                raise ValueError("missing final checks")
            tests.add((row["tests_passed"], row["tests_sha256"]))
        elif edited:
            if row["tests_passed"] != 1:
                raise ValueError("missing edit oracle")
            oracles.add(row["tests_sha256"])
    if expected or len(tests) != 1 or len(oracles) != 1:
        raise ValueError(f"incomplete comparison or inconsistent tests in {path}")
    for case in ("open", "edit", "unchanged"):
        for mode in info["modes"]:
            group = [r for r in rows if r["mode"] == mode and r["scenario"] == case]
            times = sorted(t for r in group for t in r["durations_us"])
            stats = {f"p{p}_s": times[math.ceil(len(times) * p / 100) - 1] / 1e6
                     for p in (50, 95, 99)}
            waves = [wave_metrics(r) for r in group]
            if any(m.keys() != waves[0].keys() or any(v < 0 or not math.isfinite(v) for v in m.values())
                   for m in waves):
                raise ValueError(f"inconsistent metrics in {path}")
            stats.update({k: median(m[k] for m in waves) for k in waves[0]})
            # A few slow waves can erase a gain in the median. Keep measured
            # totals separate from latency percentiles and memory high points.
            for key in ("wall_s", "cpu_s", "compiler_cpu_s", "cargo_cpu_s", "linker_cpu_s",
                        "memory_window_s", "private_gib_seconds", "working_set_gib_seconds",
                        "private_ws_gib_seconds"):
                if key in waves[0]:
                    stats["total_" + key] = sum(m[key] for m in waves)
            for key in ("wall_s", "peak_private_gib", "peak_working_set_gib", "peak_private_ws_gib", "sample_gap_ms"):
                if key in waves[0]:
                    stats["max_" + key] = max(m[key] for m in waves)
            # A mode has one Windows Job for its whole lifetime. Its
            # high-water mark includes entry and the unchanged commands.
            arm = [r for r in rows if r["mode"] == mode]
            if all("job_peak_commit_bytes" in r for r in arm):
                stats["arm_peak_commit_gib"] = max(r["job_peak_commit_bytes"] for r in arm) / 2**30
            if "session" in group[0]:
                stats["prepare_s"] = median(s["prepare_us"] for r in group for s in r["session"]) / 1e6
                if "metadata_views" in group[0]:
                    for field in group[0]["metadata_views"][0]:
                        stats[field] = sum(v[field] for r in group for v in r["metadata_views"])
                if info.get("session_options", {}).get("SKYFORGE_BATCH_CGU") in ("retain", "slots") and case != "unchanged":
                    for field in ("retained_objects", "new_aliases", "equal_aliases"):
                        stats[field] = sum(b[field] for r in group for b in r["object_batches"] if b)
                if "early_graphs" in group[0]:
                    stats["early_graphs"] = sum(r["early_graphs"] for r in group)
                if "bitcode_inputs" in group[0]:
                    stats["borrowed_bitcode"] = sum(v["borrowed_bitcode"]
                                                     for r in group for v in r["bitcode_inputs"] if v)
                if "resolver_slots" in group[0]:
                    for field in ("detached_slots", "indexed_slots"):
                        stats[field] = sum(s[field] for r in group for s in r["resolver_slots"])
                if "trait_candidates" in group[0]:
                    for field in TRAIT_FIELDS:
                        stats[field] = sum(s[field] for r in group for s in r["trait_candidates"])
                if "owner_hashes" in group[0]:
                    for field in OWNER_FIELDS:
                        stats[field] = sum(s[field] for r in group for s in r["owner_hashes"])
                if "expansions" in group[0]:
                    for field in EXPANSION_FIELDS:
                        stats[field] = sum(s[field] for r in group for s in r["expansions"])
                if "parser_cursors" in group[0]:
                    for field in PARSER_FIELDS:
                        stats[field] = sum(s[field] for r in group for s in r["parser_cursors"])
                if "lazy_cursors" in group[0]:
                    for field in LAZY_FIELDS:
                        stats[field] = sum(s[field] for r in group for s in r["lazy_cursors"])
                for feature, fields in TABLE_FIELDS.items():
                    if feature in group[0]:
                        for field in fields:
                            stats[field] = sum(s[field] for r in group for s in r[feature])
                if "input_costs" in group[0]:
                    import input_costs
                    for field in input_costs.FIELDS:
                        stats[field] = sum(s[field] for r in group for s in r["input_costs"])
                if "phase_limits" in group[0]:
                    limits = [sample for r in group for sample in r["phase_limits"]]
                    waits = [s["phase_wait_us"] for s in limits]
                    stats["phase_wait_s"] = median(waits) / 1e6
                    stats["phase_wait_max_s"] = max(waits) / 1e6
                    stats["phase_hold_s"] = median(s["phase_hold_us"] for s in limits) / 1e6
                if "isolations" in group[0]:
                    choices = [c for r in group for c in r["isolations"] if c]
                    stats["isolated_compiles"] = len(choices)
                    stats["retained_compiles"] = sum(c["retained_cgu"] for c in choices)
                if "layouts" in group[0]:
                    layouts = [c for r in group for c in r["layouts"] if c]
                    stats["plans_stored"] = sum(c["plan_bytes"] > 0 for c in layouts)
                    stats["plans_reused"] = sum(c["plan_reused"] for c in layouts)
                    if info["session_options"]["SKYFORGE_CGU_GROUPS"] in NAMED_LAYOUTS:
                        for field in ("added_inputs", "removed_inputs", "focused_module"):
                            stats[field] = sum(c[field] for c in layouts)
                        stats["colocated_inputs"] = sum(c.get("colocated_inputs", 0) for c in layouts)
                        if info["session_options"]["SKYFORGE_CGU_GROUPS"] == "pool":
                            for key in ("layout_shared", "layout_published"):
                                stats[key] = sum(c.get(key, 0) for c in layouts)
                        if layouts and all("lto_copy" in c for c in layouts):
                            for key in ("lto_optimize", "lto_copy"):
                                stats[key] = sum(c[key] for c in layouts)
                if "checkpoint_steps" in group[0]:
                    stats["deferred_saves"] = sum(step > 0 for r in group for step in r["checkpoint_steps"])
                if "digest_inputs" in group[0]:
                    inputs = [part for r in group for part in r["digest_inputs"] if part]
                    stats["digest_plans"] = len(inputs)
                    stats["digested_objects"] = sum(p["digested"] for p in inputs)
                    stats["fresh_objects"] = sum(p["generated"] for p in inputs)
                if "input_history" in group[0]:
                    inputs = [part for r in group for part in r["input_history"] if part]
                    stats["link_histories"] = len(inputs)
                    for k in ("compared", "matching", "renamed"):
                        stats[k + "_objects"] = sum(p[k] for p in inputs)
                    if inputs and all("refreshed" in p for p in inputs):
                        stats["refreshed_objects"] = sum(p["refreshed"] for p in inputs)
                if all("link_inputs" in r for r in group):
                    inputs = [p for r in group for p in r["link_inputs"] if p is not None]
                    stats["naming_plans"] = len(inputs)
                    stats["partial_renames"] = sum(p["anchors"] < p["planned"] for p in inputs)
                    stats["renamed_objects"] = sum(p["anchors"] for p in inputs)
                probes = [compiler_cpu(r) for r in group]
                if all(probes):
                    for start, end in zip(CPU_MARKS, CPU_MARKS[1:]):
                        stats[f"{start}_to_{end}_cpu_s"] = median(p[end] for p in probes) / 1e6
            if "sccache" in group[0]:
                for key in ("compile_requests", "requests_not_cacheable", "cache_hits"):
                    stats[key] = sum(r["sccache"][key] for r in group)
            yield dict(agents=count, scenario=case, mode=mode, trials=len(group), edit_pattern=pattern,
                       **{k: round(v, 4) for k, v in stats.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("prepare")
    setup.add_argument("project", choices=oss.PROJECTS)
    setup.add_argument("--root", type=Path, required=True)
    setup.add_argument("--worktrees-root", type=Path)
    setup.add_argument("--copies", action="store_true", help="prepare independent local clones")
    setup.add_argument("--count", type=int, default=10, choices=range(1, 33))
    warm = commands.add_parser("prime")
    warm.add_argument("--root", type=Path, required=True)
    warm.add_argument("--cli", type=Path, default=CLI)
    warm.add_argument("--prepared-session", action="store_true")
    warm.add_argument("--modes", nargs="+", choices=ALL_TARGETS, default=list(TARGETS))
    warm.add_argument("--start", type=int, default=0)
    warm.add_argument("--count", type=int, default=10)
    warm.add_argument("--batch", type=int, default=2)
    sizes = commands.add_parser("storage")
    sizes.add_argument("--modes", nargs="+", choices=TARGETS, default=list(TARGETS))
    sizes.add_argument("--root", type=Path, required=True)
    sizes.add_argument("--count", type=int, default=10)
    sizes.add_argument("--checkpoints", action="store_true",
                       help="count allocated and exclusively held retired files in idle targets")
    measure = commands.add_parser("run")
    measure.add_argument("--root", type=Path, required=True)
    measure.add_argument("--cli", type=Path, default=CLI)
    measure.add_argument("--prepared-session", action="store_true")
    measure.add_argument("--modes", nargs="+", choices=ALL_TARGETS, default=list(TARGETS))
    measure.add_argument("--count", type=int, required=True)
    measure.add_argument("--rounds", type=int, default=6)
    measure.add_argument("--first-edit", type=int, default=1)
    measure.add_argument("--edit-pattern", choices=rotating.PATTERNS,
                         default="single", help="choose the Cargo fixture's function and module changes")
    measure.add_argument("--cpu-profile", action="store_true")
    measure.add_argument("--linux-cgroup", action="store_true", help="measure each mode in a systemd user scope")
    measure.add_argument("--fresh-units", action="store_true",
                         help="defer fresh diagnostic setup in validated sessions")
    measure.add_argument("--stream-driver", action="store_true",
                         help="bound compiler hashing memory during graph validation")
    measure.add_argument("--batch-driver", action="store_true",
                         help="also validate the same pinned driver once per overlapping registry batch")
    measure.add_argument("--timeline", action="store_true",
                         help="record Job and system counters every 250 ms for diagnosing stalls")
    measure.add_argument("--disk-profile", action="store_true",
                         help="sample Windows logical drive queue, latency and paging on the timeline")
    measure.add_argument("--diagnose", action="store_true", help="separate instrumented rustc study")
    measure.add_argument("--self-profile", nargs="?", const="alone", choices=("alone", "both"),
                         help="save measureme traces, optionally also collect time-passes events")
    measure.add_argument("--jobs", type=int, help="Skyforge compiler admission budget only")
    measure.add_argument("--trait-candidates", choices=TRAIT_MODES,
                         help="reuse trait candidates within a single late-resolution walk")
    measure.add_argument("--owner-hash", choices=("reuse", "verify"),
                         help="reuse the parent span and definition hash while fingerprinting a single HIR owner")
    measure.add_argument("--expansion", choices=EXPANSION_MODES,
                         help="test avoiding empty macro expansion walks and token stream copies")
    measure.add_argument("--parser", choices=("cursor", "verify", *LAZY_MODES),
                         help="test avoiding redundant parser cursor snapshots")
    measure.add_argument("--lookups", choices=TABLE_MODES["lookups"],
                         help="probe repeated foreign definitions and source imports (build with --lookups)")
    measure.add_argument("--bridge", choices=TABLE_MODES["bridge"],
                         help="test compact proc macro span and token stream storage")
    measure.add_argument("--decoded", choices=TABLE_MODES["decoded"],
                         help="test avoiding repeated decoding of dependency metadata")
    measure.add_argument("--capacity", choices=TABLE_MODES["capacity"],
                         help="measure resolver table sizes and test bounded allocation hints")
    measure.add_argument("--sysroot-view", choices=GRAPH_READ_MODES,
                         help="trace and test guarded read-only target standard library metadata")
    measure.add_argument("--module-profile", action="store_const", const="1",
                         help="measure external module scanning and parsing during expansion")
    measure.add_argument("--leaf-index", choices=TABLE_MODES["leaf_index"],
                         help="avoid searching owner leaves for nested Rust items")
    measure.add_argument("--move-scan", choices=TABLE_MODES["move_scan"],
                         help="avoid collecting unused move-expression initializers")
    measure.add_argument("--phase-profile", action="store_true",
                         help="record isolated compiler memory, CPU and wall clocks at phase boundaries")
    measure.add_argument("--input-io", action="store_true",
                         help="count native object hashes, copies and hardlinks during batched staging")
    measure.add_argument("--input-waits", action="store_true",
                         help="also record native object and bitcode operations lasting 50 ms or more")
    measure.add_argument("--release-graph", action="store_true",
                         help="drop the incremental dependency graph when leaving the compiler context")
    measure.add_argument("--compact-resolver", action="store_true",
                         help="keep name resolution data only in AST slots that own syntax")
    measure.add_argument("--graph-read", choices=GRAPH_READ_MODES,
                         help="profile stock or guarded read-only dependency graph mapping")
    measure.add_argument("--query-view", choices=GRAPH_READ_MODES,
                         help="profile the isolated compiler's guarded query cache mapping")
    measure.add_argument("--metadata-view", choices=METADATA_MODES,
                         help="map guarded NTFS rlibs read-only, optionally comparing every slice with rustc")
    measure.add_argument("--phase-limit", choices=PHASE_LIMITS,
                         help="also use the link budget for the selected part of warm test compilation")
    measure.add_argument("--link-jobs", type=int)
    measure.add_argument("--mold", action="store_true", help="try mold on Linux session test links")
    measure.add_argument("--frontend-jobs", type=int)
    measure.add_argument("--backend-jobs", type=int)
    measure.add_argument("--lld-jobs", type=int, help="use rust-lld at this thread budget")
    measure.add_argument("--batch-validation", type=int, choices=(0, 1),
                         help="coalesce simultaneous checks on the default sparse registry")
    warm.set_defaults(prefetch_hir=False)
    measure.add_argument("--prefetch-hir", action="store_true",
                         help="ask rustc to lower HIR owners on its frontend pool in the experimental driver")
    for phase in (warm, measure):
        phase.add_argument("--graph-writes", choices=("control", "compare", "verify", "checkpoint"),
                           help="use the isolated Windows compiler from build_experiment.py")
        phase.add_argument("--checkpoint-interval", type=int, choices=CHECKPOINT_INTERVALS,
                           help="changes between full checkpoints (1 saves every edit, default 3)")
        phase.add_argument("--graph-delta", choices=DELTA_MODES,
                           help="compare a complete checkpoint with a claimed retired graph")
        phase.add_argument("--spread-checkpoints", action="store_true",
                           help="shorten the initial deferral by a session-specific offset")
        phase.add_argument("--stage-objects", nargs="?", const="directory",
                           choices=("directory", "tag", "group", "delta", "digest", "journal"),
                           help="reserve stable temporary names in the experimental MSVC driver")
        phase.add_argument("--object-batch", choices=("control", "after", "overlap", "fused", "scratch", "retain", "slots"),
                           help="batch copies of post-ThinLTO objects in the experimental driver")
        phase.add_argument("--borrow-bitcode", action="store_true",
                           help="use guarded pre-LTO inputs during deferrals (build_experiment.py --bitcode)")
        phase.add_argument("--recycle-inputs", action="store_const", const="1",
                           help="reuse verified retired inputs on full saves (build with --recycle-inputs)")
        phase.add_argument("--unify-objects", action="store_const", const="1",
                           help="link byte-identical detached inputs into a vacant working checkpoint")
        phase.add_argument("--resume-checkpoint", action="store_true",
                           help="continue a retained checkpoint interval when restarting a session")
        phase.add_argument("--isolate-cgu", choices=("control", "one"),
                           help="give one changed function a private unit in a full partition")
        phase.add_argument("--cgu-groups", choices=GROUP_LAYOUTS,
                           help="record, retain or adapt rustc's grouping of source modules")
        phase.add_argument("--incremental-link", action="store_true",
                           help="try MSVC development linking on Skyforge test targets")
        phase.add_argument("--host-opt-level", type=int, choices=range(4),
                           help="experimental Cargo build-override opt-level for all modes")
        phase.add_argument("--codegen-units", type=int,
                           help="change the release profile CGU count in every mode")
        phase.add_argument("--lto-off", action="store_true",
                           help="disable release LTO in every mode, including local ThinLTO")
    report = commands.add_parser("summarize")
    report.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    if args.command == "summarize":
        for path in args.files:
            for row in summaries(path):
                oss.emit(**row)
        return
    args.root = args.root.resolve()
    if args.command == "prepare":
        if args.worktrees_root:
            args.worktrees_root = args.worktrees_root.resolve()
        prepare(args)
    elif args.command == "prime":
        prime(args)
    elif args.command == "storage":
        storage(args)
    elif args.command == "run":
        run(args)


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker(json.loads(sys.stdin.readline()))
    else:
        main()
