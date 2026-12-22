"""Scoped rustc predicate reuse across private edits and a query-only checkpoint."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import tempfile

from check_persistent import FOLDER, SUFFIX, environment, run
from profile_edit import limit_cpus, numbers


CLAUSES = "instantiate_and_check_impossible_clauses"


def vtable(edit, invalid):
    # The same method, type and impl remain in the source. Only the
    # availability of the required Copy bound changes.
    enabled = edit in (2, 4)
    marker = "impl Copy for Argument {}" if enabled else ""
    call = "assert_eq!(object.conditional(&Argument(13)).0, 13);" if enabled or invalid else ""
    return """
#[derive(Clone)]
struct Argument(u32);
trait Dispatch<T> {
    fn read(&self) -> u32;
    #[allow(dead_code)]
    fn conditional(&self, value: &T) -> T where T: Copy { *value }
}
impl Dispatch<Argument> for Argument {
    fn read(&self) -> u32 { self.0 }
}
fn dispatch() {
    let object: &dyn Dispatch<Argument> = std::hint::black_box(&Argument(42));
    assert_eq!(object.read(), 42);
    CALL
}
IMPL
""".replace("IMPL", marker).replace("CALL", call)


def source(count, change, invalid, invalid_method=False):
    # Each edit changes the body which demands these queries. Keep the types
    # stable except for a negative control where P0 loses its Copy impl.
    definitions = []
    operations = []
    for i in range(count):
        traits = "Clone      " if i == 0 and invalid else "Clone, Copy"
        definitions.append(f"#[derive({traits})] struct P{i}(u32);")
        operations.append(f"""
    let value = P{i}(x + {i});
    let next = value;
    sum += next.0 + value.0;""")
    # Exercise automatic drop glue for an array and a zero-length array.
    # The producer and some peers share their Drop implementation, others
    # remove it without changing the type or call sites.
    if change != 2 and change != 4:
        definitions.append("""
impl Drop for Token {
    fn drop(&mut self) {
        COUNT.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    }
}
""")
    return "\n".join(definitions) + f"""
static COUNT: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
struct Token;
struct Wrap<T>(T);

