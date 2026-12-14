"""Run matched release tests with plain Cargo, sccache and Skyforge on clean OSS copies."""
import argparse
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
from time import perf_counter_ns

import benchmark
import oss
from rustc import STABLE
from session_bench import CARGO, DRIVER, LAUNCHER, Meter, Session


RELEASE = ("cargo", "sccache", "skyforge")
INCREMENTAL = (*RELEASE, "share", "session", "session-cache")
CACHED = ("sccache", "session-cache", "share-cache")
SHARED = ("share", "share-cache")
SESSIONS = ("session", "session-cache")


def port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextmanager
def isolated_cache(root, env):
    # A separate local server for each arm. Never clear or stop the user's
    # server. Keep the server in the same Windows Job as its compiler clients.
    cache = root / "objects"
    config = root / "sccache.toml"
    config.write_text("")
    exe = shutil.which("sccache", path=env["PATH"])
    env.update(SCCACHE_DIR=str(cache), SCCACHE_CONF=str(config),
               SCCACHE_SERVER_PORT=str(port()), SCCACHE_IDLE_TIMEOUT="3600",
               RUSTC_WRAPPER=exe)

    def query(*args):
        return subprocess.check_output([exe, *args], cwd=root, env=env, text=True, timeout=60)

    def snapshot():
        record = json.loads(query("--show-stats", "--stats-format", "json"))
        # sccache's JSON embeds a quoted Rust path (escaped backslashes).
        location = record["cache_location"]
        if (not location.startswith("Local disk: ") or
                Path(json.loads(location.removeprefix("Local disk: "))) != cache):
            raise RuntimeError("expected a private, local sccache server")
        stats = record["stats"]
        result = {key: stats[key] for key in ("compile_requests", "requests_executed",
                  "requests_not_cacheable", "requests_unsupported_compiler", "cache_writes",
                  "cache_write_errors", "cache_read_errors", "compilations", "compile_fails")}
        for key in ("cache_hits", "cache_misses", "cache_errors"):
            counts = stats[key]["counts"]
            result[key] = sum(counts.values())
            result["rust_" + key] = counts.get("Rust", 0)
        return result

    start = perf_counter_ns()
    query("--start-server")
    startup = (perf_counter_ns() - start) // 1000
    initial = snapshot()
    try:
        if any(initial.values()):
            raise RuntimeError("new sccache server already used")
        yield snapshot, startup
    finally:
        snapshot()  # verify that the private server still owns this port
        query("--stop-server")


