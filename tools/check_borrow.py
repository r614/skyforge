"""Check temporary metadata links using unmodified rustc on local Windows NTFS."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import benchmark
from check_seed import finalized, fixture, snapshot, unchanged
import compare
from rustc import ROOT, STABLE
from scaling import measurement


METADATA = ("dep-graph.bin", "query-cache.bin")


def check(root, wrapper, thin):
    env = benchmark.environment(STABLE)
    compiler = benchmark.output(env, "rustup", "which", "--toolchain", STABLE, "rustc")
    store = root / "store"
    trees = [root / f"checkout {i}" for i in range(10)]
    for tree in trees:
        (tree / "out").mkdir(parents=True)
    env.update(SKYFORGE_TRACE="1", SKYFORGE_INTERNAL_STORE=str(store),
               SKYFORGE_QUEUE_SEEDS="1" if thin else "0",
               SKYFORGE_PORT=str(compare.port()), SKYFORGE_IDLE_SECS="2",
               SKYFORGE_LINK_JOBS="4", SKYFORGE_JOBS="4", SKYFORGE_BORROW_METADATA="thin" if thin else "1",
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

    def start(i, *, bias=None, broken=False, hold=False, extra=(), **options):
        tree = trees[i]
        n = i if bias is None else bias
        expected = fixture(tree, {i: n}, n, broken)
        with (tree / "main.rs").open("a", encoding="ascii") as src:
            src.write("gate::pause!();\n")
        child = dict(env, SKYFORGE_INTERNAL_SOURCE=str(tree), BIAS=str(n), CARGO_MANIFEST_DIR=str(tree),
                     EXPECTED=str(expected), **options)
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
            if bool(measurement(log, "seed_queue_us")) != thin:
                raise RuntimeError("unexpected seed queue state")
            sample = measurement(log, "seed_prepare_us", "metadata_borrowed_bytes")
            published = measurement(log, "private_checkpoint")
            if not sample or sample["metadata_borrowed_bytes"] != size or published != (
                    None if broken else {"private_checkpoint": 1}):
                raise RuntimeError(f"invalid temporary borrow: {log[-1200:]}")
            counts = measurement(log, "seed_copied_bytes", "seed_bitcode_bytes", "seed_bitcode_links")
            if counts != expected_transfers:
                raise RuntimeError(f"unexpected transfers: {counts} expected {expected_transfers}")
        if not broken:
            tests = subprocess.check_output([tree / "out/seed-abc.exe", "--exact", "check"],
                                            cwd=tree, env=child, text=True)
            if "1 passed" not in tests:
                raise RuntimeError(tests)
        return log

    finish(start(0), "producer")
    base, = store.glob("unit-*/base-*")
    original = snapshot(base)
    previous = finalized(base)
    size = sum((previous / f).stat().st_size for f in METADATA)
    unit = base.parent
    bits = list(previous.glob("*.pre-lto.bc"))
    extra_bytes = sum((previous / f).stat().st_size for f in ("work-products.bin", "thin-lto-past-keys.bin"))
    bit_bytes = sum(p.stat().st_size for p in bits)
    expected_transfers = dict(seed_copied_bytes=extra_bytes + (0 if thin else bit_bytes),
                              seed_bitcode_bytes=bit_bytes if thin else 0, seed_bitcode_links=len(bits) if thin else 0)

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
        protected = [*METADATA, next(previous.glob("*.o")).name]
        if thin:
            protected.append(bits[0].name)
        for name in protected:
            alias = active / name
            if not alias.samefile(previous / name):
                raise RuntimeError("missing metadata link")
            try:
                with alias.open("r+b"):
                    raise RuntimeError("borrowed metadata was writable")
            except PermissionError:
                pass
        if not bits or any(p.samefile(active / p.name) != thin for p in bits):
            raise RuntimeError("bitcode sharing did not match the compiler namespace")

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
    histories = list(unit.glob("tree-*"))
    if any((".thin-" in p.name) != thin for p in histories):
        raise RuntimeError("wrong compiler namespace")
    shared = sum((finalized(p) / f.name).is_file() and f.samefile(finalized(p) / f.name)
                 for p in histories for f in bits)
    if bool(shared) != thin:
        raise RuntimeError("unexpected bitcode identities after publication")
    warm_log = finish(start(1, bias=11), "private")
    if measurement(warm_log, "seed_queue_us") is not None:
        raise RuntimeError("warm private build waited for a donor")
    finish(start(1, bias=12, broken=True), "private", broken=True)
    finish(start(1, bias=1), "private")
    finish(start(3, bias=12, SKYFORGE_PORT=str(compare.port()),
                 SKYFORGE_LINK_JOBS="1", SKYFORGE_JOBS="1"), "borrowed")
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
    with next(previous.glob("*.o")).open("r+b"):
        finish(start(8), "private")
    verify(8, orphans=1)
    if thin:
        # A successful warm compile under a different policy must use a
        # separate history, even when the source and target paths agree.
        finish(start(1, bias=19, SKYFORGE_BORROW_METADATA="0"), "baseline")
        finish(start(1, bias=20), "private")
        verify(9, orphans=1)
    for fault in ("missing-bc", "bad-key", "incomplete-key", "empty-object", "duplicate-key",
                  "bad-query", "query-trailer", "query-offset", "query-tag", "query-size",
                  "graph-version", "bad-products", "graph-slots", "graph-nodes", "graph-edges"):
        damaged = root / fault
        donor = damaged / unit.name / base.name
        shutil.copytree(base, donor)
        folder = finalized(donor)
        keys = folder / "thin-lto-past-keys.bin"
        if fault == "missing-bc":
            next(folder.glob("*.pre-lto.bc")).unlink()
        elif fault == "bad-key":
            keys.write_bytes(b"invalid-key-without-a-space\n")
        elif fault == "incomplete-key":
            keys.write_bytes(keys.read_bytes().split(b"\n", 1)[1])
        elif fault == "duplicate-key":
            keys.write_bytes(keys.read_bytes() * 2)
        elif fault == "bad-query":
            with (folder / "query-cache.bin").open("r+b") as file:
                file.write(b"corrupt")
        elif fault == "query-trailer":
            with (folder / "query-cache.bin").open("r+b") as file:
                file.seek(-1, 2)
                file.truncate()
        elif fault == "query-size":
            with (folder / "query-cache.bin").open("r+b") as file:
                file.seek(-22, 2)
                last = file.read(1)[0]
                file.seek(-22, 2)
                file.write(bytes([last ^ 1]))
        elif fault in ("query-offset", "query-tag"):
            with (folder / "query-cache.bin").open("r+b") as file:
                file.seek(-21, 2)
                if fault == "query-tag":
                    file.seek(int.from_bytes(file.read(8), "little"))
                file.write(b"\xff" * 8)
        elif fault == "graph-version":
            with (folder / "dep-graph.bin").open("r+b") as file:
                file.seek(7)
                file.write(b"X")
        elif fault.startswith("graph-"):
            with (folder / "dep-graph.bin").open("r+b") as file:
                file.seek({"graph-slots": -37, "graph-nodes": -29, "graph-edges": -21}[fault], 2)
                file.write(b"\xff" * 8)
        elif fault == "bad-products":
            (folder / "work-products.bin").write_bytes(b"RSIC")
        else:
            next(folder.glob("*.o")).write_bytes(b"")
        before = snapshot(donor)
        finish(start(9, SKYFORGE_INTERNAL_STORE=str(damaged)), "private")
        unchanged(donor, before)
        if list(donor.parent.glob("*-working")):
            raise RuntimeError("aborted borrow left a disposable stage")
    unchanged(base, original)
    print(f"Verified pinned stock metadata (thin={thin}), damaged inputs, isolation, failures and interruption")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wrapper", type=Path, default=ROOT / "target/stable/release/cargo-skyforge.exe")
    args = parser.parse_args()
    for mode in (False, True):
        with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="metadata-") as tmp:
            check(Path(tmp).resolve(), args.wrapper.resolve(strict=True), mode)
