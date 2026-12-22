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

from check_persistent import FOLDER, SUFFIX, cargo, environment, run
from profile_edit import limit_cpus, numbers


def source(count, value, optimized, kind):
    attribute = "#[inline(never)]" if optimized else ""
    bodies = "".join(f"""
{attribute}
pub fn f{i}(s: &[Option<u32>]) -> u32 {{
    s.iter().filter_map(|v| *v).fold({i}, |a, x| a.wrapping_add(x))
}}
""" for i in range(count))
    # Exercise all bodies so LLVM has useful work left after submission.
    uses = ""
    if optimized:
        calls = ", ".join(f"f{i}(data)" for i in range(count))
        uses = f"""
    let data = std::hint::black_box(&[Some(2), None, Some(4)]);
    assert_eq!([{calls}].iter().sum::<u32>(), {sum(range(count)) + 6 * count});"""
    entry = {"test": "#[test] fn check()", "lib": "pub fn check()", "bin": "fn main()"}[kind]
    return bodies + f"""
fn changed() -> usize {{ {value} }}
{entry} {{
    let expected: usize = std::env::var("EXPECTED").unwrap().parse().unwrap();
    assert_eq!(changed(), expected);
    assert_eq!(env!("TREE"), expected.to_string());
    assert_eq!(f7(&[Some(2), None, Some(4)]), 13);
    {uses}
}}
"""