#[inline(never)]
fn check_moves(x: u32) -> u32 {{
    let values = Wrap([Token, Token]);
    let empty: Wrap<[Token; 0]> = Wrap([]);
    std::hint::black_box(&values);
    std::hint::black_box(&empty);
    let mut sum = {change};
    {''.join(operations)}
    sum
}}
#[test]
fn answer() {{
    dispatch();
    let expected = std::env::var("EXPECTED").unwrap().parse::<u32>().unwrap();
    assert_eq!(check_moves(std::hint::black_box(7)), expected);
    assert_eq!(env!("COPY_TAG"), std::env::var("COPY_TAG").unwrap());
    let drops: usize = std::env::var("DROPS").unwrap().parse().unwrap();
    assert_eq!(std::mem::needs_drop::<Wrap<[Token; 2]>>(), drops != 0);
    assert!(!std::mem::needs_drop::<Wrap<[Token; 0]>>());
    assert_eq!(COUNT.load(std::sync::atomic::Ordering::Relaxed), drops);
}}
""" + vtable(change, invalid_method)


def counters(log, mode):
    results = {}
    for name, runs, reused, audited in re.findall(
            r"skyforge: green query=(\w+) runs=(\d+) reused=(\d+) audited=(\d+)", log):
        assert name not in results, log
        results[name] = dict(runs=int(runs), reused=int(reused), audited=int(audited))
    if mode == "off":
        assert not results, log
    else:
        assert set(results) == {"is_copy_raw", "is_sized_raw", "is_freeze_raw", "is_unpin_raw",
                                "needs_drop_raw", CLAUSES}, log
        for row in results.values():
            assert row["audited"] <= row["runs"], log
            assert not row["reused" if mode == "audit" else "audited"], log
    return results


def probe(root, args):
    driver = args.driver.resolve()
    store = root / "queries"
    base = dict(environment(), SKYFORGE_FRONTEND_DIR=str(store), SKYFORGE_SESSION_DRIVER="1",
                SKYFORGE_BACKEND_JOBS="1", SKYFORGE_LLD_JOBS="1", RUST_TEST_THREADS="1",
                CARGO_PRIMARY_PACKAGE="1", CARGO_CRATE_NAME="green_probe")
    command = [driver, "--test", "lib.rs", "--edition=2021", "--crate-name", "green_probe",
               "-Cincremental=target/frontend-v1/unit", "-Cmetadata=green", "-Ccodegen-units=4",
               "--out-dir", "target"]

    def compile_one(case, copy, mode, edit, *, restored=False, invalid=False, invalid_method=False):
        tree = root / copy
        (tree / "target").mkdir(parents=True, exist_ok=True)
        (tree / "lib.rs").write_text(source(args.types, edit, invalid, invalid_method), encoding="utf-8")
        exe = tree / "target" / ("green_probe" + SUFFIX)
        exe.unlink(missing_ok=True)
        expected = edit + 2 * sum(range(7, 7 + args.types))
        env = dict(base, SKYFORGE_GREEN=mode, COPY_TAG=f"{copy}-{edit}", EXPECTED=str(expected),
                   DROPS="0" if edit in (2, 4) else "2")
        error = invalid or invalid_method
        ms, log = run(command, tree, env, success=not error)
        assert ("semantic restored=1" in log) == restored, log
        assert "frontend flight=" not in log, log
        if error:
            assert ("E0277" if invalid_method else "E0382") in log and not exe.exists(), log
        else:
            run([exe], tree, env, required_stdout="test result: ok. 1 passed")
        rows = counters(log, mode)
        impossible = sum(numbers(log, "impossible"))
        if mode != "off" and not error:
            metric = "audited" if mode == "audit" else "reused"
            # Most Copy calls are nested in needs_drop. A direct green
            # answer can eliminate that entire subtree on a hit.
            assert rows["needs_drop_raw"][metric] > 0, log
            assert rows[CLAUSES][metric] > 0, log
            if case in ("peer", "audit"):
                assert impossible > 0, log
            if case in ("warm", "restore_drop", "remove_drop"):
                assert rows[CLAUSES]["runs"] > 0, log
            if mode == "audit":
                assert rows["is_copy_raw"][metric] > 0, log
        print(json.dumps(dict(case=case, mode=mode, wall_ms=ms, restored=restored,
                              invalid=error, impossible=impossible, providers=rows)), flush=True)

    # Prime with the optimization off. The only shared inputs are files
    # rustc already wrote, with no per-predicate sidecar or election wait.
    compile_one("producer", "donor", "off", 0)
    files = [f for f in store.rglob("*") if f.is_file()]
    assert sorted(f.name for f in files) == ["dep-graph.bin", "query-cache.bin"], files
    before = {p: hashlib.sha256(p.read_bytes()).digest() for p in files}
    compile_one("control", "stock", "off", 1, restored=True)
    compile_one("audit", "audit", "audit", 1, restored=True)
    if args.parallel:
        with ThreadPoolExecutor(max_workers=2) as pool:
            peer = pool.submit(compile_one, "peer", "peer", "1", 1, restored=True)
            warm = pool.submit(compile_one, "warm", "donor", "1", 2)
            peer.result()
            warm.result()
    else:
        compile_one("peer", "peer", "1", 1, restored=True)
        compile_one("warm", "donor", "1", 2)
    compile_one("invalid_peer", "bad", "1", 3, restored=True, invalid=True)
    compile_one("invalid_warm", "peer", "1", 3, invalid=True)
    compile_one("repaired", "peer", "1", 4)
    compile_one("restore_drop", "peer", "1", 5)
    compile_one("remove_drop", "without", "1", 2, restored=True)
    compile_one("missing_bound", "without", "1", 5, invalid_method=True)
    compile_one("bound_repaired", "without", "1", 4)
    assert before == {p: hashlib.sha256(p.read_bytes()).digest()
                      for p in store.rglob("*") if p.is_file()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, default=FOLDER / ("skyforge-rustc" + SUFFIX))
    parser.add_argument("--types", type=int, default=32)
    parser.add_argument("--cpus", type=int, nargs="+")
    parser.add_argument("--parallel", action="store_true", help="overlap the donor edit and peer")
    options = parser.parse_args()
    if not 4 <= options.types <= 256:
        parser.error("use 4 to 256 types")
    limit_cpus(options.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        probe(Path(tmp), options)
