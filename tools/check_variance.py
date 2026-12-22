"""Exercise the pinned variance solver in fresh rustc processes without incremental state."""
import argparse
import json
from pathlib import Path
import random
import re
from statistics import median
import subprocess
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, cargo, environment, run
from profile_edit import limit_cpus


def source(count, body, *, order="forward", invariant=False):
    items = [f"pub struct V{i}<T>(pub *const V{i+1}<T>);" for i in range(count - 1)]
    items.append(f"pub struct V{count-1}<T>(pub *{'mut' if invariant else 'const'} T);")
    if order == "reverse":
        items.reverse()
    if order == "shuffled":
        random.Random(42).shuffle(items)
    return "\n".join([f'#![recursion_limit="{count * 4}"]', *items, """
pub struct Contra<T>(pub fn(T));
pub struct Both<T>(pub fn(T) -> T);
pub struct View<'a, T, const N: usize>(pub &'a [T; N]);
pub fn shorten<'a>(v: *const V0<&'static u8>, _: &'a ()) -> *const V0<&'a u8> { v }
pub fn extend<'a>(v: Contra<&'a u8>) -> Contra<&'static u8> { v }
""", f"pub fn changed(x: u32) -> u32 {{ x.wrapping_add({body}) }}\n"])


def handoff(root, opts, env):
    """Observe a proof before its producer exits, with no rustc graph or artifact sharing."""
    store = root / "overlap"
    settings = dict(env, SKYFORGE_VARIANCE="audit", SKYFORGE_FRONTEND_DIR=str(store),
                    SKYFORGE_BACKEND_JOBS="1")
    args = [opts.driver.resolve(), "--crate-name", "handoff", "--edition=2021",
            "--crate-type=rlib", "--emit=metadata,link", "-Copt-level=2", "-Ccodegen-units=1", "lib.rs"]
    # Give LLVM real work after the proof becomes visible. Never delay
    # either compiler artificially. Keep these runs outside the medians.
    tail = "".join(f"""
#[inline(never)] pub fn fold{i}(s: &[u32]) -> u32 {{
    s.iter().fold({i}, |a, x| a.wrapping_add(*x).rotate_left(7))
}}
""" for i in range(128))
    children = []
    try:
        for i, label in enumerate(("producer", "consumer")):
            tree = root / label
            tree.mkdir()
            (tree / "lib.rs").write_text(source(opts.count, i + 1) + tail)
            log = tree / "trace"
            with log.open("wb") as err:
                process = subprocess.Popen(args, cwd=tree, env=settings, stderr=err,
                                           stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            children.append((tree, process))
            deadline = time.monotonic() + 30
            while True:
                match = re.search(rb"skyforge: variance ([^\r\n]+)\n", log.read_bytes().replace(b"\r", b""))
                if match:
                    break
                if process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(log.read_text(errors="replace")[-1500:])
                time.sleep(.001)
            row = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", match[1].decode())}
            live = children[0][1].poll() is None
            print(json.dumps(dict(mode="audit", case="live-" + label, count=opts.count,
                                  producer_running=live, **row)), flush=True)
            assert row["accepted" if i else "published"]
            assert live, "producer exited before the handoff was observed"
        for i, (tree, process) in enumerate(children):
            if process.wait(timeout=30):
                raise RuntimeError((tree / "trace").read_text(errors="replace")[-1500:])
            (tree / "consumer.rs").write_text(
                f"extern crate handoff; fn main() {{ assert_eq!(handoff::changed(10), {11+i}); }}")
            run([cargo(env).with_name("rustc" + SUFFIX), "consumer.rs", "--extern",
                 "handoff=libhandoff.rlib"], tree, env)
            run([tree / ("consumer" + SUFFIX)], tree, env)
    finally:
        for _, process in children:
            if process.poll() is None:
                process.kill()
                process.wait()


def probe(root, opts):
    store = root / "shared"
    env = dict(environment(), SKYFORGE_IN_COMPILER="1", SKYFORGE_FRONTEND_DIR=str(store))
    stock = cargo(env).with_name("rustc" + SUFFIX)
    driver = opts.driver.resolve()
    runs = 0

    def compile_one(mode, label, text, valid=True):
        nonlocal runs
        runs += 1
        tree = root / str(runs)
        tree.mkdir()
        (tree / "lib.rs").write_text(text, encoding="ascii")
        compiler = stock if mode == "stock" else driver
        ms, log = run([compiler, "--crate-name", "variance_probe", "--edition=2021",
                       "--crate-type=lib", "--emit=metadata", "lib.rs"], tree,
                      dict(env, SKYFORGE_VARIANCE=mode), success=valid)
        if not valid:
            assert "lifetime may not live long enough" in log, log
        assert (tree / "libvariance_probe.rmeta").exists() == valid
        row = dict(mode=mode, case=label, count=opts.count, wall_ms=ms, valid=valid)
        if mode != "stock":
            report, = re.findall(r"skyforge: variance ([^\r\n]+)", log)
            row.update({k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", report)})
        print(json.dumps(row), flush=True)
        return row

    compile_one("stock", "valid", source(opts.count, 1))
    compile_one("stock", "invalid", source(opts.count, 2, invariant=True), False)
    first = compile_one("audit", "producer", source(opts.count, 3))
    assert first["published"] and not first["accepted"]
    slot, = [p for p in (store / "variance-v1").iterdir() if not p.suffix]
    proof = slot.read_bytes()
    assert len(proof) == first["bytes"] and len(proof) <= first["variables"] * 8
    peer = compile_one("audit", "peer", source(opts.count, 4))
    assert peer["accepted"] and peer["verified"] and not peer["worklist"]
    invalid = compile_one("audit", "changed_term", source(opts.count, 5, invariant=True), False)
    assert not invalid["accepted"]
    for label, damaged in [
            ("torn", proof[:-1]), ("bad_index", b"\xff" * 4 + proof[4:]),
            ("wrong_result", proof[:-4] + bytes([proof[-4] ^ 1]) + proof[-3:]),
            ("prefix", proof[:4]), ("oversize", bytes(first["variables"] * 8 + 4))]:
        slot.write_bytes(damaged)
        if label == "torn":
            slot.with_suffix(".pending").write_bytes(b"interrupted")
        checked = compile_one("audit", label, source(opts.count, runs))
        assert not checked["accepted"] and checked["published"]
        assert checked["passes"] <= 4
        assert not slot.with_suffix(".pending").exists()
    compile_one("audit", "shuffled", source(opts.count, 6, order="shuffled"))
    slot.write_bytes(proof)
    reverse = compile_one("audit", "reverse", source(opts.count, 7, order="reverse"))
    assert reverse["passes"] <= 2 and not reverse["bytes"]
    timings = {m: [] for m in ("stock", "local", "worklist", "share")}
    for i in range(opts.rounds):
        text = source(opts.count, i + 100)
        for mode in (list(timings) if i % 2 == 0 else reversed(timings)):
            row = compile_one(mode, f"edit-{i}", text)
            timings[mode].append(row)
            if mode == "share":
                assert row["accepted"] and row["evaluations"] == peer["evaluations"]
        assert timings["local"][-1]["evaluations"] > peer["evaluations"]
    for mode, rows in timings.items():
        keys = ("wall_ms", "solve_us", "evaluations")
        print(json.dumps(dict(mode=mode, median={k: median(row[k] for row in rows)
                                                for k in keys if k in rows[0]})))
    if opts.handoff:
        handoff(root, opts, env)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=256)
    parser.add_argument("--driver", type=Path, default=FOLDER / ("skyforge-rustc" + SUFFIX))
    parser.add_argument("--rounds", type=int, choices=range(1, 5), default=3)
    parser.add_argument("--handoff", action="store_true", help="also observe two overlapping processes")
    parser.add_argument("--cpus", type=int, nargs="+")
    args = parser.parse_args()
    if not 64 <= args.count <= 768:
        parser.error("use 64 to 768 declarations")
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        probe(Path(tmp), args)
