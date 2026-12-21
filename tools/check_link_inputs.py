"""Scoped MSVC ThinLTO link-input check on a disposable itoa fixture."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import re
from statistics import median
import tempfile

from check_persistent import ROOT, environment, itoa, products, verify_itoa
from phase_costs import MARKS, parse, parse_tasks
from profile_edit import limit_cpus
from session_bench import Session


def probe(root, args):
    cases = {}
    command = ["cargo", "test", "--release", "--frozen", "--test", "test", "--no-run"]
    results = []
    with ExitStack() as stack:
        for mode in ("overlap", "borrow"):
            tree = root / mode
            tree.mkdir()
            env = dict(environment(), SKYFORGE_RUSTC_WORKERS="2", SKYFORGE_SESSION_TRACE="1",
                       CARGO_INCREMENTAL="1", SKYFORGE_BATCH_CGU=mode,
                       SKYFORGE_PHASE_PROFILE="1", SKYFORGE_INPUT_IO="detail")
            env.pop("SKYFORGE_TRACE")
            if args.checkpoint:
                env.update(SKYFORGE_GRAPH_WRITES="checkpoint", SKYFORGE_BORROW_BITCODE="1",
                           SKYFORGE_CHECKPOINT_INTERVAL="3")
            session = Session("scheduled", launcher=args.launcher.resolve())
            stack.callback(session.close)
            cases[mode] = tree, itoa(tree, args.itoa.resolve()), env, session
        previous = {}
        for n in range(7):
            for mode in list(cases) if n % 2 else reversed(cases):
                tree, edit, env, session = cases[mode]
                edit(n)
                elapsed, log, _ = session.run(tree, env, command)
                verify_itoa(tree, env, True)
                unit, = (tree / "target").glob("**/incremental/test-*")
                current = products(unit)
                # Any files still in the checkout must be compiler-owned
                # incremental products, never leaked object temporaries.
                assert not [p.name for p in (tree / "target").rglob("*.o")
                            if "incremental" not in p.relative_to(tree).parts], log
                prior = previous.get(mode)
                previous[mode] = current
                if not n:
                    continue
                assert session.events["graph_hit"] == 1 and session.events["reused"] == 2, log
                stats = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", log)}
                count = stats["batched_cgus"]
                borrowed = stats.get("borrowed_objects", 0)
                step = stats.get("checkpoint_step", 0)
                links = stats["object_links"]
                assert borrowed == (count if mode == "borrow" else 0), log
                assert links == count * (1 if step else 2) - borrowed, log
                assert not stats["copied_objects"] and not stats["alias_links"], log
                if step:
                    assert current == prior
                else:
                    kept = sum(name.endswith(".o") and prior.get(name) == value
                               for name, value in current.items())
                    assert kept == count, (kept, count)
                profile = parse(log)
                if args.cpus:
                    assert {p["core"] for p in profile.values()} <= set(args.cpus)
                phases = {b: (profile[b]["us"] - profile[a]["us"]) / 1000
                          for a, b in zip(MARKS, MARKS[1:])}
                tasks = parse_tasks(log)
                work = [t for t in tasks if t["kind"] == "materialize"]
                assert sum(t["units"] for t in work) == count
                span = max(t["end"] for t in work) - min(t["start"] for t in work)
                row = dict(mode=mode, edit=n, step=step, selected=count, links=links,
                           borrowed=borrowed, wall_ms=elapsed / 1000, materialize_ms=span / 1000,
                           optimize=sum(t["units"] for t in tasks if t["kind"] == "optimize"),
                           phases_ms=phases)
                results.append(row)
                print(json.dumps(row), flush=True)
    for mode in cases:
        rows = [r for r in results if r["mode"] == mode]
        assert not args.checkpoint or {bool(r["step"]) for r in rows} == {False, True}
        print(json.dumps(dict(mode=mode, median_ms={
            k: median(r[k] for r in rows) for k in ("wall_ms", "materialize_ms")
        }, total_links=sum(r["links"] for r in rows))))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path, default=ROOT / "target/experiment/release/skyforge.exe")
    parser.add_argument("--itoa", type=Path, required=True)
    parser.add_argument("--checkpoint", action="store_true")
    parser.add_argument("--cpus", type=int, nargs="+", help="limit both arms to the same logical CPUs")
    args = parser.parse_args()
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        probe(Path(tmp), args)
