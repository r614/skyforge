"""Time two cold, divergent compilers with a shared native baseline."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
from statistics import median
import subprocess
import tempfile
import threading
import time

from check_frontend_flight import source
from check_persistent import FOLDER, SUFFIX, environment, products, run
from compare import port
from profile_edit import limit_cpus, numbers


def wave(pool, opts, env, root, step, variant):
    early = opts.metadata or variant
    metadata = opts.metadata and variant
    store = root / "cache"
    trees = [root / str(i) for i in range(2)]
    start = threading.Barrier(3, timeout=15)
    for i, tree in enumerate(trees):
        (tree / "target").mkdir(parents=True)
        (tree / "lib.rs").write_text(source(opts.functions, i, True, "test"))

    def build(i, tree):
        settings = dict(env, CARGO_MANIFEST_DIR=str(tree), SKYFORGE_BUILD=str(i), TREE=str(i),
                        SKYFORGE_INTERNAL_SOURCE=str(tree), SKYFORGE_INTERNAL_STORE=str(store),
                        SKYFORGE_INTERNAL_ROOTS=os.pathsep.join(map(str, trees)),
                        SKYFORGE_EARLY_BASELINE=str(int(early)), SKYFORGE_LINK_METADATA=str(int(metadata)))
        target = tree / "target"
        args = [opts.driver, "--test", "lib.rs", "--crate-name", "twin", "--emit=link",
                "-C", "incremental=" + str(target / "incremental"), "-C", "metadata=twin",
                "-C", "extra-filename=-1234567890abcdef", "-C", "codegen-units=8",
                "-C", "opt-level=2", "--out-dir", target]
        start.wait()
        ms, log = run(args, tree, settings)
        return ms, log

    pending = [pool.submit(build, *pair) for pair in enumerate(trees)]
    before = time.monotonic()
    start.wait()
    results = [f.result() for f in pending]
    wall = round(1000 * (time.monotonic() - before), 2)
    logs = [log for _, log in results]
    combined = "\n".join(logs)
    assert combined.count("source=producer") == combined.count("source=baseline") == 1, combined
    producer, = [i for i, log in enumerate(logs) if "source=producer" in log]
    leader, follower = logs[producer], logs[1 - producer]
    assert ("baseline prelink=1" in leader) == early and "baseline prelink=" not in follower, combined
    assert combined.count("backend phase_slot=1") == 2, combined
    for i, tree in enumerate(trees):
        run([tree / "target" / ("twin-1234567890abcdef" + SUFFIX)], tree, dict(env, EXPECTED=str(i)))
    base, = store.glob("unit-*/base-cwd-v1/twin-*")
    baseline = products(base, metadata=True)
    frames = ["dep-graph.bin", "query-cache.bin"]
    frame_bytes = sum(next(base.glob("s-*/" + n)).stat().st_size for n in frames)
    linked_frames = 0
    retained = []
    for private in base.parent.parent.glob("*.cwd-v1/twin-*"):
        fork = products(private, metadata=True)
        linked_frames += sum(fork.get(n) == baseline[n] for n in frames)
        retained.append(sum(n.endswith(".o") and baseline.get(n) == stamp
                            for n, stamp in fork.items()))
    assert linked_frames == (len(frames) if metadata else 0), (linked_frames, combined)
    assert len(retained) == 2 and min(retained) > 0, (retained, combined)

    def one(log, name):
        (value,) = numbers(log, name)
        return value

    cpu = sum(one(log, k + "_end_us") - one(log, k + "_start_us")
              for log in logs for k in ("user", "kernel"))
    checks = [numbers(log, "typeck_runs")[-1] for log in (leader, follower)]
    assert checks[1] < checks[0], (checks, combined)
    return dict(early=early, metadata=metadata, iteration=step, functions=opts.functions, wall_ms=wall,
                linked_frames=linked_frames, frame_bytes=frame_bytes,
                compiler_cpu_ms=cpu / 1000, typeck=checks, baseline_objects=min(retained),
                publish_us=one(leader, "publish_us") if early else None,
                admission_us=one(follower, "admission_us"), link_us=one(leader, "link_us"),
                processes_ms=[ms for ms, _ in results])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, default=FOLDER / ("skyforge-rustc" + SUFFIX))
    parser.add_argument("--cpus", nargs="+", type=int)
    parser.add_argument("--rounds", type=int, choices=range(1, 5), default=2)
    parser.add_argument("--functions", type=int, default=48)
    parser.add_argument("--metadata", action="store_true", help="vary frame links with early release fixed")
    opts = parser.parse_args()
    if not 16 <= opts.functions <= 256:
        parser.error("use 16..256 functions")
    opts.driver = opts.driver.resolve(strict=True)
    limit_cpus(opts.cpus)
    env = dict(environment(), SKYFORGE_SESSION_DRIVER="1", SKYFORGE_NATIVE_SCHEDULE="1",
               SKYFORGE_INTERNAL_SESSION_SHARE="1", SKYFORGE_PORT=str(port()),
               SKYFORGE_JOBS="2", SKYFORGE_LINK_JOBS="1", SKYFORGE_BACKEND_JOBS="1",
               CARGO_PRIMARY_PACKAGE="1", CARGO_CRATE_NAME="twin")
    rows = []
    # Neither arm pays for launching the broker. Do not touch a user's broker.
    with subprocess.Popen([opts.driver.with_name("skyforge" + SUFFIX), "--skyforge-broker"],
                          env=env, stdin=subprocess.DEVNULL) as broker:
        try:
            for _ in range(30):
                if broker.poll() is not None:
                    raise RuntimeError("broker exited before admission")
                try:
                    with socket.create_connection(("127.0.0.1", int(env["SKYFORGE_PORT"])), .1):
                        break
                except OSError:
                    time.sleep(.02)
            else:
                raise RuntimeError("no broker")
            with ThreadPoolExecutor(2) as pool:
                for i in range(opts.rounds):
                    for variant in ([False, True] if i % 2 == 0 else [True, False]):
                        with tempfile.TemporaryDirectory() as tmp:
                            row = wave(pool, opts, env, Path(tmp), i, variant)
                            rows.append(row)
                            print(json.dumps(row), flush=True)
        finally:
            if broker.poll() is None:
                broker.terminate()
    axis = "metadata" if opts.metadata else "early"
    for variant in (False, True):
        fields = ["wall_ms", "compiler_cpu_ms", "admission_us", "link_us"]
        if opts.metadata:
            fields.extend(["publish_us", "frame_bytes"])
        summary = {k: median(r[k] for r in rows if r[axis] == variant) for k in fields}
        print(json.dumps({axis: variant, "median": summary}))


if __name__ == "__main__":
    main()
