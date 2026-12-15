"""Check temporary metadata links using unmodified rustc on local Windows NTFS."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import tempfile
import time

import benchmark
from check_seed import finalized, fixture, snapshot, unchanged
import compare
from rustc import ROOT, STABLE
from scaling import measurement


METADATA = ("dep-graph.bin", "query-cache.bin")


def check(root, wrapper):
    env = benchmark.environment(STABLE)
    compiler = benchmark.output(env, "rustup", "which", "--toolchain", STABLE, "rustc")
    store = root / "store"
    trees = [root / f"checkout {i}" for i in range(8)]
    for tree in trees:
        (tree / "out").mkdir(parents=True)
    env.update(SKYFORGE_TRACE="1", SKYFORGE_INTERNAL_STORE=str(store),
               SKYFORGE_PORT=str(compare.port()), SKYFORGE_IDLE_SECS="2",
               SKYFORGE_LINK_JOBS="4", SKYFORGE_JOBS="4", SKYFORGE_BORROW_METADATA="1",
               SKYFORGE_INTERNAL_ROOTS=os.pathsep.join(map(str, trees)))

    # Hold expansion after rustc has selected the previous session.
    (root / "gate.rs").write_text("""
extern crate proc_macro;
#[proc_macro]
pub fn pause(input: proc_macro::TokenStream) -> proc_macro::TokenStream {
    if std::env::var_os("HOLD").is_some() {
        std::fs::write("ready", "").unwrap();
        let start = std::time::Instant::now();
        while !std::path::Path::new("release").exists() {
            assert!(start.elapsed().as_secs() < 90);
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
    }
    input
}
""", encoding="ascii")
    subprocess.run([compiler, "gate.rs", "--edition=2021", "--crate-type=proc-macro", "-o", "gate.dll"],
                   cwd=root, env=env, check=True)
    command = [wrapper, compiler, "--crate-name", "seed", "main.rs", "--test", "--edition=2021",
               "--out-dir", "out", "--emit=dep-info,link", "-Ccodegen-units=32",
               "--extern", f"gate={root / 'gate.dll'}", "-C", "metadata=abc", "-C", "extra-filename=-abc",
               "-C", "opt-level=1", "-C", "incremental=here"]

    def start(i, *, bias=None, broken=False, hold=False, extra=()):
        tree = trees[i]
        n = i if bias is None else bias
        expected = fixture(tree, {i: n}, n, broken)
        with (tree / "main.rs").open("a", encoding="ascii") as src:
            src.write("gate::pause!();\n")
        child = dict(env, SKYFORGE_INTERNAL_SOURCE=str(tree), BIAS=str(n), CARGO_MANIFEST_DIR=str(tree),
                     EXPECTED=str(expected))
        child.pop("HOLD", None)
        if hold:
            child["HOLD"] = "1"
        proc = subprocess.Popen([*command, *extra], cwd=tree, env=child, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return tree, proc, child

    def finish(job, mode, *, broken=False):
        tree, proc, child = job
        _, log = proc.communicate(timeout=120)
        if ((proc.returncode != 0) != broken or f"source={mode}" not in log
                or broken and "E0308" not in log):
            raise RuntimeError(f"unexpected {mode} result {proc.returncode}: {log[-1600:]}")
        if mode == "borrowed":
            sample = measurement(log, "seed_prepare_us", "metadata_borrowed_bytes")
            published = measurement(log, "private_checkpoint")
            if not sample or sample["metadata_borrowed_bytes"] != size or published != (
                    None if broken else {"private_checkpoint": 1}):
                raise RuntimeError(f"invalid temporary borrow: {log[-1200:]}")
        if not broken:
            tests = subprocess.check_output([tree / "out/seed-abc.exe", "--exact", "check"],
                                            cwd=tree, env=child, text=True)
            if "1 passed" not in tests:
                raise RuntimeError(tests)

    finish(start(0), "producer")
    base, = store.glob("unit-*/base-*")
    original = snapshot(base)
    previous = finalized(base)
    size = sum((previous / f).stat().st_size for f in METADATA)
    unit = base.parent

    def verify(count, orphans=0):
        unchanged(base, original)
        stages = list(unit.glob("*-working"))
        private = [p for p in unit.glob("tree-*") if p not in stages]
        if len(stages) != orphans or len(private) != count:
            raise RuntimeError(f"unexpected publication in {unit}: {stages} {private}")
        for history in private:
            fresh = finalized(history)
            if any((fresh / f).samefile(previous / f) for f in METADATA):
                raise RuntimeError("a borrowed name escaped into a private history")

    def wait_for_gate(job):
        tree, proc, _ = job
        end = time.monotonic() + 65
        while not (tree / "ready").exists():
            if proc.poll() is not None or time.monotonic() >= end:
                raise RuntimeError("compiler did not reach the gate")
            time.sleep(.02)
        stage, = unit.glob("*-working")
        active = stage / previous.relative_to(base)
        for locked in (base, previous, stage, active.parent):
            moved = locked.with_name(locked.name + ".moved")
            try:
                locked.rename(moved)
            except PermissionError:
                continue
            moved.rename(locked)
            raise RuntimeError("a directory could be swapped during a borrow")
        for name in METADATA:
            alias = active / name
            if not alias.samefile(previous / name):
                raise RuntimeError("missing metadata link")
            try:
                with alias.open("r+b"):
                    raise RuntimeError("borrowed metadata was writable")
            except PermissionError:
                pass
        bitcode = list(previous.glob("*.pre-lto.bc"))
        if not bitcode or any(p.samefile(active / p.name) for p in bitcode):
            raise RuntimeError("shared mutable bitcode")

    # Keep the first reader open while a second compiler invalidates the
    # same previous graph and a third compiler fails a type check.
    first = start(1, hold=True)
    try:
        wait_for_gate(first)
        with ThreadPoolExecutor(max_workers=2) as pool:
            stale = pool.submit(finish, start(2, extra=("-Cdebug-assertions=yes",)), "borrowed")
            bad = pool.submit(finish, start(3, broken=True), "borrowed", broken=True)
            stale.result()
            bad.result()
    finally:
        (trees[1] / "release").touch()
        finish(first, "borrowed")
    verify(2)
    finish(start(1, bias=11), "private")
    finish(start(3, bias=12), "borrowed")
    verify(3)
    with (previous / METADATA[0]).open("r+b"):
        finish(start(4), "private")
    finish(start(5, extra=("-Clto=off",)), "baseline")
    verify(5)
    # Abort after creating both temporary links. The stage must be
    # cleaned up even on this path, and the ordinary private build works.
    with next(previous.glob("*.pre-lto.bc")).open("r+b"):
        finish(start(7), "private")
    verify(6)
    # Kill only this test's wrapper. A child may finish, but a wrapper
    # which has exited cannot publish its unique working directory.
    held = start(6, hold=True)
    try:
        wait_for_gate(held)
        held[1].kill()
        held[1].wait(timeout=15)
    finally:
        (trees[6] / "release").touch()
        held[1].communicate(timeout=120)
    verify(6, orphans=1)
    finish(start(6, bias=13), "borrowed")
    verify(7, orphans=1)
    print("Verified pinned stock metadata, stale inputs, simultaneous readers, failed edits and interruption")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wrapper", type=Path, default=ROOT / "target/stable/release/cargo-skyforge.exe")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="metadata-") as tmp:
        check(Path(tmp).resolve(), args.wrapper.resolve(strict=True))
