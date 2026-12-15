"""Compare cached Cargo diagnostics and invalidation with the fresh-unit switch off and on."""
import argparse
import os
from pathlib import Path
import socket
import subprocess
import tempfile

from check_graph import write
from check_session import session
from rustc import STABLE


FRESH = "spawned=0 reused=0 fallback=0"
EMPTY = b'{"$message_type":"unused_extern","lint_level":"force-warn","unused_extern_names":[]}'


def check(launcher, root, switch):
    cargo = Path(subprocess.check_output(
        ["rustup", "which", "--toolchain", STABLE, "cargo"], text=True).strip())
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SKYFORGE_", "RUSTC", "CARGO", "RUST_TEST_", "GIT_"))
           and k not in {"RUSTFLAGS", "RUSTDOCFLAGS", "MAKEFLAGS", "MFLAGS"}}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        env["SKYFORGE_PORT"] = str(sock.getsockname()[1])
    tree, target = root / "app", root / "target"
    env.update(CARGO_HOME=str(root / "home"), CARGO_TARGET_DIR=str(target),
               CARGO_TERM_COLOR="never", RUSTUP_TOOLCHAIN=STABLE,
               PATH=str(cargo.parent) + os.pathsep + env["PATH"],
               SKYFORGE_SESSION_TRACE="1", SKYFORGE_SESSION_IDLE="60",
               SKYFORGE_IDLE_SECS="2", SKYFORGE_FRESH_UNITS=switch, SKYFORGE_STREAM_DRIVER=switch)
    write(tree / "Cargo.toml", '[package]\nname="app"\nversion="0.1.0"\nedition="2021"\n'
          '[workspace]\n[dependencies]\nsupport={path="support"}\n')
    write(tree / "support/Cargo.toml", '[package]\nname="support"\nversion="0.1.0"\nedition="2021"\n')
    source = write(tree / "support/src/lib.rs", 'pub fn value() -> u8 { 7 }')
    write(tree / "src/lib.rs", """#[test]
fn observe() {
    let cached_warning_probe = 1;
    assert_eq!(support::value().to_string(), std::fs::read_to_string("expected").unwrap());
}
""")
    expected = write(tree / "expected", "7")
    subprocess.run([cargo, "generate-lockfile", "--offline"], env=env, cwd=tree, check=True)
    with session(launcher, env, tree, "--lib") as (request, _):
        request("graph_hit=0", "1 passed", "cached_warning_probe")
        request("graph_hit=1", FRESH, "1 passed", "cached_warning_probe")
        cache, = target.rglob("output-test-lib-app")
        original = cache.read_bytes()
        # Exercise CRLF, a long line crossing buffers, and a final unterminated line.
        cache.write_bytes(EMPTY + b"\r\nmixed-probe " + b"x" * 16384 + b"\nlast-probe")
        request("graph_hit=1", FRESH, "1 passed", "mixed-probe", "last-probe")
        cache.unlink()
        output = request("graph_hit=1", FRESH, "1 passed")
        if any(marker in output for marker in ("mixed-probe", "last-probe", "cached_warning_probe")):
            raise RuntimeError("replayed a missing diagnostic cache")
        cache.write_bytes(original)

        # The parent has already calculated this dependency's in-memory fingerprint.
        # Cargo must recreate the missing directory and regenerate its contents.
        fingerprint, = target.rglob("lib-support")
        directory = fingerprint.parent.resolve()
        if target.resolve() not in directory.parents:
            raise RuntimeError("unexpected fingerprint location")
        directory.rename(root / "old-fingerprint")
        request("graph_hit=1", "1 passed", r"(spawned|reused|fallback)=[1-9]")
        if not fingerprint.is_file():
            raise RuntimeError("missing dependency fingerprint after rebuild")
        write(source, 'pub fn value() -> u8 { 8 }')
        write(expected, "8")
        request("graph_hit=1", "1 passed", "cached_warning_probe")
        request("graph_hit=1", FRESH, "1 passed", "cached_warning_probe")
        cache.write_bytes(b"\xff\n")
        request("UTF-8", failure=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("launcher", type=Path)
    args = parser.parse_args()
    for switch in ("0", "1"):
        with tempfile.TemporaryDirectory(prefix="skyforge replay ") as tmp:
            check(args.launcher.resolve(), Path(tmp).resolve(), switch)
    print("Fresh diagnostics, missing fingerprints, edits and invalid UTF-8 passed in both modes.")
