"""Interrupt a disposable Windows build after consuming its saved LINK record."""
import argparse
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import re
import tempfile
import time

from check_persistent import ROOT, environment, run
from check_persistent_link import decision, edit
from compare import port
from profile_edit import limit_cpus


def build(kind, value, command, tree, env, *, warm, resumed=False):
    edit(tree, value)
    ms, log = run(command, tree, env)
    assert ("resumed prepared session" in log) == resumed, log[-1000:]
    hit, = re.findall(r"journal_warm=([01])", log)
    verdict = decision(log)
    assert int(hit) == warm, (kind, hit, verdict)
    assert (verdict == "incremental") == warm, (kind, verdict)
    exe, = (tree / "target/skyforge/skyforge-dev").glob("**/sf_probe-*.exe")
    run([exe], tree, env, required_stdout="test result: ok. 1 passed")
    print(json.dumps(dict(kind=kind, journal_warm=int(hit), diagnostic_ms=ms,
                          decision=verdict, verified=True)), flush=True)


def interrupt(command, tree, env, book):
    import ctypes
    from ctypes import wintypes as w

    # Create an unnamed, non-inheritable Job inside a spawned test process.
    # It contains only this helper and its newly launched descendants. Do
    # not discover or signal existing processes by name, PID or port.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
    job = kernel.CreateJobObjectW(None, None)
    if not job or not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
        raise ctypes.WinError(ctypes.get_last_error())
    build("consumed", 91, command, tree, env, warm=True)
    assert book.read_bytes() == b"SFLINK05", "the previous handoff is still active"
    assert list(Path(env["TEMP"]).glob("skyforge-link-*.tmp"))
    if not kernel.TerminateJobObject(job, 73):
        raise ctypes.WinError(ctypes.get_last_error())


def aliases(spool):
    return {p.name: (p.stat().st_ino, hashlib.sha256(p.read_bytes()).digest()) for p in spool.iterdir()}


def probe(root, launcher):
    tree = root / "project"
    spool = root / "spool"
    tree.mkdir()
    spool.mkdir()
    env = dict(environment(), TEMP=str(spool), TMP=str(spool), VSLANG="1033",
               CARGO_HOME=str(root / "home"), LOCALAPPDATA=str(root / "local"),
               CARGO_INCREMENTAL="1", RUST_TEST_THREADS="1", SKYFORGE_BACKEND_JOBS="1",
               SKYFORGE_SESSION_TRACE="1", SKYFORGE_TIME_PASSES="1", SKYFORGE_PORT=str(port()),
               SKYFORGE_COPIES=str(tree), SKYFORGE_DEVELOPMENT="slots", SKYFORGE_RESUME_LINK="1")
    (tree / "Cargo.toml").write_text(
        '[package]\nname="sf_probe"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
        '[lib]\npath="lib.rs"\n[profile.release]\ncodegen-units=16\n', encoding="ascii")
    edit(tree, 90)
    run(["cargo", "generate-lockfile", "--offline"], tree, env)
    command = [launcher, "share", "test", "--frozen", "--release", "--lib", "--no-run"]
    build("prime", 90, command, tree, env, warm=False)
    time.sleep(11)
    assert not list(spool.glob("skyforge-objects-*"))
    book, = (root / "local/.skyforge/sessions-v2").glob("links-*.sfl")
    assert book.stat().st_size > 8
    child = multiprocessing.get_context("spawn").Process(target=interrupt, args=(command, tree, env, book))
    child.start()
    child.join(75)
    assert child.exitcode == 73, f"interruption failed, exit code {child.exitcode}"
    # Closing the temporary receipt can lag the helper exit slightly.
    until = time.monotonic() + 3
    while list(spool.glob("skyforge-link-*.tmp")) and time.monotonic() < until:
        time.sleep(0.01)
    assert not list(spool.glob("skyforge-link-*.tmp"))
    assert book.read_bytes() == b"SFLINK05", "an interrupted worker left a handoff"
    abandoned, = spool.glob("skyforge-objects-*")
    before = aliases(abandoned)
    assert before
    build("after_crash", 92, command, tree, env, warm=False)
    assert len(list(spool.glob("skyforge-objects-*"))) == 2
    build("private_edit", 93, command, tree, env, warm=True, resumed=True)
    time.sleep(11)
    assert list(spool.glob("skyforge-objects-*")) == [abandoned]
    assert aliases(abandoned) == before and book.read_bytes() == b"SFLINK05"
    # Move only the abandoned spool in this disposable profile to model
    # cleanup. The consumed name must still not authorize a stale history.
    quarantine = root / "abandoned"
    if (abandoned.resolve().parent != spool.resolve()
            or quarantine.resolve().parent != root.resolve() or quarantine.exists()):
        raise RuntimeError("unexpected location for the disposable spool")
    abandoned.rename(quarantine)
    build("reclaim", 94, command, tree, env, warm=False)
    time.sleep(11)
    assert book.stat().st_size > 8
    build("recovered", 95, command, tree, env, warm=True)

    # Request 32 retires the compiler and the automatic host together.
    # The next command should see a completed seal without waiting for
    # idle expiry or colliding with the old private directory.
    for value in range(96, 127):
        build("rotate", value, command, tree, env, warm=True, resumed=True)
    sealed = book.read_bytes()
    assert len(sealed) > 8 and sealed[:8] == b"SFLINK05", "worker did not retire cleanly"
    assert not list(spool.glob("skyforge-link-*.tmp")), "retired host still owns a receipt"
    assert not list(spool.glob("skyforge-objects-*")), "retired host still owns its spool"
    build("rotated", 127, command, tree, env, warm=True)
    build("retired_edit", 128, command, tree, env, warm=True, resumed=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path, default=ROOT / "target/experiment/release/skyforge.exe")
    parser.add_argument("--cpus", type=int, nargs="+")
    args = parser.parse_args()
    if os.name != "nt" or not args.launcher.with_name("skyforge-native-session-v1").is_file():
        parser.error("requires a prepared x64 MSVC --bitcode launcher")
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            probe(Path(tmp), args.launcher.resolve())
        finally:
            time.sleep(11)
        assert not list((Path(tmp) / "spool").glob("skyforge-objects-*"))
        assert not list((Path(tmp) / "spool").glob("skyforge-link-*.tmp"))
