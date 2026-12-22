"""One or two OSS copies. Separate Windows Jobs or Linux cgroup v2 scopes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import multiprocessing
import os
from pathlib import Path
import shutil
from statistics import median
import sys
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, cargo, environment, itoa, prepared_output, products, run, verify_itoa
from profile_edit import limit_cpus
from session_bench import Meter

LINKERS = ("link", "link/child", "lld-link", "rust-lld")


def measure(channel, command, trees, env, setup_timeout=60, linux=None):
    # Each observer owns its Job for the whole trial. This includes persistent
    # children but excludes the other arm, even during the host's idle window.
    if linux is None:
        from cpu_profile import CpuProfile
        meter = Meter(CpuProfile(), attribute_commit=True)
    else:
        meter = linux

    recording = (linux is not None and env.get("SKYFORGE_SESSION_TRACE") == "1"
                 and env.get("SKYFORGE_REGISTRY_DEBUG") in ("0", "1"))

    def invoke(tree, timeout=60, *, setup=False):
        expected = None if "--no-run" in command else "test skyforge_oracle ... ok"
        elapsed, log = run(command, tree, env, required_stdout=expected, timeout=timeout)
        return (elapsed, log if recording else "") if setup else elapsed

    with channel, ThreadPoolExecutor(max_workers=len(trees)) as pool:
        while request := channel.recv():
            if request == "totals" and linux is None:
                # Snapshot the Job without running the sampler for an idle interval.
                channel.send(meter.totals())
                continue
            meter.start()
            try:
                if isinstance(request, int):
                    # Keep cold setup serial and out of warm distributions.
                    wall, log = invoke(trees[request - 1], setup_timeout, setup=True)
                    latencies = [wall]
                elif len(trees) == 1:
                    latencies = [invoke(trees[0])]
                    wall = latencies[0]
                else:
                    before = time.monotonic_ns()
                    latencies = list(pool.map(invoke, trees))
                    wall = (time.monotonic_ns() - before) / 1_000_000
            finally:
                usage = meter.finish()
            if linux is not None:
                row = dict(wall_ms=wall, tree_cpu_ms=usage["tree_cpu_us"] / 1000,
                           user_cpu_ms=usage["user_cpu_us"] / 1000, system_cpu_ms=usage["kernel_cpu_us"] / 1000,
                           cgroup_peak_mib=usage["cgroup_peak_bytes"] / 2**20)
                if isinstance(request, int) and recording:
                    from oss import counters
                    trace, = [counters(line) for line in log.splitlines()
                              if line.startswith("skyforge: session cycle=")]
                    del log
                    for field in ("registry_candidates", "registry_hits", "registry_stores", "registry_waits"):
                        row[field] = trace[field]
                channel.send((row, latencies))
                continue
            cpu = usage["observed_cpu_us"]
            procs = usage["observed_processes"]
            row = dict(wall_ms=wall, tree_cpu_ms=usage["tree_cpu_us"] / 1000,
                       rustc_cpu_ms=sum(v for k, v in cpu.items() if k.startswith("rustc/")) / 1000,
                       linker_cpu_ms=sum(v for k, v in cpu.items() if k in LINKERS) / 1000,
                       faults=usage["page_faults"], samples=usage["memory_samples"],
                       read_mib=usage["read_bytes"] / 2**20, write_mib=usage["write_bytes"] / 2**20)
            for split, total in (("commit_at_peak", "sampled_peak_private_bytes"),
                                 ("retained_commit", "retained_private_bytes")):
                parts = usage[split + "_bytes"]
                if sum(parts.values()) != usage[total]:
                    raise RuntimeError(f"missing process accounting for {split}")
                groups = dict(cargo=0, rustc=0, test=0, linker=0, other=0)
                for exe, size in parts.items():
                    if exe in ("cargo", "skyforge-cargo"):
                        role = "cargo"
                    elif exe in LINKERS:
                        role = "linker"
                    elif exe == "rustc/test":
                        role = "test"
                    elif exe.startswith("rustc/"):
                        role = "rustc"
                    else:
                        role = "other"
                    groups[role] += size
                row.update({f"{split}_{k}_mib": v / 2**20 for k, v in groups.items()})
            transfers = usage["observed_io_bytes"]
            for label, match in (("cargo", lambda n: n in ("cargo", "skyforge-cargo")),
                                 ("compiler", lambda n: n.startswith("rustc/")),
                                 ("linker", lambda n: n in LINKERS)):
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


class PeerHistory:
    """Keep private Cargo targets warm, but re-seed just the second binary."""
    def __init__(self, home, name):
        self.home = home.resolve(strict=True)
        pattern = f"skyforge/v3/copies-*/unit-*/base-cwd-v1/{name}-*"
        self.baseline, = self.home.glob(pattern)
        self.unit = self.baseline.parent.parent
        self.producer, = self.unit.glob("tree-*.cwd-v1")
        self.peer = None

    def observe(self):
        peer, = set(self.unit.glob("tree-*.cwd-v1")) - {self.producer}
        if self.peer is not None and self.peer != peer:
            raise RuntimeError("peer history changed identity")
        self.peer = peer
        pinned = products(self.baseline)
        current = products(peer / self.baseline.name)
        objects = {k: v for k, v in current.items() if k.endswith(".o")}
        return dict(objects=len(objects),
                    linked=sum(v == pinned.get(k) for k, v in objects.items()),
                    identical=sum(k in pinned and v[3] == pinned[k][3] for k, v in objects.items()))

    def refork(self, wave):
        # Only the two disposable copies have access to this store.
        # The previous command and the runtime oracle are both finished.
        # Preserve each previous history until the trial directory expires.
        saved = self.home / f"saved-peer-{wave}"
        if (self.peer is None or self.peer.resolve(strict=True) != self.peer
                or not self.peer.is_relative_to(self.home)
                or self.peer.parent != self.unit or self.peer == self.producer
                or saved.exists() or saved.is_symlink()):
            raise RuntimeError("refusing to move an unexpected peer history")
        self.peer.rename(saved)


def project_copies(root, args, env, trees):
    import scaling
    fixture = args.fixture.resolve()
    info, project, original, source = scaling.load(fixture, scaling.environment(fixture))
    if info["project"] not in ("regex", "ripgrep"):
        raise ValueError("use a prepared regex or ripgrep fixture")
    # Copy the verified harness and tracked files. Regenerate the edit
    # and its expected answer from the pinned source, including on a
    # fresh checkout that has never had a skyforge.expected file.
    files = scaling.oss.command(source[0], env, "git", "ls-files", "-z").strip("\0").split("\0")
    inputs = set(files) | {"Cargo.lock"}
    # Ripgrep tracks a Homebrew packaging alias to pkg/brew. Git can
    # materialize it as a symlink or a text file. Exclude just the alias
    # on every OS, keep its tracked contents and never follow links.
    if info["project"] == "ripgrep":
        inputs.discard("HomebrewFormula")
    for tree in trees:
        for name in inputs:
            path = source[0] / name
            if path.resolve() != path or not path.is_relative_to(source[0]) or not path.is_file():
                raise ValueError(f"unexpected fixture input {name}")
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            if name == project.source:
                (tree / name).write_bytes(original.encode())
            else:
                shutil.copyfile(path, tree / name)
    env["GIT_CEILING_DIRECTORIES"] = str(root)
    env["CARGO_HOME"] = str(fixture / "home")
    if args.share:
        # The sharing store lives under CARGO_HOME. Never publish trial
        # histories into the fixture used by the other benchmark scripts.
        home = root / "home"
        for directory in ("index", "cache"):
            part = Path("registry") / directory
            shutil.copytree(fixture / "home" / part, home / part)
        env["CARGO_HOME"] = str(home)
    return (info["project"], project.target,
            [lambda n, t=t: scaling.edit(t, project, original, f"{n+1000:06x}") for t in trees])


def verify_project(tree, env, name, prepared, development, split=False):
    if name == "itoa":
        return verify_itoa(tree, env, prepared, development, split)
    import oss
    target = oss.PROJECTS[name].target[-1]
    executable, = [p for p in (tree / "target").rglob(target + "-*" + SUFFIX)
                   if p.parent.name in ("deps", "out") and p.is_file() and os.access(p, os.X_OK)
                   and prepared_output(tree, p) == prepared]
    if development and not executable.with_suffix(".ilk").is_file():
        raise RuntimeError("missing development link database")
    if split and b"$ORIGIN/libsf_test_v2_" not in executable.read_bytes():
        raise RuntimeError("missing prepared test runtime dependency")
    oss.verify(tree, env, executable)


def profile(root, args):
    import compare
    ctx = multiprocessing.get_context("spawn")
    env = dict(environment(), CARGO_INCREMENTAL="1")
    env.pop("SKYFORGE_TRACE")
    if args.resolve:
        # Exercise an ordinary, mutable Cargo.lock without any network
        # access. The project inputs are always disposable copies.
        env["CARGO_NET_OFFLINE"] = "true"
    if args.cargo_default_jobs:
        # Keep identical CPU affinity and let Cargo size both jobservers.
        for key in ("CARGO_BUILD_JOBS", "CARGO_MAKEFLAGS", "MFLAGS", "MAKEFLAGS", "RAYON_NUM_THREADS"):
            env.pop(key, None)
    if args.proxy:
        env["PATH"] = os.environ["PATH"]
    env.pop("SKYFORGE_RUSTC_WORKERS")
    trees = [root / f"copy-{i}" for i in range(args.copies)]
    home = root / "home"
    if args.share and args.itoa:
        # Keep the store and Cargo's cache local to this trial. The optional
        # no-panic dependency needs an offline index but is never compiled.
        shutil.copytree(args.itoa / "home/registry/index", home / "registry/index")
        env["CARGO_HOME"] = str(home)
    if args.fixture:
        project, selection, edits = project_copies(root, args, env, trees)
        if args.refork_peer and project != "ripgrep":
            raise ValueError("--refork-peer requires the ripgrep binary fixture")
    else:
        project, selection, edits = "itoa", ("--test", "test"), []
        for tree in trees:
            tree.mkdir()
            edits.append(itoa(tree, args.itoa.resolve(), body=args.body, logic=args.logic, mask=args.mask))
    env.update(SKYFORGE_JOBS=str(args.copies), RUST_TEST_THREADS="1")
    first = args.prime_first or ("cargo" if args.fixture and not args.compare_skyforge else "skyforge")
    # Comparing prepared modes needs different source and target roots to
    # avoid swapping an existing host's environment or Cargo fingerprints.
    control = "control" if args.compare_skyforge else "cargo"
    copies = {control: (trees, home), "skyforge": (trees, home)}
    if args.compare_skyforge:
        if args.fixture:
            base = root / "control"
            controls = [base / f"copy-{i}" for i in range(args.copies)]
            other_home = base / "home"
            _, _, paired_edits = project_copies(base, args, dict(env), controls)
            edits.extend(paired_edits)
        else:
            controls = [root / f"base-{i}" for i in range(args.copies)]
            other_home = root / "base-home"
            shutil.copytree(home / "registry/index", other_home / "registry/index")
            for tree in controls:
                tree.mkdir()
                edits.append(itoa(tree, args.itoa.resolve(), body=args.body, logic=args.logic, mask=args.mask))
        copies[control] = (controls, other_home)
    histories = {}
    environments = {}
    observers = {}
    scopes = ExitStack()
    samples = {}
    try:
        for name, (trees, home) in copies.items():
            settings = dict(env)
            if name != "cargo":
                # The pinned ripgrep config needs explicit prepared sessions
                # in both arms. Keep the link preset identical in that pair.
                if args.fixture:
                    settings["SKYFORGE_PERSIST"] = "1"
                if args.development and (args.fixture or name == "skyforge"):
                    settings["SKYFORGE_DEVELOPMENT"] = args.development
                settings["SKYFORGE_PORT"] = str(compare.port())
                if args.share:
                    settings["SKYFORGE_COPIES"] = os.pathsep.join(map(str, trees))
                    settings["CARGO_HOME"] = str(home)
                    if args.compare_skyforge:
                        # Keep each two-copy experiment inside its own user
                        # session budget. Neither arm may evict the other.
                        settings.setdefault("RUSTUP_HOME", str(Path.home() / ".rustup"))
                        settings["LOCALAPPDATA" if os.name == "nt" else "HOME"] = str(home)
            if name == "skyforge":
                if args.workers is not None:
                    settings["SKYFORGE_RUSTC_WORKERS"] = args.workers
                if args.outline or args.scalar:
                    settings["SKYFORGE_OUTLINE"] = "scalar" if args.scalar else "1"
                if args.literal_data:
                    settings["SKYFORGE_LITERAL_DATA"] = "1"
                if args.whole_driver:
                    settings["SKYFORGE_STREAM_DRIVER"] = "0"
                if args.arenas is not None:
                    settings["SKYFORGE_WORKER_ARENAS"] = args.arenas
                if args.trim_mode is not None:
                    settings["SKYFORGE_TRIM_WORKERS"] = args.trim_mode
                if args.backend_jobs:
                    settings["SKYFORGE_BACKEND_JOBS"] = str(args.backend_jobs)
                if args.lld_jobs:
                    if os.name == "nt":
                        settings["SKYFORGE_RUST_LLD"] = "1"
                    settings["SKYFORGE_LLD_JOBS"] = str(args.lld_jobs)
                if args.gnu_tools:
                    settings["SKYFORGE_GNU_TOOLS"] = "1"
                if args.split_runtime:
                    settings["SKYFORGE_TEST_RUNTIME"] = "1"
                if args.no_visible_paths:
                    settings["SKYFORGE_VISIBLE_PATHS"] = "0"
                if args.typed_queries:
                    settings["SKYFORGE_TYPED_QUERIES"] = "1"
                if args.green:
                    settings["SKYFORGE_GREEN"] = "1"
                if args.imports:
                    settings["SKYFORGE_CGU_GROUPS"] = "imports"
                if args.frontend:
                    settings["SKYFORGE_FRONTEND_DIR"] = str(root / "queries")
            if name == "skyforge" and args.checkpoint:
                settings.update(SKYFORGE_GRAPH_WRITES="checkpoint", SKYFORGE_CHECKPOINT_INTERVAL="3")
            if name == "skyforge" and args.hash_driver:
                settings["SKYFORGE_PIN_DRIVER"] = "0"
            if name == "skyforge" and args.capture_tests:
                settings["SKYFORGE_CAPTURE_TESTS"] = "1"
            if args.compare_archives:
                settings["SKYFORGE_RELATIVE_ARCHIVES"] = "1" if name == "skyforge" else "0"
            if args.compare_registry_debug:
                settings["SKYFORGE_SESSION_TRACE"] = "1"
                settings["SKYFORGE_REGISTRY_DEBUG"] = "1" if name == "skyforge" else "0"
            environments[name] = settings
            exe = cargo(settings) if name == "cargo" else args.launcher.resolve()
            profile_args = ["--release"] if args.cargo_profile == "release" else []
            resolution_args = [] if args.resolve else ["--frozen"]
            command = [exe, "test", *profile_args, *resolution_args, *selection]
            if args.share and name != "cargo":
                command.insert(1, "share")
            if not args.run_tests:
                command.append("--no-run")
            timeout = 360 if args.fixture else 60
            if args.linux_cgroup:
                from profile_scope import Observer
                caller = Observer(scopes, name, settings, command, trees, timeout, args.map_peaks,
                                  args.scope_memory_mib)
                proc = None
            else:
                caller, child = ctx.Pipe()
                proc = ctx.Process(target=measure, args=(child, command, trees, settings, timeout))
                proc.start()
                child.close()
            observers[name] = (caller, proc)
        for n in range(args.rounds + 1 + args.prime_edit):
            # A long serial setup can expire the other arm's first host.
            # Keep both first edits in the log, outside the warm medians.
            prime = args.prime_edit and n == 1
            wave = n - args.prime_edit if n else 0
            for i, edit in enumerate(edits):
                edit(n + 100 * (i % args.copies))
            control_first = bool(wave % 2) if wave else first == control
            for name in list(observers) if control_first else reversed(observers):
                trees, home = copies[name]
                prepared = name != "cargo"
                development = environments[name].get("SKYFORGE_DEVELOPMENT")
                for kind in ("edit", "unchanged"):
                    caller, _ = observers[name]
                    if not n:
                        for index in range(len(trees)):
                            caller.send(index + 1)
                            if not caller.poll(375 if args.fixture else 75):
                                raise TimeoutError(f"{name} setup did not report")
                            row, procs, latencies = caller.recv()
                            if name == "cargo" and kind == "edit":
                                cache = trees[index] / "target/.rustc_info.json"
                                if not cache.is_file() or not json.loads(cache.read_bytes()).get("outputs"):
                                    raise RuntimeError("Cargo compiler probe cache is missing or empty")
                            if kind == "edit" and not args.run_tests:
                                verify_project(trees[index], environments[name], project, prepared, development,
                                               name == "skyforge" and args.split_runtime)
                            if args.share and kind == "edit":
                                sharing = retained_objects(home) if prepared else {}
                                if args.refork_peer:
                                    if index == 0:
                                        histories[name] = PeerHistory(home, selection[-1])
                                    else:
                                        sharing["peer_test"] = histories[name].observe()
                                print(json.dumps(dict(mode=name, kind="serial_setup", copy=index,
                                                      processes=procs, share=prepared, prime_first=first,
                                                      objects=sharing, calls_ms=latencies, project=project,
                                                      cargo_profile=args.cargo_profile, resolve=args.resolve,
                                                      rustup_toolchain=env["RUSTUP_TOOLCHAIN"],
                                                      cpus=args.cpus, cargo_default_jobs=args.cargo_default_jobs,
                                                      scope_memory_mib=args.scope_memory_mib,
                                                      relative_archives=environments[name].get("SKYFORGE_RELATIVE_ARCHIVES"),
                                                      registry_debug=environments[name].get("SKYFORGE_REGISTRY_DEBUG"),
                                                      **{k: round(v, 3) for k, v in row.items()})), flush=True)
                        continue
                    if args.refork_peer and not prime and kind == "edit":
                        histories[name].refork(wave)
                    caller.send("wave")
                    if not caller.poll(75):
                        raise TimeoutError(f"{name} observer did not report")
                    row, procs, latencies = caller.recv()
                    sharing = {}
                    if args.share and prepared and kind == "edit":
                        sharing = retained_objects(home)
                        if args.refork_peer:
                            sharing["peer_test"] = histories[name].observe()
                    if prepared and procs.get("skyforge-cargo", 0) < len(trees):
                        raise RuntimeError(f"prepared Cargo missing from the Job: {procs}")
                    if name == "cargo" and not args.proxy and procs.get("cargo", 0) > len(trees):
                        raise RuntimeError("unexpected second Cargo process on the direct path")
                    if kind == "edit" and sum(v for k, v in procs.items() if k.startswith("rustc/")) < len(trees):
                        raise RuntimeError(f"no compiler observed in {procs}")
                    if os.name == "nt" and args.lld_jobs and name == "skyforge" and kind == "edit":
                        if not (procs.get("rust-lld") or procs.get("lld-link")) or procs.get("link"):
                            raise RuntimeError(f"expected the bundled LLD linker in this wave: {procs}")
                    stage = "refork" if args.refork_peer and kind == "edit" else kind
                    if prime:
                        stage = f"prime_{kind}"
                    else:
                        samples.setdefault((name, stage), []).append(row)
                    print(json.dumps(dict(mode=name, project=project, kind=stage, round=wave, processes=procs,
                                          copies=len(trees), run_tests=args.run_tests, calls_ms=latencies,
                                          rustup_toolchain=env["RUSTUP_TOOLCHAIN"],
                                          cargo_profile=args.cargo_profile, resolve=args.resolve,
                                          prime_first=first, inherited_arenas=env.get("MALLOC_ARENA_MAX"),
                                          share=args.share and prepared, objects=sharing,
                                          workers=(args.workers or "auto") if name == "skyforge" else (
                                              "auto" if prepared else None),
                                          body=args.body, logic=args.logic, mask=args.mask,
                                          cargo_default_jobs=args.cargo_default_jobs,
                                          scope_memory_mib=args.scope_memory_mib,
                                          outline=args.outline and name == "skyforge",
                                          scalar=args.scalar and name == "skyforge",
                                          literal_data=args.literal_data and name == "skyforge",
                                          trim_mode=args.trim_mode if name == "skyforge" else None,
                                          arenas=args.arenas if name == "skyforge" else None,
                                          whole_driver=args.whole_driver and name == "skyforge",
                                          backend_jobs=args.backend_jobs if name == "skyforge" else None,
                                          lld_jobs=args.lld_jobs if name == "skyforge" else None,
                                          cpus=args.cpus, frontend=args.frontend and name == "skyforge",
                                          gnu_tools=args.gnu_tools and name == "skyforge",
                                          split_runtime=args.split_runtime and name == "skyforge",
                                          green=args.green and name == "skyforge",
                                          disable_visible_paths=args.no_visible_paths and name == "skyforge",
                                          typed_queries=args.typed_queries and name == "skyforge",
                                          imports=args.imports and name == "skyforge",
                                          checkpoint=args.checkpoint and name == "skyforge",
                                          development=development, capture_tests=args.capture_tests and name == "skyforge",
                                          relative_archives=environments[name].get("SKYFORGE_RELATIVE_ARCHIVES"),
                                          registry_debug=environments[name].get("SKYFORGE_REGISTRY_DEBUG"),
                                          **{k: round(v, 3) for k, v in row.items()})), flush=True)
                if not args.run_tests:
                    for tree in trees:
                        verify_project(tree, environments[name], project, prepared, development,
                                       name == "skyforge" and args.split_runtime)
        for (name, kind), rows in samples.items():
            result = {k: round(median(r[k] for r in rows), 3) for k in rows[0]}
            print(json.dumps(dict(mode=name, kind=kind, cargo_profile=args.cargo_profile, resolve=args.resolve, median=result)), flush=True)
        if args.linux_cgroup:
            # Keep both scopes alive past the idle deadline so that the
            # kernel can distinguish surviving file charges from workers.
            # Capture both arms before either reaches its idle deadline.
            with ThreadPoolExecutor(max_workers=len(observers)) as readers:
                pending = {name: readers.submit(caller.wait_for_shutdown)
                           for name, (caller, _) in observers.items()}
                for name, idle in pending.items():
                    observed = idle.result()
                    if args.compare_skyforge and observed["idle_processes"] < args.copies:
                        raise RuntimeError(f"{name} lost its prepared hosts before shutdown")
                    print(json.dumps(dict(mode=name, kind="shutdown", **observed)), flush=True)
    finally:
        scopes.close()
        for caller, proc in observers.values():
            if proc is None:
                continue
            with caller:
                if proc.is_alive():
                    caller.send(False)
            proc.join(5)
        if not args.linux_cgroup:
            time.sleep(11)  # release mapped files after the automatic host expires


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"] and sys.platform == "linux":
        from profile_scope import worker
        worker(measure)
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    fixtures = parser.add_mutually_exclusive_group(required=True)
    fixtures.add_argument("--itoa", type=Path)
    edit = parser.add_mutually_exclusive_group()
    edit.add_argument("--mask", action="store_true", help="edit a mask on a byte of the itoa result")
    edit.add_argument("--logic", action="store_true", help="change arithmetic on runtime bytes in the itoa probe")
    edit.add_argument("--body", action="store_true", help="edit slice bounds in the itoa probe")
    parser.add_argument("--cargo-default-jobs", action="store_true",
                        help="leave Cargo's own job count unset in both arms")
    fixtures.add_argument("--fixture", type=Path, help="a pinned regex or ripgrep scaling fixture")
    parser.add_argument("--resolve", action="store_true",
                        help="let Cargo resolve and update the lockfile offline on each fixture request")
    parser.add_argument("--cargo-profile", choices=("release", "test"), default="release",
                        help="run a fixture with --release or Cargo's ordinary test profile")
    parser.add_argument("--rounds", type=int, default=4, choices=range(1, 5))
    parser.add_argument("--proxy", action="store_true")
    parser.add_argument("--compare-skyforge", action="store_true",
                        help="alternate the selected Skyforge options against a separate default Skyforge session")
    parser.add_argument("--refork-peer", action="store_true",
                        help="re-seed only the peer test history from the baseline before each measured edit")
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument("--compare-archives", action="store_true",
                            help="alternate absolute and relative static archive inputs in two Linux sessions")
    comparison.add_argument("--compare-registry-debug", action="store_true",
                            help="compare registry reuse for dependencies with embedded DWARF on Linux")
    parser.add_argument("--capture-tests", action="store_true",
                        help="isolate test output when the dependency graph includes procedural macros")
    parser.add_argument("--prime-edit", action="store_true",
                        help="log an extra pair of edits after setup, excluded from medians")
    parser.add_argument("--prime-first", choices=("cargo", "skyforge", "control"),
                        help="choose the first arm to populate the OS page cache during setup")
    workers = parser.add_mutually_exclusive_group()
    workers.add_argument("--two", dest="workers", action="store_const", const="2", help="two workers per checkout")
    workers.add_argument("--one", dest="workers", action="store_const", const="1", help="one worker per checkout")
    workers.add_argument("--fresh", dest="workers", action="store_const", const="0", help="one-shot compilers")
    trim = parser.add_mutually_exclusive_group()
    trim.add_argument("--trim", dest="trim_mode", action="store_const", const="1",
                      help="trim the worker heap only after requests")
    trim.add_argument("--untrimmed", dest="trim_mode", action="store_const", const="0",
                      help="disable worker heap reclamation")
    trim.add_argument("--prelink-trim", dest="trim_mode", action="store_const", const="link",
                      help="trim both before executable linking and after every request")
    arenas = parser.add_mutually_exclusive_group()
    arenas.add_argument("--single-arena", dest="arenas", action="store_const", const="1",
                        help="limit glibc arenas inside rustc workers")
    arenas.add_argument("--system-arenas", dest="arenas", action="store_const", const="0",
                        help="leave glibc worker arenas alone")
    parser.add_argument("--backend-jobs", type=int, choices=(1, 2), help="cap rustc codegen jobs")
    parser.add_argument("--lld-jobs", type=int, choices=(1, 2), help="cap rust-lld jobs and select rust-lld on MSVC")
    parser.add_argument("--copies", type=int, choices=[1, 2], default=1,
                        help="prime separately, then measure simultaneous divergent edits")
    parser.add_argument("--run-tests", action="store_true", help="include the 11 tests in every timed command")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--frontend", action="store_true", help="seed from a shared rustc query store")
    group.add_argument("--share", action="store_true", help="combine private histories and persistent sessions")
    parser.add_argument("--cpus", type=int, nargs="+", help="limit both arms to the same logical CPUs")
    parser.add_argument("--launcher", type=Path, default=FOLDER / ("skyforge" + SUFFIX))
    parser.add_argument("--checkpoint", action="store_true", help="use every third full save on the native driver")
    parser.add_argument("--development", choices=("slots", "retained"), help="select an MSVC development link preset")
    parser.add_argument("--hash-driver", action="store_true", help="reread the driver for every command")
    parser.add_argument("--whole-driver", action="store_true", help="hash the pinned driver in one buffer")
    parser.add_argument("--linux-cgroup", action="store_true", help="measure separate systemd user scopes")
    parser.add_argument("--scope-memory-mib", type=int, help="bound each Linux scope and disable swap in it")
    parser.add_argument("--gnu-tools", action="store_true", help="use host binutils for the Linux test link")
    parser.add_argument("--split-runtime", action="store_true", help="enable the prepared Linux test runtime")
    parser.add_argument("--typed-queries", action="store_true", help="reuse typed rustc instance selections")
    parser.add_argument("--green", action="store_true", help="recover checked trait predicates")
    parser.add_argument("--map-peaks", action="store_true",
                        help="diagnose anonymous mappings at sampled cgroup highs (perturbs timings)")
    parser.add_argument("--no-visible-paths", action="store_true", help="disable diagnostic path reuse")
    outline = parser.add_mutually_exclusive_group()
    outline.add_argument("--outline", action="store_true", help="reduce cross-crate inlining in local libraries")
    outline.add_argument("--scalar", action="store_true", help="outline verified integer operations")
    parser.add_argument("--literal-data", action="store_true", help="store returned text and eligible slice bounds in the defining library")
    parser.add_argument("--imports", action="store_true", help="co-locate a generic definition with its sole importer")
    args = parser.parse_args()
    if (args.body or args.logic or args.mask) and not args.itoa:
        parser.error("--body, --logic and --mask require --itoa")
    if args.refork_peer and not (args.compare_archives and args.copies == 2 and args.prime_edit):
        parser.error("--refork-peer requires --compare-archives --copies 2 --prime-edit")
    if args.compare_archives or args.compare_registry_debug:
        if not args.linux_cgroup or not args.fixture:
            parser.error("archive and registry comparisons require --linux-cgroup and --fixture")
        args.compare_skyforge = True
    if args.compare_skyforge and (not args.share or args.run_tests):
        parser.error("--compare-skyforge requires --share with separate correctness checks")
    if (args.prime_first == "cargo" and args.compare_skyforge) or (
            args.prime_first == "control" and not args.compare_skyforge):
        parser.error("--prime-first must name a measured arm")
    if args.cargo_default_jobs and (not args.cpus or len(args.cpus) > 2):
        parser.error("--cargo-default-jobs requires one or two explicit CPUs")
    if args.scope_memory_mib is not None and (not args.linux_cgroup or args.scope_memory_mib < 1):
        parser.error("--scope-memory-mib requires --linux-cgroup and a positive limit")
    if args.linux_cgroup:
        if sys.platform != "linux" or not shutil.which("systemd-run"):
            parser.error("--linux-cgroup needs systemd-run on Linux")
    elif os.name != "nt" or args.gnu_tools or args.split_runtime or args.map_peaks:
        parser.error("use --linux-cgroup on Linux, or Windows Jobs on Windows")
    if args.split_runtime and args.run_tests:
        parser.error("use --no-run with a separate test runtime dependency check")
    if args.workers == "0" and (args.trim_mode is not None or args.arenas is not None):
        parser.error("one-shot workers cannot be tuned")
    if (args.arenas is not None or args.whole_driver) and not args.linux_cgroup:
        parser.error("GNU heap controls need --linux-cgroup")
    if args.resolve and (not args.fixture or args.refork_peer):
        parser.error("--resolve requires --fixture without --refork-peer")
    if args.cargo_profile == "test" and (not args.fixture or args.development or args.refork_peer):
        parser.error("the test profile requires --fixture without MSVC presets or --refork-peer")
    if args.fixture and args.run_tests:
        parser.error("medium fixtures use --no-run and a separate runtime oracle")
    if (args.checkpoint or args.development) and not args.launcher.with_name("skyforge-native-session-v1").is_file():
        parser.error("checkpoint and development experiments need a --bitcode build")
    if args.development and args.lld_jobs:
        parser.error("incremental MSVC links require LINK")
    if args.development and (args.checkpoint or args.run_tests):
        parser.error("development link measurement needs the preset's checkpoint interval and --no-run oracle")
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        profile(Path(tmp), args)
