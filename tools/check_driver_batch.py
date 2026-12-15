"""Exercise overlapping driver validation on local NTFS with disposable binaries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

from check_graph import sparse_fixture, write
from check_session import session
from rustc import STABLE


def check(launcher, root):
    # The last byte of a private copy is an inert test marker. Keep the
    # installed toolchain untouched, including when source and temp share a disk.
    bin_dir = root / "bin"
    bin_dir.mkdir()
    for name in {launcher.name, "cargo-skyforge.exe", "skyforge-cargo.exe", "skyforge-rustc.exe"}:
        shutil.copyfile(launcher.with_name(name), bin_dir / name)
    driver = bin_dir / "skyforge-rustc.exe"
    with driver.open("ab") as out:
        out.write(b"skyforge-test-a")

    def edit(marker):
        before = driver.stat()
        with driver.open("r+b") as out:
            out.seek(-1, os.SEEK_END)
            out.write(marker)
        os.utime(driver, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = driver.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_ino, after.st_size, after.st_mtime_ns):
            raise RuntimeError("driver edit changed file identity, length or mtime")

    cargo = Path(subprocess.check_output(
        ["rustup", "which", "--toolchain", STABLE, "cargo"], text=True).strip())
    home = root / "home"
    sparse_fixture(home)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SKYFORGE_", "RUSTC", "CARGO", "RUST_TEST_", "GIT_"))
           and k not in {"RUSTFLAGS", "RUSTDOCFLAGS", "MAKEFLAGS", "MFLAGS"}}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        env["SKYFORGE_PORT"] = str(sock.getsockname()[1])
    env.update(CARGO_HOME=str(home), PATH=str(cargo.parent) + os.pathsep + env["PATH"],
               CARGO_TERM_COLOR="never", RUSTUP_TOOLCHAIN=STABLE, SKYFORGE_SESSION_IDLE="60",
               SKYFORGE_IDLE_SECS="2", SKYFORGE_BATCH_VALIDATION="1", SKYFORGE_STREAM_DRIVER="1",
               SKYFORGE_BATCH_DRIVER="1", SKYFORGE_RUSTC_WORKERS="0", SKYFORGE_TRACE="1",
               SKYFORGE_SESSION_TRACE="1")
    requests, keys = [], []
    with ExitStack() as stack:
        for i in range(2):
            tree = root / f"app-{i}"
            write(tree / "Cargo.toml", '[package]\nname="app"\nversion="0.1.0"\nedition="2021"\n'
                  '[workspace]\n[dependencies]\nsfgraph="=1.0.0"\n')
            write(tree / "src/lib.rs", '#[test] fn observe(){assert_eq!(sfgraph::VALUE,"reg");}')
            subprocess.run([cargo, "generate-lockfile", "--offline"], env=env, cwd=tree, check=True)
            request, _ = stack.enter_context(session(bin_dir / launcher.name, env, tree, "--lib", "--no-run"))
            text = request("graph_hit=0")
            keys.append(re.search(r"registry check_id=([a-f0-9]{64})", text)[1])
            requests.append(request)
        if keys[0] != keys[1]:
            raise RuntimeError("identical driver and registry inputs received different keys")
        gate = home / "skyforge" / ("check-" + keys[0])
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))

        def pair(*expected):
            barrier = threading.Barrier(2, timeout=10)

            def invoke(request):
                barrier.wait()
                return request(*expected)

            return "".join(pool.map(invoke, requests))

        def overlap():
            for _ in range(8):
                text = pair("graph_hit=1")
                if all(f"validator={1-peer} validated_peer={peer} driver_guard=1" in text for peer in (0, 1)):
                    return
            raise RuntimeError(f"no driver validation joined\n{text}")

        def private():
            text = pair("graph_hit=1", "validator=0 validated_peer=0")
            if "driver_guard=1" in text:
                raise RuntimeError("joined without overlapping guards")

        overlap()
        if gate.exists():
            raise RuntimeError("left a reusable receipt")
        with driver.open("r+b"):
            private()
        # A same-size edit must fail both clients even with a stale receipt.
        gate.write_bytes(bytes.fromhex(keys[0]))
        edit(b"b")
        text = pair("graph_hit=0", "compiler contents changed")
        gate.unlink()
        new = re.findall(r"registry check_id=([a-f0-9]{64})", text)
        if len(new) != 2 or new[0] != new[1] or new[0] == keys[0]:
            raise RuntimeError("driver bytes did not participate in the validation key")
        # With normal admission, a failing leader cannot authorize the peer.
        edit(b"c")
        pair("graph_hit=0", "compiler contents changed")
        overlap()
        # A different file with equal bytes is safe to validate privately.
        replacement = root / "replacement.exe"
        shutil.copy2(driver, replacement)
        os.replace(replacement, driver)
        private()
        edit(b"d")
        pair("graph_hit=0", "compiler contents changed")
    print("Overlapping driver checks, writer conflicts, stale receipts and replacements passed.")


if __name__ == "__main__":
    if os.name != "nt":
        sys.exit("driver batching requires Windows and local NTFS")
    with tempfile.TemporaryDirectory(prefix="sf-driver-") as tmp:
        folder = Path(tmp).resolve()
        try:
            check(Path(sys.argv[1]).resolve(), folder)
        finally:
            # The broker can still be running from our private copy
            # until its idle timeout. Wait only for this file to close.
            wrapper = folder / "bin" / "cargo-skyforge.exe"
            deadline = time.monotonic() + 15
            while True:
                try:
                    wrapper.unlink(missing_ok=True)
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.1)