def worker():
    cfg = json.loads(sys.stdin.readline())
    name, mode = cfg["project"], cfg["mode"]
    project = oss.PROJECTS[name]
    trees = list(map(Path, cfg["trees"]))
    original = (trees[0].parent / "base" / project.source).read_text(encoding="utf-8")
    env = os.environ.copy()
    if mode not in ("cargo", "sccache"):
        env["SKYFORGE_PORT"] = str(cfg["port"])
    if mode in SHARED:
        env["SKYFORGE_COPIES"] = os.pathsep.join(cfg["trees"])
    if mode in SESSIONS:
        env.update(SKYFORGE_SESSION_TRACE="1", SKYFORGE_SESSION_IDLE="3600")
    meter = Meter()
    with ExitStack() as scope:
        snapshot = None
        if mode in CACHED:
            snapshot, startup = scope.enter_context(isolated_cache(Path(cfg["cache"]), env))
            if meter.sample and not meter.sample()[0]:
                raise RuntimeError("sccache server escaped the measurement job")
        sessions = {}
        probes = {}
        cold_scope = scope.enter_context(ExitStack())

        def invoke(tree, child, cmd):
            # Use the real project defaults. Absolute per-copy target overrides
            # can fragment sccache's keys even when compiler inputs match.
            child.pop("CARGO_TARGET_DIR")
            child.pop("CARGO_BUILD_BUILD_DIR")
            child.pop("SKYFORGE_TRACE_TAG")
            if mode in SESSIONS:
                return sessions[tree].run(tree, child, cmd)
            if mode in SHARED:
                cmd = [LAUNCHER, "share", *cmd[1:]]
            elif mode == "skyforge":
                cmd = [LAUNCHER, *cmd[1:]]
            return oss.timed_test(tree, child, cmd)

        for line in sys.stdin:
            request = json.loads(line)
            case = request["scenario"]
            selected = trees[:cfg["cold"]] if case == "cold" else trees[cfg["cold"]:]
            if mode in SESSIONS:
                for tree in selected:
                    if tree not in sessions:
                        sessions[tree] = Session("scheduled")
                        (cold_scope if case == "cold" else scope).callback(sessions[tree].close)
            if snapshot:
                before = snapshot()

            def collect():
                usage = meter.finish()
                if snapshot:
                    after = snapshot()
                    delta = {k: v - before[k] for k, v in after.items()}
                    # Build scripts probe optional language features by compiling
                    # invalid-on-stable code. Record those failures. The Cargo
                    # exit status and the test oracle determine build success.
                    errors = ("cache_errors", "cache_read_errors", "cache_write_errors")
                    if any(v < 0 for v in delta.values()) or any(delta[k] for k in errors):
                        raise RuntimeError(f"invalid sccache counters: {delta}")
                    usage["sccache"] = delta
                    if case == "cold":
                        usage["server_start_us"] = startup
                if sessions:
                    for tree in selected:
                        sessions[tree].audit()
                    usage["session"] = [sessions[t].events for t in selected]
                if mode in ("cargo", "sccache"):
                    for tree in selected:
                        info = (tree / "target/.rustc_info.json").read_bytes()
                        if probes.setdefault(tree, info) != info:
                            raise RuntimeError("Cargo rewrote its compiler probe cache")
                if mode in SHARED and case in ("cold", "new"):
                    stats = oss.command(selected[0], env, LAUNCHER, "stats")
                    usage["store"] = oss.counters(stats.splitlines()[-1])
                    if not usage["store"].get("sessions"):
                        raise RuntimeError("no finalized shared histories")
                return usage

            label = dict(project=name, mode=mode, profile=cfg["profile"], agents=len(selected),
                         repeat=cfg["repeat"], scenario=case, trial=request["trial"])
            meter.start()
            oss.wave(None, env, project, selected, original, label, request["edit"],
                     collect, invoke=invoke)
            if case == "cold":
                cold_scope.close()
                sessions.clear()


