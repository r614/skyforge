"""Two concurrent cold test compilers. Only the shared frontend policy varies."""
from concurrent.futures import ThreadPoolExecutor
import argparse
import json
from pathlib import Path
import re
from statistics import median
import tempfile
import threading
import time

from check_persistent import FOLDER, SUFFIX, environment, run
from profile_edit import limit_cpus, numbers


def source(count, value):
    bodies = "".join(f"""
pub fn f{i}(s: &[Option<u32>]) -> u32 {{
    s.iter().filter_map(|v| *v).fold({i}, |a, x| a.wrapping_add(x))
}}
""" for i in range(count))
    return bodies + f"""
fn changed() -> usize {{ {value} }}
#[test]
fn check() {{
    let expected: usize = std::env::var("EXPECTED").unwrap().parse().unwrap();
    assert_eq!(changed(), expected);
    assert_eq!(env!("TREE"), expected.to_string());
    assert_eq!(f7(&[Some(2), None, Some(4)]), 13);
}}
"""


def wave(pool, driver, root, opts, mode, iteration):
    trees = [root / str(i) for i in range(2)]
    contexts = []
    for i, tree in enumerate(trees):
        (tree / "target").mkdir(parents=True)
        (tree / "lib.rs").write_text(source(opts.functions, i))
        child = dict(opts.env, SKYFORGE_FRONTEND_DIR=str(root / "queries"),
                     SKYFORGE_FRONTEND_WAIT_MS=str(opts.wait_ms if mode != "off" else 0),
                     SKYFORGE_FRONTEND_HANDOFF="late" if mode == "late" else "prelink",
                     TREE=str(i))
        contexts.append(child)
    command = [driver, "--test", "lib.rs", "--crate-name", "twin",
               "-Cincremental=target/frontend-v1/unit", "-Cmetadata=twin",
               "-Ccodegen-units=1", "--out-dir", "target"]
    if not opts.link:
        command.append("--emit=metadata")
    start = threading.Barrier(3, timeout=15)

    def compile_tree(tree, child):
        start.wait()
        return run(command, tree, child)

    pending = [pool.submit(compile_tree, *pair) for pair in zip(trees, contexts)]
    before = time.monotonic()
    start.wait()
    results = [future.result() for future in pending]
    wall = round(1000 * (time.monotonic() - before), 2)
    cpu = 0
    totals = [0] * 3
    hits = 0
    for ms, log in results:
        for kind in ("user", "kernel"):
            begin, = numbers(log, f"{kind}_start_us")
            end, = numbers(log, f"{kind}_end_us")
            cpu += end - begin
        counts = re.findall(r"typeck_runs=(\d+) borrowck_runs=(\d+) local_mir_runs=(\d+)", log)
        assert counts, log
        totals = [a + int(b) for a, b in zip(totals, counts[-1])]
        hits += int("semantic restored=1" in log)
    combined = "\n".join(log for _, log in results)
    if mode != "off":
        assert "flight=producer" in combined, combined
        if opts.link:
            assert ("handoff=prelink" in combined) == (mode == "join"), combined
        if opts.wait_ms == 2000:
            assert "flight=released" in combined and hits == 1, combined
            assert totals[0] < 2 * opts.functions, totals
    else:
        assert "flight=" not in combined
    if opts.link:
        for i, tree in enumerate(trees):
            run([tree / "target" / ("twin" + SUFFIX)], tree, dict(opts.env, EXPECTED=str(i)))
    if mode == "join" and iteration == 0:
        # A warm private history must take precedence even in the presence
        # of a published checkpoint. A bad edit must still fail typeck.
        path = trees[1] / "lib.rs"
        path.write_text(path.read_text().replace("-> usize { 1 }", "-> usize { false }"))
        _, bad = run(command, trees[1], contexts[1], success=False)
        assert "E0308" in bad and "flight=" not in bad and "semantic restored" not in bad, bad
    files = [p.name for p in (root / "queries").rglob("*") if p.is_file()]
    assert all(name.endswith(".lock") or name in ("query-cache.bin", "dep-graph.bin") for name in files)
    return dict(mode=mode, iteration=iteration, link=opts.link, functions=opts.functions,
                wait_ms=opts.wait_ms if mode != "off" else 0, wall_ms=wall,
                processes_ms=[ms for ms, _ in results], compiler_cpu_ms=cpu / 1000,
                waits_us=numbers(combined, "wait_us"), restores=hits, typeck=totals[0],
                borrowck=totals[1], local_mir=totals[2])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", default=FOLDER / ("skyforge-rustc" + SUFFIX), type=Path)
    parser.add_argument("--cpus", type=int, nargs="+")
    parser.add_argument("--rounds", type=int, choices=range(1, 5), default=2)
    parser.add_argument("--wait-ms", type=int, default=2000)
    parser.add_argument("--functions", type=int, default=128)
    parser.add_argument("--link", action="store_true")
    parser.add_argument("--late-control", action="store_true", help="compare to publishing after the link")
    opts = parser.parse_args()
    if not 16 <= opts.functions <= 640 or not 1 <= opts.wait_ms <= 2000:
        parser.error("use 16..640 functions and a wait of 1..2000 ms")
    limit_cpus(opts.cpus)
    opts.env = dict(environment(), SKYFORGE_SESSION_DRIVER="1", SKYFORGE_IN_COMPILER="1")
    rows = []
    order = ["late" if opts.late_control else "off", "join"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        for i in range(opts.rounds):
            for mode in (order if i % 2 == 0 else reversed(order)):
                with tempfile.TemporaryDirectory() as root:
                    row = wave(pool, opts.driver.resolve(), Path(root), opts, mode, i)
                    print(json.dumps(row), flush=True)
                    rows.append(row)
    for mode in order:
        fields = ("wall_ms", "compiler_cpu_ms", "typeck", "borrowck", "local_mir")
        summary = {key: median(r[key] for r in rows if r["mode"] == mode) for key in fields}
        print(json.dumps({"mode": mode, "median": summary}))


if __name__ == "__main__":
    main()