def wave(pool, driver, root, opts, mode, iteration):
    trees = [root / str(i) for i in range(2)]
    contexts = []
    for i, tree in enumerate(trees):
        (tree / "target").mkdir(parents=True)
        (tree / "lib.rs").write_text(source(opts.functions, i, opts.optimized, opts.kind))
        store = root / "queries"
        if mode == "off":
            # Even a non-waiting compiler can find a peer's result during
            # parsing. The independent control needs separate stores.
            store /= str(i)
        child = dict(opts.env, SKYFORGE_FRONTEND_DIR=str(store),
                     SKYFORGE_FRONTEND_WAIT_MS=str(opts.wait_ms if mode != "off" else 0),
                     SKYFORGE_FRONTEND_HANDOFF=mode,
                     CARGO_PRIMARY_PACKAGE="1", CARGO_CRATE_NAME="twin", TREE=str(i))
        contexts.append(child)
    kind = ["--test"] if opts.kind == "test" else ["--crate-type", opts.kind]
    command = [driver, *kind, "lib.rs", "--crate-name", "twin",
               "-Cincremental=target/frontend-v1/unit", "-Cmetadata=twin",
               "-Ccodegen-units=8" if opts.optimized else "-Ccodegen-units=1", "--out-dir", "target"]
    if opts.optimized:
        command.append("-Copt-level=2")
    if not opts.link:
        command.append("--emit=metadata")
    elif opts.kind == "lib":
        command.append("--emit=metadata,link")
    if opts.argfile:
        argfile = root / "cargo-argfile.frontend"
        argfile.write_text("".join(s + "\n" for s in command[1:]), encoding="utf-8")
        command = [driver, "@" + str(argfile)]
        for child in contexts:
            child.update(TMP=str(root), TEMP=str(root), TMPDIR=str(root))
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
        if opts.link and mode != "late":
            assert f"handoff={mode}" in combined, combined
            if mode == "prejoin":
                leader, = [log for _, log in results if "flight=producer" in log]
                assert leader.index("handoff=prejoin") < leader.index("backend join_us="), leader
        if opts.wait_ms == 2000:
            assert "flight=released" in combined and hits == 1, combined
            assert totals[0] < 2 * opts.functions, totals
    else:
        assert "flight=" not in combined and hits == 0, combined
    if opts.link:
        for i, tree in enumerate(trees):
            if opts.kind == "lib":
                # Never substitute a cached executable. Stock rustc has to
                # be able to consume the rlib produced by each compiler.
                compiler = cargo(opts.env).with_name("rustc" + SUFFIX)
                (tree / "main.rs").write_text("extern crate twin; fn main() { twin::check() }")
                run([compiler, "main.rs", "--extern", "twin=target/libtwin.rlib", "-o",
                     "target/twin" + SUFFIX], tree, opts.env)
            run([tree / "target" / ("twin" + SUFFIX)], tree, dict(opts.env, EXPECTED=str(i)))
    if mode in ("prelink", "prejoin") and iteration == 0:
        # A warm private history must take precedence even in the presence
        # of a published checkpoint. A bad edit must still fail typeck.
        path = trees[1] / "lib.rs"
        path.write_text(path.read_text().replace("-> usize { 1 }", "-> usize { false }"))
        _, bad = run(command, trees[1], contexts[1], success=False)
        assert "E0308" in bad and "flight=" not in bad and "semantic restored" not in bad, bad
        if opts.argfile:
            # A bad frame should fail inspection before rustc's trusted
            # decoder runs. Replace the link, never the compiler's inode.
            query, = (root / "queries").rglob("query-cache.bin")
            broken = root / "truncated"
            broken.write_bytes(query.read_bytes()[:44])
            broken.replace(query)
            third = root / "3"
            (third / "target").mkdir(parents=True)
            (third / "lib.rs").write_bytes((trees[0] / "lib.rs").read_bytes())
            _, failed = run(command, third, contexts[0])
            assert "semantic restore failed" in failed and "semantic restored" not in failed, failed
            fourth = root / "4"
            (fourth / "target").mkdir(parents=True)
            (fourth / "lib.rs").write_bytes((trees[1] / "lib.rs").read_bytes().replace(
                b"-> usize { false }", b"-> usize { 1 }"))
            _, recovered = run(command, fourth, contexts[1])
            assert "semantic restored=1 recovery=1" in recovered, recovered
            if opts.link and opts.kind != "lib":
                run([fourth / "target" / ("twin" + SUFFIX)], fourth, dict(opts.env, EXPECTED="1"))
    files = [p.name for p in (root / "queries").rglob("*") if p.is_file()]
    assert all(name.endswith(".lock") or name in ("query-cache.bin", "dep-graph.bin") for name in files)
    return dict(mode=mode, iteration=iteration, kind=opts.kind, link=opts.link, argfile=opts.argfile,
                optimized=opts.optimized, functions=opts.functions,
                wait_ms=opts.wait_ms if mode != "off" else 0, wall_ms=wall,
                processes_ms=[ms for ms, _ in results], compiler_cpu_ms=cpu / 1000,
                waits_us=numbers(combined, "wait_us"), publish_us=numbers(combined, "publish_us"),
                join_us=numbers(combined, "join_us"), restores=hits, typeck=totals[0],
                borrowck=totals[1], local_mir=totals[2])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", default=FOLDER / ("skyforge-rustc" + SUFFIX), type=Path)
    parser.add_argument("--cpus", type=int, nargs="+")
    parser.add_argument("--rounds", type=int, choices=range(1, 5), default=2)
    parser.add_argument("--wait-ms", type=int, default=2000)
    parser.add_argument("--functions", type=int, default=128)
    parser.add_argument("--link", action="store_true")
    parser.add_argument("--kind", choices=("test", "lib", "bin"), default="test")
    parser.add_argument("--argfile", action="store_true", help="exercise Cargo response files and a damaged query frame")
    parser.add_argument("--optimized", action="store_true", help="generate and check all function bodies at opt-level 2")
    controls = parser.add_mutually_exclusive_group()
    controls.add_argument("--late-control", action="store_true", help="compare to publishing after the link")
    controls.add_argument("--prelink-control", action="store_true", help="compare to publication before linking")
    parser.add_argument("--prejoin", action="store_true", help="offer the closed query pair while LLVM runs")
    opts = parser.parse_args()
    if opts.optimized and not opts.link:
        parser.error("--optimized needs --link")
    if not 16 <= opts.functions <= 640 or not 1 <= opts.wait_ms <= 2000:
        parser.error("use 16..640 functions and a wait of 1..2000 ms")
    limit_cpus(opts.cpus)
    opts.env = dict(environment(), SKYFORGE_SESSION_DRIVER="1", SKYFORGE_IN_COMPILER="1")
    if opts.optimized:
        opts.env["SKYFORGE_BACKEND_JOBS"] = "2"
    rows = []
    if opts.prelink_control and not opts.prejoin:
        parser.error("--prelink-control needs --prejoin")
    order = ["prelink" if opts.prelink_control else "late" if opts.late_control else "off",
             "prejoin" if opts.prejoin else "prelink"]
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
