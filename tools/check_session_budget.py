"""Measure the last warm checkout with existing hosts. Run one build at a time."""
import argparse
from contextlib import ExitStack
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, environment, itoa, verify_itoa
from compare import port
from profile_edit import limit_cpus
from profile_processes import measure


def observer(stack, name, settings, cmd, trees, memory_mib=None):
    if sys.platform == "linux":
        from profile_scope import Observer
        return Observer(stack, name, settings, cmd, trees, 60, memory_mib=memory_mib)
    ctx = multiprocessing.get_context("spawn")
    caller, child = ctx.Pipe()
    process = ctx.Process(target=measure, args=(child, cmd, trees, settings, 60))
    process.start()
    child.close()

    def stop():
        with caller:
            if process.is_alive():
                caller.send(False)
        process.join(5)
        assert process.exitcode == 0, process.exitcode

    stack.callback(stop)
    return caller


def probe(root, opts, mode):
    total = 2 if opts.compact else 3
    last = total - 1
    trees = [root / f"copy-{i}" for i in range(total)]
    home = root / "home"
    state = home / ".skyforge/sessions-v2"
    prepare = []
    for tree in trees:
        tree.mkdir()
        prepare.append(itoa(tree, opts.itoa.resolve(), logic=True))
    shutil.copytree(opts.itoa / "home/registry/index", home / "registry/index")
    env = dict(environment(), SKYFORGE_PORT=str(port()), CARGO_HOME=str(home),
               SKYFORGE_JOBS="1", RUST_TEST_THREADS="1", CARGO_INCREMENTAL="1",
               SKYFORGE_COPIES=os.pathsep.join(map(str, trees)))
    env.pop("SKYFORGE_TRACE")
    env.pop("SKYFORGE_RUSTC_WORKERS")
    env.setdefault("RUSTUP_HOME", str(Path.home() / ".rustup"))
    env["LOCALAPPDATA" if os.name == "nt" else "HOME"] = str(home)
    if opts.compact:
        # More Cargo jobs than CPUs must not cause the executor to
        # reserve more idle workers than the launcher's estimate.
        env["CARGO_BUILD_JOBS"] = "3"
    if mode == "limited":
        env["SKYFORGE_SESSION_LIMIT"] = str(last)
    command = [opts.launcher.resolve(strict=True), "share", "test", "--release", "--frozen",
               "--test", "test", "--no-run"]
    with ExitStack() as stack:
        caller = observer(stack, mode, env, command, trees, 3072 if opts.compact else None)
        expected = last if mode == "limited" else total
        hosts = set()

        def submit(i, kind, n):
            caller.send(i + 1)
            if not caller.poll(75):
                raise TimeoutError("serial build did not finish")
            row, procs, calls = caller.recv()
            assert len(calls) == 1
            current = set(state.glob("*/alive"))
            assert len(current) == min(i + 1, expected) and hosts <= current, (
                "unexpected live host count, check the available memory and user session budget", len(current))
            if opts.compact:
                assert all(marker.read_bytes() == b"\x01" for marker in current)
            hosts.update(current)
            print(json.dumps(dict(mode=mode, copy=i, round=n, kind=kind, hosts=len(current),
                                  cpus=opts.cpus, processes=procs,
                                  **{k: round(v, 3) for k, v in row.items()})), flush=True)
            if kind != "unchanged":
                verify_itoa(trees[i], env, True)
            if kind == "quiet" and any(label.startswith("rustc/") for label in procs):
                raise RuntimeError(f"expected the three idle compilers to have exited, saw {procs}")

        for i, change in enumerate(prepare):
            change(i)
            submit(i, "setup", 0)
        for n in range(1, opts.rounds + 1):
            prepare[last](n + 2)
            submit(last, "edit", n)
            submit(last, "unchanged", n)
        if mode == "auto" and not opts.compact:
            # Longer than the compiler-only deadline, shorter than the
            # host deadline. The next clean request still has its graph.
            time.sleep(3)
            submit(last, "quiet", opts.rounds + 1)
            prepare[last](opts.rounds + 3)
            submit(last, "restart", opts.rounds + 1)
        if sys.platform == "linux":
            idle = caller.wait_for_shutdown()
            if opts.compact:
                assert idle["limit_events"] == idle["oom_kills"] == 0
        else:
            deadline = time.monotonic() + 16
            while any(state.glob("*/alive")) and time.monotonic() < deadline:
                time.sleep(.1)
            idle = {}
        assert not any(state.glob("*/alive"))
        print(json.dumps(dict(mode=mode, kind="shutdown", hosts=0, **idle)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--itoa", type=Path, required=True)
    parser.add_argument("--launcher", type=Path, default=FOLDER / ("skyforge" + SUFFIX))
    parser.add_argument("--cpus", type=int, nargs="+", required=True)
    parser.add_argument("--rounds", type=int, choices=(2, 4), default=4)
    parser.add_argument("--first", choices=("limited", "auto"), default="limited")
    parser.add_argument("--compact", action="store_true",
                        help="test two checkouts under a 3 GiB GNU/Linux limit with three Cargo jobs")
    args = parser.parse_args()
    if args.compact and sys.platform != "linux":
        parser.error("--compact requires GNU/Linux with cgroup v2")
    if not 1 <= len(args.cpus) <= 2 or (os.name != "nt" and sys.platform != "linux"):
        parser.error("use one or two CPUs on Linux with systemd or on Windows")
    limit_cpus(args.cpus)
    for arm in (args.first, "auto" if args.first == "limited" else "limited"):
        with tempfile.TemporaryDirectory() as tmp:
            probe(Path(tmp), args, arm)
