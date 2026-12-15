"""Check the isolated graph writer on the pinned Windows compiler."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

import benchmark
from build_experiment import DEST
from rustc import ROOT, STABLE
from scaling import graph_counters


def check(root):
    env = benchmark.environment(STABLE)
    driver = DEST / "skyforge-rustc.exe"
    inc = root / "shared-history"
    first = root / "first"
    second = root / "second"
    first.mkdir()
    second.mkdir()

    def compile(tree, number, mode="verify", *, count=130, fail=False, reader=None):
        token = f"{tree.name}-{number}"
        (tree / "data").write_text(token, encoding="ascii")
        code = "\n".join(f"pub fn f{i}() -> u32 {{ {i + number} }}" for i in range(count))
        code += """
#[test]
fn reads_own_inputs() {
    let expected = std::env::var("CHECK_TOKEN").unwrap();
    assert_eq!(env!("TREE_TOKEN"), expected);
    assert_eq!(include_str!("data"), expected);
    assert_eq!(file!(), "main.rs");
    assert_eq!(f0(), expected.split('-').next_back().unwrap().parse::<u32>().unwrap());
}
"""
        if fail:
            code += 'const INVALID: u32 = "expected failure";\n'
        (tree / "main.rs").write_bytes(code.encode())
        compiler = "rustc" if mode == "stock" else driver
        child = dict(env, TREE_TOKEN=token, SKYFORGE_TRACE="1", SKYFORGE_GRAPH_WRITES=mode)
        cmd = [compiler, "main.rs", "--crate-name", "graph_test", "--edition=2021", "--test",
               "-O", "-C", f"incremental={inc}", "--out-dir", tree]
        if reader:
            cmd = [root / "reader.exe", reader, *cmd, "--cfg", "incompatible"]
        result = subprocess.run(cmd, cwd=tree, capture_output=True, text=True, env=child)
        if fail:
            if result.returncode != 1 or "mismatched types" not in result.stderr:
                raise RuntimeError(result.stderr)
            return
        if result.returncode:
            raise RuntimeError(result.stderr)
        done = subprocess.run([tree / "graph_test.exe"], cwd=tree, capture_output=True, text=True,
                              check=True, env=dict(env, CHECK_TOKEN=token))
        if "1 passed" not in done.stdout:
            raise RuntimeError(done.stdout)
        return graph_counters(result.stderr)

    def require(row, verified):
        if row is None or row["graph_verified"] != verified or not row["graph_bytes"]:
            raise RuntimeError(f"expected a graph write, received {row}")
        return row["graph_bytes"]

    # Grow and shrink across the encoder's buffer boundary. Exchange the
    # directory with the stock compiler at both ends of the series.
    compile(first, 1, "stock")
    compile(first, 2)
    base = require(compile(first, 3), True)
    large = require(compile(first, 4, count=512), True)
    small = require(compile(first, 5), True)
    if not (small < large and base < large):
        raise RuntimeError("expected the graph to grow and shrink")
    require(compile(first, 6, "compare"), False)
    compile(first, 7, "stock")
    compile(first, 8, fail=True)
    compile(first, 9)
    require(compile(first, 10), True)

    folder, = inc.glob("graph_test-*")
    spare = folder / "skyforge-spare-graph-v1"
    # A spare is just scratch. It might be incomplete or already shared with
    # an immutable checkpoint. It must never be trusted for any byte.
    spare.unlink(missing_ok=True)
    spare.write_bytes(b"short")
    require(compile(first, 11), True)
    spare.unlink(missing_ok=True)
    original = root / "other-file"
    original.write_bytes(b"never mutate another link")
    os.link(original, spare)
    if compile(first, 12) is not None or original.read_bytes() != b"never mutate another link":
        raise RuntimeError("the compiler accepted an aliased scratch file")
    spare.unlink(missing_ok=True)
    spare.write_bytes(b"busy")
    with spare.open("rb") as handle:
        if compile(first, 13) is not None or handle.read() != b"busy":
            raise RuntimeError("the compiler accepted an open scratch file")

    # Hold the same shared lock as a real incremental reader during the
    # other compiler's entire lifetime. Waiting for a race would be flaky.
    (root / "reader.rs").write_text("""
fn main() {
    let mut args = std::env::args_os().skip(1);
    let file = std::fs::File::open(args.next().unwrap()).unwrap();
    file.try_lock_shared().unwrap();
    let status = std::process::Command::new(args.next().unwrap()).args(args).status().unwrap();
    assert!(status.success());
}
""", encoding="utf-8")
    subprocess.run(["rustc", "reader.rs"], cwd=root, env=env, check=True)
    previous, = (p for p in folder.glob("s-*") if p.is_dir() and not p.name.endswith("-working"))
    lock = folder / (previous.name.rsplit("-", 1)[0] + ".lock")

    def contents():
        return {p.name: hashlib.sha256(p.read_bytes()).digest() for p in previous.iterdir()}

    before = contents()
    compile(second, 14, reader=lock)
    if not before or contents() != before:
        raise RuntimeError("incompatible flags invalidated a concurrent reader's files")

    with ThreadPoolExecutor(max_workers=2) as pool:
        for step in range(6):
            pending = [pool.submit(compile, tree, 15 + step) for tree in (first, second)]
            for item in pending:
                item.result()
    compile(first, 21, "stock")
    compile(second, 22, "control")
    print("Verified compiler interchange, graph bytes, aliases, failure recovery and concurrent publication")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="compiler-test-") as tmp:
        check(Path(tmp))
