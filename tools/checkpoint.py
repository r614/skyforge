"""Exercise semantic checkpoint publication, parallel restore and invalidation."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter_ns


def main(driver):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SKYFORGE_")}
    with tempfile.TemporaryDirectory(prefix="sf-query-") as tmp:
        cwd = Path(tmp)
        store = cwd / "store"
        env.update(SKYFORGE_TRACE="1", SKYFORGE_SEMANTIC_DIR=str(store))
        source = cwd / "lib.rs"
        bodies = "".join(
            f"pub fn f{i}(n: u32) -> u32 {{ (0..n).map(|j| j.wrapping_add({i})).sum() }}\n"
            for i in range(500))
        source.write_text(bodies + "pub fn edited() -> u32 { 1 }", encoding="ascii")

        def compile_one(label, use=True, fail=False, allow_miss=False):
            child = env.copy()
            if not use:
                child.pop("SKYFORGE_SEMANTIC_DIR")
            out = cwd / label
            out.mkdir(exist_ok=True)
            start = perf_counter_ns()
            p = subprocess.run([driver, "lib.rs", "--crate-name", "semantic", "--crate-type=lib",
                                "--emit=metadata", "-C", f"incremental={label}/inc", "--out-dir", label],
                               cwd=cwd, env=child, capture_output=True, text=True)
            wall = (perf_counter_ns() - start) // 1000
            if fail:
                if p.returncode == 0 or "mismatched types" not in p.stderr:
                    raise RuntimeError(p.stderr)
                return
            if p.returncode or ("failed:" in p.stderr and not allow_miss):
                raise RuntimeError(p.stderr)
            return dict(wall_us=wall, **{k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", p.stderr)})

        with ThreadPoolExecutor(2) as pool:
            published = list(pool.map(compile_one, ["base0", "base1"]))
        if sum(row.get("published", 0) for row in published) != 1:
            raise RuntimeError(published)

        def contents():
            return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in store.rglob("*") if p.is_file()}

        before = contents()
        if set(before) != {"query-cache.bin", "dep-graph.bin"}:
            raise RuntimeError(before)
        source.write_text(bodies + "pub fn edited() -> u32 { 2 }", encoding="ascii")
        with ThreadPoolExecutor(3) as pool:
            readers = list(pool.map(compile_one, ["r0", "r1", "r2"]))
        rows = []
        for n in range(6):
            for use in ([False, True] if n % 2 == 0 else [True, False]):
                result = compile_one(f"trial{n}{use}", use)
                rows.append(dict(checkpoint=use, **result))
        for row in readers + [r for r in rows if r["checkpoint"]]:
            if (row.get("restored") != 1 or row["prior_sessions"] == 0 or row["previous_products"]
                    or not 0 < row["typeck_runs"] < 100):
                raise RuntimeError(row)
        if any(r["typeck_runs"] < 500 for r in rows if not r["checkpoint"]):
            raise RuntimeError(rows)
        private = compile_one("r0")
        if private.get("restored") or private["prior_sessions"] < 2:
            raise RuntimeError(private)
        source.write_text(bodies + 'pub fn edited() -> u32 { "bad" }', encoding="ascii")
        compile_one("fault", fail=True)
        if contents() != before:
            raise RuntimeError("checkpoint changed")
        size = sum(p.stat().st_size for p in store.rglob("*.bin"))
        # A failed initial build must not publish. Also verify an incomplete
        # pair falls back to a real local compile with no leftover staging.
        env["SKYFORGE_SEMANTIC_DIR"] = str(cwd / "failed-store")
        compile_one("first-fault", fail=True)
        if (cwd / "failed-store").exists():
            raise RuntimeError("failed build published a checkpoint")
        env["SKYFORGE_SEMANTIC_DIR"] = str(store)
        next(store.rglob("query-cache.bin")).unlink()
        source.write_text(bodies, encoding="ascii")
        incomplete = compile_one("incomplete", allow_miss=True)
        if incomplete.get("restored") or incomplete["prior_sessions"] or list((cwd / "incomplete/inc").glob("*-working")):
            raise RuntimeError(incomplete)
        print(json.dumps(dict(publish=published, readers=readers, rows=rows,
                              private=private, checkpoint_bytes=size,
                              median_us={str(use): median(r["wall_us"] for r in rows if r["checkpoint"] == use)
                                         for use in (False, True)})))


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
