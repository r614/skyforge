"""Check stock-compatible retired inputs in the isolated Windows bitcode driver."""
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import benchmark
from build_experiment import DEST
from check_seed import finalized, junction, snapshot, unchanged
from rustc import ROOT, STABLE
from scaling import check_deltas, delta_counters, measurement


FIELDS = ("recycle_claimed", "recycled_bitcode", "recycled_objects",
          "recycle_fallback", "recycle_discard", "recycle_merge_us", "recycle_missed", "recycle_moved")
SPARE = "skyforge-retired-inputs-v1"


@contextmanager
def prevent_rename(path):
    """Allow reads and writes, but deny DELETE on a file or a directory."""
    import ctypes
    from ctypes import wintypes as w

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    k.CreateFileW.restype = w.HANDLE
    k.CloseHandle.argtypes = (w.HANDLE,)
    k.CloseHandle.restype = w.BOOL
    handle = k.CreateFileW(str(path), 0x80000000, 3, None, 3, 0x02200000, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        k.CloseHandle(handle)


def products(tree):
    return {p.name: sha256(p.read_bytes()).digest() for p in finalized(tree).iterdir()
            if p.name.endswith((".o", ".pre-lto.bc"))}


def recycle_test(root):
    driver = DEST / "skyforge-rustc.exe"
    env = benchmark.environment(STABLE)
    tree = root / "inc"
    extra = "-0123456789abcdef"
    exe = root / f"reuse{extra}.exe"
    modules = 72

    def build(value, session, *, expect="reuse", inc=tree, broken=False, digest=False, delta=None,
              unified=None):
        # Changing the session token forces the next full checkpoint. Use
        # the same token to exercise the ordinary transient path once.
        code = "\n".join(
            f"mod m{i} {{ #[inline(never)] pub fn f()->u32 {{ std::hint::black_box({i or value}) }} }}"
            for i in range(modules))
        terms = "+".join(f"m{i}::f()" for i in range(modules))
        code += '\n#[test] fn value() { assert_eq!(std::env::var("EXPECTED").unwrap(), ('
        code += terms + ').to_string()); }'
        if broken:
            code += '\ncompile_error!("intentional invalid edit");'
        (root / "reuse.rs").write_text(code, encoding="ascii")
        child = dict(env, SKYFORGE_TRACE="1", SKYFORGE_GRAPH_WRITES="checkpoint",
                     SKYFORGE_CHECKPOINT_SESSION=f"{session:016x}", SKYFORGE_BATCH_CGU="retain",
                     SKYFORGE_BORROW_BITCODE="1", SKYFORGE_VERIFY_BITCODE="1",
                     SKYFORGE_RELEASE_GRAPH="early")
        if expect not in ("off", "stock"):
            child["SKYFORGE_RECYCLE_INPUTS"] = "1"
        if digest:
            child.update(SKYFORGE_OBJECT_STAGE="digest", SKYFORGE_MSVC_INCREMENTAL="force")
        if unified is not None:
            child["SKYFORGE_UNIFY_OBJECTS"] = "1"
        if delta is not None:
            child["SKYFORGE_GRAPH_DELTA"] = "verify"
        args = ["rustc" if expect == "stock" else driver, "reuse.rs", "--test", "--edition=2021",
                "-O", f"-Cincremental={inc}", f"-Cextra-filename={extra}", "--out-dir", root]
        p = subprocess.run(args, cwd=root, env=child, text=True, capture_output=True, timeout=90)
        if broken:
            if not p.returncode or "intentional invalid edit" not in p.stderr:
                raise RuntimeError("invalid edit did not reach rustc")
            return
        if p.returncode:
            raise RuntimeError(p.stderr[-2400:])
        subprocess.run([exe], cwd=root, check=True, env=dict(env, EXPECTED=str(value + sum(range(modules)))),
                       stdout=subprocess.PIPE, timeout=30)
        row = measurement(p.stderr, *FIELDS)
        if expect in ("stock", "off", "cold"):
            if row is not None:
                raise RuntimeError(f"unexpected reuse trace in {expect}: {row}")
            return
        if row is None:
            raise RuntimeError(f"missing --recycle-inputs trace at {value}\n{p.stderr[-2000:]}")
        step = measurement(p.stderr, "checkpoint_step")
        if step != {"checkpoint_step": int(expect == "transient")}:
            raise RuntimeError(f"unexpected checkpoint step at {value}: {step}")
        bits = measurement(p.stderr, "borrowed_bitcode")
        if not bits or (bits["borrowed_bitcode"] > 0) != (expect == "transient"):
            raise RuntimeError(f"unexpected transient borrowing at {value}: {bits}")
        used = expect == "reuse"
        if (row["recycle_claimed"] != int(expect in ("reuse", "discard", "restored"))
                or row["recycle_fallback"] != int(expect in ("fallback", "restored"))
                or row["recycle_discard"] != int(expect == "discard")
                or (row["recycle_moved"] >= 3) != (used or expect == "discard")
                or not row["recycle_claimed"] and (row["recycle_merge_us"] or row["recycle_missed"])
                or any((row[key] < 32 if used else row[key] != 0)
                       for key in ("recycled_objects", "recycled_bitcode"))):
            raise RuntimeError(f"expected {expect} at {value}, got {row}")
        if digest:
            held = measurement(p.stderr, "retained_objects", "new_aliases", "equal_aliases")
            if not held or held["retained_objects"] < 32:
                raise RuntimeError(f"did not retain independent MSVC linker inputs: {held}")
        joined = measurement(p.stderr, "unify_checked", "unify_objects", "unify_bytes")
        if unified is not None:
            if (not joined or joined["unify_checked"] != len(unified)
                    or joined["unify_objects"] != len(unified)
                    or joined["unify_bytes"] != sum(path.stat().st_size for path in unified)):
                raise RuntimeError(f"unexpected detached object sharing at {value}: {joined}")
        elif joined is not None:
            raise RuntimeError("checkpoint sharing was not requested")
        if delta is not None:
            sample = delta_counters(p.stderr)
            check_deltas([sample], [0], "verify")
            if sample["delta_claimed"] != int(delta):
                raise RuntimeError(f"unexpected retired graph claim at {value}: {sample}")
        return row

    build(101, 1, expect="cold")
    build(102, 2, expect="fallback")
    parent = finalized(tree).parent
    spare = parent / SPARE
    claim = parent / (SPARE + ".claim")
    if not spare.is_dir() or any(spare.glob("*.bin")) or claim.exists():
        raise RuntimeError("expected one retired object directory without old metadata")

    # Use the same previous state with stock rustc as a byte-level oracle.
    # Copy the finalized session only. Never let stock mutate the live tree.
    control = root / "control"
    old = finalized(tree)
    shutil.copytree(old, control / parent.name / old.name)
    lock = old.with_name(old.name.rsplit("-", 1)[0] + ".lock")
    shutil.copyfile(lock, control / parent.name / lock.name)
    build(103, 3, expect="stock", inc=control)
    expected = products(control)

    # Simulate interrupted metadata cleanup, a missing link, and two replaced
    # files of the correct name, length and mtime. Keep outside aliases to
    # detect any in-place writes even if the scratch filename disappears.
    outside = root / "outside"
    outside.mkdir()
    for suffix in ("*.o", "*.pre-lto.bc"):
        duplicate, missing, *_ = (p for p in spare.glob(suffix)
                                  if (old / p.name).is_file() and p.samefile(old / p.name))
        missing.unlink()
        info = duplicate.stat()
        duplicate.unlink()
        duplicate.write_bytes(b"x" * info.st_size)
        os.utime(duplicate, ns=(info.st_atime_ns, info.st_mtime_ns))
        os.link(duplicate, outside / duplicate.name)
    for name in ("dep-graph.bin", "query-cache.bin", "work-products.bin", "thin-lto-past-keys.bin"):
        (outside / name).write_bytes(b"abandoned")
        os.link(outside / name, spare / name)
    original = snapshot(outside)
    old_id, spare_id = old.stat().st_ino, spare.stat().st_ino
    row = build(103, 3)
    if (row["recycle_missed"] < 4 or products(tree) != expected or finalized(tree).stat().st_ino != spare_id
            or spare.stat().st_ino != old_id or any(spare.glob("*.bin"))):
        raise RuntimeError("checkpoint did not rotate the expected directories or differed from stock")
    unchanged(outside, original)

    committed = finalized(tree)
    saved, scratch = snapshot(committed), snapshot(spare)
    build(104, 3, expect="transient")
    build(104, 4, broken=True)
    unchanged(committed, saved)
    unchanged(spare, scratch)

    # A competing reservation, unknown entry and redirected spare must all
    # leave the scratch tree intact and produce an ordinary complete build.
    with claim.open("xb") as conflict:
        conflict.write(b"occupied")
        conflict.flush()
        build(105, 5, expect="fallback")
    if claim.read_bytes() != b"occupied":
        raise RuntimeError("the compiler modified another reservation")
    claim.unlink()
    unchanged(spare, scratch)
    sentinel = spare / "unexpected"
    sentinel.write_bytes(b"unowned")
    held = snapshot(spare)
    build(106, 6, expect="fallback")
    unchanged(spare, held)
    sentinel.unlink()
    spare.rename(parent / "saved")
    try:
        with junction(spare, outside):
            build(107, 7, expect="fallback")
            unchanged(outside, original)
    finally:
        (parent / "saved").rename(spare)

    # Force a late failure after moving fresh inputs. The executable must
    # still work, and the old complete checkpoint must remain selectable.
    committed = finalized(tree)
    saved = snapshot(committed)
    with prevent_rename(spare):
        build(108, 8, expect="discard")
    unchanged(committed, saved)
    if finalized(tree) != committed or claim.exists():
        raise RuntimeError("partial checkpoint was published or held the reservation")
    build(101, 9)
    build(102, 10, expect="off")
    build(103, 11, expect="stock")
    build(101, 12)

    # An undeletable scratch entry must trigger ordinary publication
    # before any freshly written inputs move. Also exercise a late failure
    # with separate, digest-named MSVC linker inputs.
    stale = spare / "work-products.bin"
    stale.write_bytes(b"abandoned")
    prior = finalized(tree)
    with prevent_rename(stale):
        build(109, 13, expect="restored")
    if finalized(tree) == prior or stale.read_bytes() != b"abandoned":
        raise RuntimeError("preflight conflict did not restore an ordinary checkpoint")
    build(110, 14, digest=True)
    committed = finalized(tree)
    saved = snapshot(committed)
    with prevent_rename(spare):
        build(111, 15, expect="discard", digest=True)
    unchanged(committed, saved)
    build(101, 16, digest=True)
    # The old graph needs a separate, exclusive name. Verify every byte
    # of the new stream even when input rotation is active.
    graph = parent / "skyforge-spare-graph-v2"
    build(112, 17, digest=True, delta=False)
    if not graph.is_file() or graph.stat().st_nlink != 1 or any(spare.glob("*.bin")):
        raise RuntimeError("retired graph still aliased after input rotation")
    build(113, 18, digest=True, delta=True)
    # Keep the test's own directory timestamp changes out of the oracle.
    alias = root / "spare-graph"
    os.link(graph, alias)
    before = alias.read_bytes()
    build(114, 19, digest=True, delta=False)
    if alias.read_bytes() != before:
        raise RuntimeError("aliased retired graph changed during rotation")
    alias.unlink()
    build(115, 20, digest=True, delta=True)
    committed = finalized(tree)
    saved = snapshot(committed)
    with prevent_rename(spare):
        build(116, 21, expect="discard", digest=True, delta=True)
    unchanged(committed, saved)
    if finalized(tree) != committed or claim.exists():
        raise RuntimeError("delta output escaped an incomplete rotation")
    build(117, 22, digest=True, delta=False)
    build(118, 23, digest=True, delta=True)

    # Simulate a rebuilt incremental store. Use new, disconnected pool
    # files, leaving all the previous checkpoint and pool bytes alone.
    pool = root / ".sf-objects-v1"
    old_pool = pool.rename(root / "original-pool")
    pool.mkdir()
    previous = finalized(tree)
    inputs = {obj.stat().st_ino: obj.name for obj in previous.glob("*.o")}
    chosen = {}
    for path in sorted(old_pool.glob("*.o")):
        if name := inputs.get(path.stat().st_ino):
            copy = pool / path.name
            shutil.copy2(path, copy)
            chosen[copy] = name
            if len(chosen) == 10:
                break
    if len(chosen) != 10:
        raise RuntimeError("did not find ten previously retained input objects")
    wrong, external, *same = chosen
    before = wrong.stat()
    data = bytearray(wrong.read_bytes())
    data[-1] ^= 1
    wrong.write_bytes(data)
    os.utime(wrong, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.link(external, root / "unrelated-name")
    times = same[0].stat()
    os.utime(same[0], ns=(times.st_atime_ns, times.st_mtime_ns - 60_000_000_000))
    protected = {p: snapshot(p) for p in (*chosen, old_pool)}
    saved = snapshot(previous)
    build(119, 23, expect="transient", digest=True, unified=[])
    unchanged(previous, saved)
    build(120, 24, digest=True, unified=same)
    current = finalized(tree)
    for path, name in chosen.items():
        obj = current / name
        if obj.samefile(path) != (path in same):
            raise RuntimeError(f"incorrect checkpoint identity for {path}")
        if obj.read_bytes() != (old_pool / path.name).read_bytes():
            raise RuntimeError("detached object changed compiler-selected bytes")
    for path, before in protected.items():
        unchanged(path, before)
    build(121, 24, expect="transient", digest=True, unified=[])
    # Make the same links into another fresh working directory but
    # deny the final swap. No linked file can authorize publication.
    prior_pool = pool.rename(root / "prior-pool")
    pool.mkdir()
    for path in same:
        shutil.copy2(prior_pool / path.name, path)
    saved = snapshot(current)
    protected = {p: snapshot(p) for p in (*same, prior_pool)}
    with prevent_rename(spare):
        build(122, 25, expect="discard", digest=True, unified=same)
    if finalized(tree) != current or claim.exists():
        raise RuntimeError("detached links published after a failed directory swap")
    unchanged(current, saved)
    for path, before in protected.items():
        unchanged(path, before)
    build(123, 26, digest=True)
    build(124, 27, expect="stock")
    unchanged(outside, original)
    if claim.exists():
        raise RuntimeError("leaked scratch reservation")
    print("Verified retired input rotation, stale aliases, contention, failed publication and stock interchange")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="recycle-test-") as temp:
        recycle_test(Path(temp))
