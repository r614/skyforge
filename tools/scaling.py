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
from statistics import median
import sys
import tempfile
import threading
from time import perf_counter_ns

import benchmark
import compare
import oss
from rustc import STABLE
from session_bench import CARGO, DRIVER, LAUNCHER, Meter, Session

TARGETS = {"cargo": "a", "sccache": "b", "session": "c"}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def environment(root, host_opt_level=None):
    env = {k: v for k, v in benchmark.environment(STABLE).items()
           if not k.startswith("SCCACHE") and k != "RUST_LOG"}
    home = root / "home"
    if any((home / name).exists() for name in ("config", "config.toml")):
        raise RuntimeError("expected an isolated Cargo home")
    env.update(CARGO_HOME=str(home), CARGO_BUILD_INCREMENTAL="true")
    if host_opt_level is not None:
        env["CARGO_PROFILE_RELEASE_BUILD_OVERRIDE_OPT_LEVEL"] = str(host_opt_level)
    return env


def prepare(args):
    root = args.root
    root.mkdir(parents=True, exist_ok=False)
    if args.worktrees_root:
        args.worktrees_root.mkdir(parents=True, exist_ok=True)
    env = environment(root)
    project = oss.PROJECTS[args.project]
    trees, original, lock = oss.prepare(root, args.project, project, env, args.count,
                                        worktree_root=args.worktrees_root)
    manifest = dict(project=args.project, revision=project.revision, lock_sha256=lock,
                    original_sha256=hashlib.sha256(original.encode()).hexdigest(),
                    trees=[str(tree) for tree in trees[1:]])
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
    for tree in trees:
        common = oss.command(tree, env, "git", "rev-parse", "--path-format=absolute", "--git-common-dir")
        changes = oss.command(tree, env, "git", "-c", "core.autocrlf=false", "diff",
                              "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames",
                              "-z", "HEAD", "--")
        if (Path(common.strip()).resolve() != (root / "base/.git").resolve()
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
    env["CARGO_TARGET_DIR"] = "target/" + TARGETS[mode]
    if mode == "session":
        env.update(SKYFORGE_SESSION_TRACE="1", SKYFORGE_SESSION_IDLE="3600",
                   SKYFORGE_PORT=str(compare.port()))
    if mode == "sccache":
        cache = root / "cache"
        cache.mkdir(exist_ok=True)
        return scope.enter_context(compare.isolated_cache(cache, env))[0]


def command(project):
    return ["cargo", "test", "--release", "--offline", "--locked", *project.target, "--no-run"]


def image(tree, target, output):
    names = re.findall(r"^\s*Executable .*\((.+)\)\s*$", output, re.M)
    if len(names) != 1 or any(marker in output for marker in (
            "test result:", "skyforge: using system Cargo", "continuing without scheduling",
            "continuing without link scheduling", "skyforge: compiler admission failed")):
        raise RuntimeError(f"expected one test executable at {tree}\n{output}")
    path = (tree / names[0]).resolve(strict=True)
    if not path.is_relative_to((tree / target).resolve()):
        raise RuntimeError(f"expected a private target at {path}")
    return path


def verify(tree, env, path, full=False):
    args = [] if full else ["--exact", "skyforge_oracle"]
    out = oss.command(tree, env, path, "--format=pretty", *args)
    tests = sorted(re.findall(r"^test (.+ \.\.\. (?:ok|ignored(?:, .*)?))\s*$", out, re.M))
    passed = sum(t.endswith(" ... ok") for t in tests)
    if ("skyforge_oracle ... ok" not in tests or (full and passed < 2)
            or f"test result: ok. {passed} passed;" not in out):
        raise RuntimeError(f"missing expected tests in {tree}\n{out}")
    return passed, hashlib.sha256("\n".join(tests).encode()).hexdigest()


def prime(args):
    env = environment(args.root, args.host_opt_level)
    _, project, original, trees = load(args.root, env)
    if not 0 <= args.start < args.count <= len(trees):
        raise ValueError("expected 0 <= start < count <= number of worktrees")
    for mode in args.modes:
        with ExitStack() as scope:
            child = env.copy()
            configure(mode, args.root, scope, child)

            def build(i):
                tree = trees[i]
                edit(tree, project, original, f"0000{i:02x}")
                print(f"Priming {mode} {i + 1}", flush=True)
                if mode == "session":
                    session = Session("scheduled")
                    try:
                        us, out, _ = session.run(tree, child.copy(), command(project))
                    finally:
                        session.close()
                else:
                    us, out, _ = oss.timed_test(tree, child, command(project))
                verify(tree, child, image(tree, child["CARGO_TARGET_DIR"], out))
                print(f"Verified {mode} {i + 1} in {us / 1e6:.2f}s", flush=True)

            with ThreadPoolExecutor(max_workers=args.batch) as pool:
                list(pool.map(build, range(args.start, args.count)))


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


def object_files(tree, env):
    # Limit this diagnostic to a single incremental unit and completed sessions.
    root = tree / env["CARGO_TARGET_DIR"]
    prefix = "skyforge-session*/*/" if root.name == TARGETS["session"] else ""
    folders = [p for p in root.glob(prefix + "release/incremental/cargo-*/s-*")
               if p.is_dir() and not p.name.endswith("-working")]
    if len(folders) != 1:
        raise RuntimeError(f"expected one finalized Cargo session in {root}, saw {len(folders)}")
    paths = list(folders[0].glob("*.o"))
    if not paths:
        raise RuntimeError(f"missing incremental objects in {folders[0]}")
    return paths


def diagnostics(out, tree, env, held, *, compiler_trace):
    events = {}
    passes = {}
    for line in out.splitlines():
        if line.startswith(("skyforge: backend ", "skyforge: frontend ", "skyforge: queries ",
                            "skyforge: incremental ", "skyforge: measurements ")):
            events.update(oss.counters(line))
        elif line.startswith("time: {"):
            data = json.loads(line[6:])
            passes[data["pass"]] = data["time"]
    if compiler_trace and ("through_expansion_us" not in events or "green_cgus" not in events):
        raise RuntimeError(f"incomplete rustc trace at {tree}\n{out[-1500:]}")
    if held:
        current = object_files(tree, env)
        # Holding a link to each old object prevents file identifier reuse.
        events.update(objects=len(current), same_object=sum(
            (held / p.name).is_file() and p.samefile(held / p.name) for p in current))
    return dict(counters=events, pass_seconds=passes)


def worker(cfg):
    mode = cfg["mode"]
    env = os.environ.copy()
    project = oss.PROJECTS[cfg["project"]]
    trees = list(map(Path, cfg["trees"]))
    profiler = None
    if cfg["cpu_profile"]:
        from cpu_profile import CpuProfile
        profiler = CpuProfile()
    meter = Meter(profiler)
    with ExitStack() as scope:
        trace = mode == "session" and cfg["diagnose"]
        if mode == "session":
            env.update(cfg["options"])
        snapshot = configure(mode, Path(cfg["root"]), scope, env)
        if snapshot and meter.sample and not meter.sample()[0]:
            raise RuntimeError("sccache escaped its measurement job")
        sessions = {}
        probes = {}
        images = {}
        if mode == "session":
            for tree in trees:
                sessions[tree] = Session("scheduled")
                scope.callback(sessions[tree].close)

        def invoke(tree):
            if sessions:
                return sessions[tree].run(tree, env.copy(), command(project))
            return oss.timed_test(tree, env, command(project))

        for line in sys.stdin:
            request = json.loads(line)
            case = request["scenario"]
            if snapshot:
                before = snapshot()
            with ExitStack() as links:
                held = {}
                if cfg["diagnose"] and case == "edit" and cfg["project"] == "cargo":
                    for tree in trees:
                        held[tree] = Path(links.enter_context(tempfile.TemporaryDirectory(
                            dir=tree / "target", prefix="sf-observe-")))
                        for path in object_files(tree, env):
                            os.link(path, held[tree] / path.name)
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
            if case != "unchanged" or request["full"]:
                with ThreadPoolExecutor(max_workers=len(trees)) as pool:
                    outcomes = set(pool.map(lambda t: verify(t, env, paths[t], request["full"]), trees))
                if len(outcomes) != 1:
                    raise RuntimeError("different successful tests across worktrees")
                usage["tests_passed"], usage["tests_sha256"] = outcomes.pop()
                if request["full"] and cfg["project"] == "cargo" and usage["tests_passed"] != 187:
                    raise RuntimeError(f"unexpected Cargo test count: {usage['tests_passed']}")
            usage["image_bytes"] = [p.stat().st_size for p in paths.values()]
            oss.emit(mode=mode, **request, **usage)


def run(args):
    env = environment(args.root, args.host_opt_level)
    info, project, original, trees = load(args.root, env)
    trees = trees[:args.count]
    if (len(trees) != args.count or args.count < 1 or args.rounds < 1 or args.first_edit < 1
            or args.first_edit + args.rounds > 65535 or len(set(args.modes)) != len(args.modes)):
        raise ValueError("invalid worktree, round, edit or mode selection")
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
        if not args.diagnose:
            raise ValueError("--self-profile requires --diagnose")
        options["SKYFORGE_SELF_PROFILE"] = "target/skyforge-profile"
    for key in ("jobs", "link_jobs", "frontend_jobs", "backend_jobs", "lld_jobs"):
        value = getattr(args, key)
        if value is not None:
            if not 1 <= value <= 255:
                raise ValueError("invalid compiler job count")
            options["SKYFORGE_" + key.upper()] = str(value)
    if args.lld_jobs:
        options["SKYFORGE_RUST_LLD"] = "1"
    if options and "session" not in args.modes:
        raise ValueError("session options need session mode")
    data = dict(project=info["project"], revision=project.revision, lock_sha256=info["lock_sha256"],
                modes=args.modes, agents=args.count, rounds=args.rounds, first_edit=args.first_edit,
                session_options=options, diagnostics=args.diagnose, host_opt_level=args.host_opt_level,
                profile="incremental", command=command(project), cpu_profile=args.cpu_profile,
                logical_cpus=os.cpu_count(), platform=platform.platform(), python=platform.python_version(),
                git=benchmark.output(env, "git", "--version"),
                cargo=benchmark.output(env, "cargo", "-Vv"), rustc=benchmark.output(env, "rustc", "-vV"))
    if args.cpu_profile:
        data.update(psutil=psutil.__version__, memory_bytes=psutil.virtual_memory().total)
    if "sccache" in args.modes:
        data["sccache"] = benchmark.output(env, "sccache", "--version")
    if "session" in args.modes:
        data["binaries"] = {p.name: sha(p) for p in (LAUNCHER, DRIVER, CARGO)}
    for mode in args.modes:
        for tree in trees:
            pattern = "skyforge-session*/*/release" if mode == "session" else "release"
            if not any((tree / "target" / TARGETS[mode]).glob(pattern)):
                raise RuntimeError(f"prime {mode} in {tree} before timing")
    oss.emit(**data)
    arms = {}
    results = {}

    def sample(mode, scenario, trial):
        number = args.first_edit + trial
        if scenario != "unchanged":
            for i, tree in enumerate(trees):
                edit(tree, project, original, f"{number:04x}{i:02x}")
        full = scenario == "unchanged" and trial == args.rounds
        request = dict(scenario=scenario, trial=trial, edit=number, full=full)
        proc = arms[mode]
        proc.stdin.write(json.dumps(request) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError(f"{mode} exited without a result ({proc.wait()})")
        row = json.loads(line)
        if "tests_sha256" in row and results.setdefault(full, row["tests_sha256"]) != row["tests_sha256"]:
            raise RuntimeError("different successful tests across modes or trials")
        print(f"{args.count} {mode} {scenario} {trial} {row['wall_us'] / 1e6:.3f}s",
              file=sys.stderr, flush=True)
        oss.emit(**row)

    with ExitStack() as scope:
        for mode in args.modes:
            cfg = dict(project=info["project"], root=str(args.root), mode=mode,
                       trees=list(map(str, trees)), cpu_profile=args.cpu_profile,
                       diagnose=args.diagnose, options=options)
            arms[mode] = scope.enter_context(compare.arm(env, cfg, __file__))
            sample(mode, "open", 0)
        for trial in range(1, args.rounds + 1):
            shift = (trial - 1) % len(args.modes)
            for mode in args.modes[shift:] + args.modes[:shift]:
                sample(mode, "edit", trial)
                sample(mode, "unchanged", trial)


def summaries(path):
    with path.open(encoding="utf-8-sig") as stream:
        info, *rows = map(json.loads, stream)
    count = info["agents"]
    if (info["rounds"] < 1 or not 1 <= count <= 32 or not info["modes"]
            or len(set(info["modes"])) != len(info["modes"])
            or not set(info["modes"]).issubset(TARGETS)
            or info["command"] != command(oss.PROJECTS[info["project"]])):
        raise ValueError(f"invalid comparison header in {path}")
    expected = {(mode, trial, case) for mode in info["modes"]
                for trial in range(info["rounds"] + 1)
                for case in (("edit", "unchanged") if trial else ("open",))}
    tests, oracles = set(), set()
    for row in rows:
        key = row["mode"], row["trial"], row["scenario"]
        if (key not in expected or any(len(row[k]) != count for k in (
                "durations_us", "start_offsets_us", "events_us", "image_bytes"))
                or min(row["durations_us"]) <= 0 or max(row["durations_us"]) > row["wall_us"]
                or row["edit"] != info["first_edit"] + row["trial"]
                or row["full"] != (key[1:] == (info["rounds"], "unchanged"))):
            raise ValueError(f"unexpected record in {path}: {key}")
        expected.remove(key)
        if row["full"]:
            tests.add((row["tests_passed"], row["tests_sha256"]))
        elif row["scenario"] != "unchanged":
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
            for label, name, divisor in (
                    ("wall_s", "wall_us", 1e6), ("cpu_s", "tree_cpu_us", 1e6),
                    ("user_cpu_s", "user_cpu_us", 1e6), ("kernel_cpu_s", "kernel_cpu_us", 1e6),
                    ("peak_private_gib", "sampled_peak_private_bytes", 2**30),
                    ("peak_working_set_gib", "sampled_peak_ws_bytes", 2**30),
                    ("retained_private_mib", "retained_private_bytes", 2**20),
                    ("read_mib", "read_bytes", 2**20), ("write_mib", "write_bytes", 2**20)):
                if name in group[0]:
                    stats[label] = median(r[name] for r in group) / divisor
            if "observed_cpu_us" in group[0]:
                for component, names in (("compiler", ()), ("cargo", ("cargo", "skyforge-cargo")),
                                         ("linker", ("link", "lld-link", "rust-lld"))):
                    stats[component + "_cpu_s"] = median(
                        sum(v for k, v in r["observed_cpu_us"].items()
                            if (k in names if names else k.startswith("rustc/")))
                        for r in group) / 1e6
            if "session" in group[0]:
                stats["prepare_s"] = median(s["prepare_us"] for r in group for s in r["session"]) / 1e6
            if "sccache" in group[0]:
                for key in ("compile_requests", "requests_not_cacheable", "cache_hits"):
                    stats[key] = sum(r["sccache"][key] for r in group)
            yield dict(agents=count, scenario=case, mode=mode, trials=len(group),
                       **{k: round(v, 4) for k, v in stats.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("prepare")
    setup.add_argument("project", choices=oss.PROJECTS)
    setup.add_argument("--root", type=Path, required=True)
    setup.add_argument("--worktrees-root", type=Path)
    setup.add_argument("--count", type=int, default=10, choices=range(1, 33))
    warm = commands.add_parser("prime")
    warm.add_argument("--root", type=Path, required=True)
    warm.add_argument("--modes", nargs="+", choices=TARGETS, default=list(TARGETS))
    warm.add_argument("--start", type=int, default=0)
    warm.add_argument("--count", type=int, default=10)
    warm.add_argument("--batch", type=int, default=2)
    measure = commands.add_parser("run")
    measure.add_argument("--root", type=Path, required=True)
    measure.add_argument("--modes", nargs="+", choices=TARGETS, default=list(TARGETS))
    measure.add_argument("--count", type=int, required=True)
    measure.add_argument("--rounds", type=int, default=6)
    measure.add_argument("--first-edit", type=int, default=1)
    measure.add_argument("--cpu-profile", action="store_true")
    measure.add_argument("--diagnose", action="store_true", help="separate instrumented rustc study")
    measure.add_argument("--self-profile", action="store_true", help="also save rustc measureme traces")
    measure.add_argument("--jobs", type=int, help="Skyforge compiler admission budget only")
    measure.add_argument("--link-jobs", type=int)
    measure.add_argument("--frontend-jobs", type=int)
    measure.add_argument("--backend-jobs", type=int)
    measure.add_argument("--lld-jobs", type=int, help="use rust-lld at this thread budget")
    for phase in (warm, measure):
        phase.add_argument("--host-opt-level", type=int, choices=range(4),
                           help="experimental Cargo build-override opt-level for all modes")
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
    elif args.command == "run":
        run(args)


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker(json.loads(sys.stdin.readline()))
    else:
        main()