@contextmanager
def arm(env, cfg):
    child = subprocess.Popen([sys.executable, __file__, "--worker"], env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        child.stdin.write(json.dumps(cfg) + "\n")
        yield child
    finally:
        child.stdin.close()
        if child.wait() and not sys.exc_info()[0]:
            raise RuntimeError(f"{cfg['mode']} benchmark process failed")
        child.stdout.close()


def round_robin(args, env, root, manifest, repeat):
    name = args.project
    count = args.cold + args.agents
    trees, _, lock = oss.prepare(root, name, oss.PROJECTS[name], env,
                                 count * len(args.modes), copies=True)
    if manifest.setdefault("lock", lock) != lock:
        raise RuntimeError("lockfile changed")
    order = args.modes[repeat % len(args.modes):] + args.modes[:repeat % len(args.modes)]
    oss.emit(project=name, profile=args.profile, repeat=repeat, lock_sha256=lock, order=order)
    arms = {}

    def wave(mode, scenario, index, edit):
        print(f"{name} {args.profile} repeat {repeat + 1}: {mode} {scenario} {index}",
              file=sys.stderr, flush=True)
        proc = arms[mode]
        proc.stdin.write(json.dumps(dict(scenario=scenario, trial=index, edit=edit)) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError(f"{mode} exited without a result ({proc.wait()})")
        row = json.loads(line)
        if manifest.setdefault("tests", row["tests_sha256"]) != row["tests_sha256"]:
            raise RuntimeError("test names or results differ between modes")
        if mode in SESSIONS and scenario in ("edit", "unchanged"):
            if not all(s["graph_hit"] for s in row["session"]):
                raise RuntimeError(f"lost session validation in {mode}")
        oss.emit(**row)

    with ExitStack() as scope:
        for i, mode in enumerate(order):
            group = trees[1 + i * count:1 + (i + 1) * count]
            cache = root / ("cache-" + mode)
            cache.mkdir()
            cfg = dict(project=name, mode=mode, profile=args.profile, trees=list(map(str, group)),
                       repeat=repeat, cold=args.cold, cache=str(cache), port=port())
            arms[mode] = scope.enter_context(arm(env, cfg))
            wave(mode, "cold", repeat, "seed")
            wave(mode, "new", repeat, 0)
        for i in range(args.rounds):
            index = repeat * args.rounds + i
            seq = order[i % len(order):] + order[:i % len(order)]
            for mode in seq:
                wave(mode, "edit", index, i + 1)
            for mode in reversed(seq):
                wave(mode, "unchanged", index, i + 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", choices=oss.PROJECTS)
    parser.add_argument("--profile", choices=("release", "incremental"), default="incremental")
    parser.add_argument("--modes", nargs="+", choices=(*INCREMENTAL, "share-cache"))
    parser.add_argument("--agents", type=int, default=3)
    parser.add_argument("--cold", type=int, default=1, help="number of simultaneous initial builds")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--scratch-dir", type=Path, help="parent for disposable checkouts")
    args = parser.parse_args()
    args.modes = args.modes or list(RELEASE if args.profile == "release" else INCREMENTAL)
    if not (1 <= args.cold <= 32 and 1 <= args.agents <= 32 and 1 <= args.rounds <= 100
            and 1 <= args.repeats <= 100 and len(set(args.modes)) == len(args.modes)):
        parser.error("invalid count or duplicate mode")
    if args.profile == "release" and not set(args.modes).issubset(RELEASE):
        parser.error("share and session modes require the incremental profile")
    # The gix dependency repeats its target path about 180 times. With the
    # session's private target path, sccache can otherwise exceed CreateProcess's
    # command line limit when it launches rustc to generate dependency info.
    if args.scratch_dir is None and sys.platform == "win32" and "session-cache" in args.modes:
        args.scratch_dir = Path.home()
    env = {k: v for k, v in benchmark.environment(STABLE).items()
           if not k.startswith("SCCACHE") and k != "RUST_LOG"}
    if args.profile == "incremental":
        # Cargo's boolean setting allows unmodified sccache 0.18 to run.
        # CARGO_INCREMENTAL=1 would cause it to reject even the version probe.
        env["CARGO_BUILD_INCREMENTAL"] = "true"
    info = dict(project=args.project, revision=oss.PROJECTS[args.project].revision,
                profile=args.profile, modes=args.modes, agents=args.agents, cold=args.cold,
                rounds=args.rounds, repeats=args.repeats, logical_cpus=os.cpu_count(),
                platform=platform.platform(), python=platform.python_version(),
                git=benchmark.output(env, "git", "--version"),
                cargo=benchmark.output(env, "cargo", "-Vv"), rustc=benchmark.output(env, "rustc", "-vV"))
    if set(args.modes).intersection(CACHED):
        info["sccache"] = benchmark.output(env, "sccache", "--version")
    if set(args.modes).intersection(SESSIONS):
        if info["rustc"] != benchmark.output(env, DRIVER, "-vV"):
            parser.error("expected matching prepared driver")
        info["session_cargo"] = benchmark.output(env, CARGO, "-Vv")
    for binary in (LAUNCHER, DRIVER, CARGO):
        if binary.is_file():
            info[binary.stem + "_sha256"] = hashlib.sha256(binary.read_bytes()).hexdigest()
    oss.emit(**info)
    manifest = {}
    with tempfile.TemporaryDirectory(prefix="sf-compare-") as temp:
        # Registry downloads happen before timing. All targets and cache roots,
        # including the cross-copy incremental store, die with this experiment.
        root = Path(temp).resolve()
        env["CARGO_HOME"] = str(root / "home")
        for repeat in range(args.repeats):
            with tempfile.TemporaryDirectory(dir=args.scratch_dir or root,
                                             prefix="sf" if args.scratch_dir else None) as group:
                round_robin(args, env, Path(group).resolve(), manifest, repeat)


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker()
    else:
        main()
