"""End-to-end checks through the prepared stable Skyforge launcher."""
import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import tempfile
import threading

from check_graph import sparse_fixture
from rustc import STABLE, SUFFIX


def stop_tree(child):
    # The launcher waits for Cargo, which in turn owns compiler workers.
    # Killing only the launcher can leave our output pipe open indefinitely.
    if child.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], check=False)
        else:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@contextmanager
def session(launcher, env, tree, *args):
    cmd = [launcher, "session", "test", "--frozen", "--release", *args]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          cwd=tree, env=env, text=True, encoding="utf-8", errors="replace",
                          start_new_session=os.name != "nt") as child:
        timer = threading.Timer(120, stop_tree, args=(child,))
        timer.start()
        cycle = 0
        history = []

        def request(*look_for, failure=False):
            nonlocal cycle
            if cycle:
                child.stdin.write("\n")
                child.stdin.flush()
            cycle += 1
            lines = []
            ready = False
            for line in child.stdout:
                lines.append(line)
                if line.strip() == f"skyforge: ready cycle={cycle}":
                    ready = True
                    break
            result = "".join(lines)
            if (ready == failure or (failure and not child.wait())
                    or not all(re.search(pattern, result) for pattern in look_for)):
                prior = "".join(history)
                raise RuntimeError(f"unexpected session outcome on command {cycle}\n{prior}{result}")
            history.extend(line for line in lines if line.startswith("skyforge: "))
            return result

        try:
            yield request, child
        finally:
            try:
                if child.poll() is None:
                    child.stdin.close()
                    try:
                        child.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        stop_tree(child)
                        raise
            finally:
                timer.cancel()


def check_sccache(launcher, cargo, env, tree):
    # Exercise Cargo's actual project config and registry resolution without
    # depending on a globally installed cache or an external service.
    home = tree / "home"
    sparse_fixture(home)
    (tree / "src").mkdir()
    (tree / ".cargo").mkdir()
    (tree / "Cargo.toml").write_text(
        '[package]\nname="cached"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
        '[dependencies]\nsfgraph="=1.0.0"\n')
    source = tree / "src/lib.rs"
    source.write_text('#[test] fn check() { assert_eq!(sfgraph::VALUE, "reg"); }')
    subprocess.run([cargo, "generate-lockfile", "--offline"], env=dict(env, CARGO_HOME=str(home)),
                   cwd=tree, check=True)
    marker = tree / "called"
    wrapper = tree / ("sccache" + SUFFIX)
    (tree / "wrapper.rs").write_text("""
fn main() {
    let mut command = std::env::args_os().skip(1);
    let rustc = command.next().unwrap();
    let args: Vec<_> = command.collect();
    assert!(args.windows(2).any(|a| a[0] == "--crate-name" && a[1] == "sfgraph"));
    for key in ["CARGO_INCREMENTAL", "CARGO_BUILD_INCREMENTAL"] {
        assert_ne!(std::env::var(key).as_deref(), Ok("1"));
    }
    std::fs::write(std::env::var_os("SF_CACHE_MARKER").unwrap(), "sfgraph").unwrap();
    let status = std::process::Command::new(rustc).args(args).status().unwrap();
    std::process::exit(status.code().unwrap_or(1));
}
""", encoding="ascii")
    subprocess.run([cargo.with_name("rustc" + SUFFIX), "wrapper.rs", "-o", wrapper],
                   cwd=tree, env=env, check=True)
    (tree / ".cargo/config.toml").write_text('[build]\nrustc-wrapper="sccache"\n')
    child = dict(env, PATH=str(tree) + os.pathsep + env["PATH"], CARGO_HOME=str(home),
                 CARGO_INCREMENTAL="1", SF_CACHE_MARKER=str(marker))
    with session(launcher, child, tree, "--lib") as (request, _):
        request("1 passed", "spawned=1 reused=0 fallback=1")
        if marker.read_text() != "sfgraph":
            raise RuntimeError("registry compilation skipped the configured wrapper")
        marker.unlink()
        source.write_text('#[test] fn changed() { assert_eq!(sfgraph::VALUE.len(), 3); }')
        request("test changed ... ok", "graph_hit=1", "spawned=0 reused=1 fallback=0")
        if marker.exists():
            raise RuntimeError("fresh dependency was rebuilt")
    # An empty environment selection takes precedence over project config.
    reset = dict(child, RUSTC_WRAPPER="", CARGO_TARGET_DIR=str(tree / "reset"))
    with session(launcher, reset, tree, "--lib") as (request, _):
        request("1 passed", "spawned=1 reused=0 fallback=1")
        if marker.exists():
            raise RuntimeError("ignored an explicit wrapper reset")
    missing = dict(child, RUSTC_WRAPPER=str(tree / "absent" / ("sccache" + SUFFIX)))
    with session(launcher, missing, tree, "--lib") as (request, _):
        request("missing sccache wrapper", failure=True)


def check(launcher, tree):
    cargo = Path(subprocess.check_output(
        ["rustup", "which", "--toolchain", STABLE, "cargo"], text=True).strip())
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SKYFORGE_", "RUSTC", "CARGO", "RUST_TEST_", "GIT_"))
           and k not in {"RUSTFLAGS", "MAKEFLAGS", "MFLAGS"}}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        env["SKYFORGE_PORT"] = str(s.getsockname()[1])
    env.update(RUSTUP_TOOLCHAIN=STABLE, PATH=str(cargo.parent) + os.pathsep + env["PATH"],
               CARGO_HOME=str(tree / "home"), CARGO_TERM_COLOR="never", SKYFORGE_SESSION_TRACE="1",
               SKYFORGE_SESSION_IDLE="60", SKYFORGE_JOBS="1", SKYFORGE_LINK_JOBS="1",
               SKYFORGE_IDLE_SECS="2")
    (tree / "src").mkdir()
    (tree / "tests").mkdir()
    manifest = tree / "Cargo.toml"
    manifest.write_text('[package]\nname="local"\nversion="0.1.0"\nedition="2021"\n[workspace]\n')
    source = tree / "src/lib.rs"
    source.write_text('pub fn current() -> i32 { 1 }')
    (tree / "tests/isolated.rs").write_text("""
#[test]
fn observe() {
    let here = std::env::current_dir().unwrap();
    assert_eq!(here, std::path::Path::new(env!("CARGO_MANIFEST_DIR")));
    assert!(option_env!("RUSTC_BOOTSTRAP").is_none());
    use std::sync::atomic::{AtomicBool,Ordering};
    static USED: AtomicBool = AtomicBool::new(false);
    assert!(!USED.swap(true, Ordering::SeqCst));
    assert_eq!(local::current().to_string(), std::fs::read_to_string("expected").unwrap());
}
""", encoding="ascii")
    expected = tree / "expected"
    expected.write_text("1")

    def lock():
        subprocess.run([cargo, "generate-lockfile", "--offline"], env=env, cwd=tree, check=True)
    lock()
    with session(launcher, env, tree, "--test", "isolated") as (request, _):
        request("1 passed", "graph_hit=0", "spawned=2")
        request("1 passed", "graph_hit=1", "spawned=0 reused=0 fallback=0")
        # A public ABI change must recompile the code that consumes it.
        source.write_text('pub fn current() -> u64 { 7 }')
        expected.write_text("7")
        request("1 passed", "graph_hit=1", "reused=2")
        # An unchanged binary must still run and propagate a test failure.
        expected.write_text("8")
        request("test observe ... FAILED", failure=True)

    expected.write_text("7")
    with session(launcher, env, tree, "--test", "isolated") as (request, _):
        request("1 passed")
        source.write_text('pub fn current() -> u64 { 8 }')
        expected.write_text("8")
        request("1 passed", "spawned=2")
        source.write_text('pub fn current() -> u64 { false }')
        request("mismatched types", failure=True)

    source.write_text('pub fn current() -> u64 { 9 }')
    expected.write_text("9")
    with session(launcher, dict(env, SKYFORGE_SESSION_IDLE="1"), tree, "--test", "isolated") as (request, child):
        request("1 passed")
        if child.wait(timeout=10):
            raise RuntimeError("idle session exited unsuccessfully")

    # Use one parent, one target override and the same package name. Cargo
    # normally rebases dep-info under each workspace. An older second tree
    # must not appear fresh against the first one's fingerprints.
    shared = tree / "shared-target"
    both = dict(env, CARGO_TARGET_DIR=str(shared))
    for copy, number in [("left", 11), ("right", 22), ("left", 11)]:
        root = tree / copy
        if not root.exists():
            (root / "src").mkdir(parents=True)
            (root / "Cargo.toml").write_bytes(manifest.read_bytes())
            (root / "Cargo.lock").write_bytes((tree / "Cargo.lock").read_bytes())
            unit = root / "src/lib.rs"
            unit.write_text('#[test] fn same_name() { assert_eq!(std::fs::read_to_string("value").unwrap(), "'
                            + str(number) + '"); }')
            os.utime(unit, (1600000000, 1600000000))
            (root / "value").write_text(str(number))
        with session(launcher, both, tree, "--manifest-path", f"{copy}/Cargo.toml", "--lib",
                     "--config", 'build.build-dir="shared-build"') as (request, _):
            request("1 passed")
    # Cargo can put fingerprints under each unit's build directory.
    if len(list(shared.glob("skyforge-session*/*/release"))) != 2:
        raise RuntimeError("workspace targets were not isolated")
    if any((tree / "shared-build").rglob("*")):
        raise RuntimeError("workspace build directories were not isolated")

    # More test binaries than slots. Repeated edits should keep both selected
    # commands hot without spawning a temporary worker for every other test.
    for i in range(7):
        (tree / f"tests/t{i}.rs").write_text(
            '#[test] fn observe() { assert_eq!(local::current().to_string(), '
            'std::fs::read_to_string("expected").unwrap()); }')
    with session(launcher, env, tree, "--tests") as (request, _):
        request("graph_hit=0")
        for value in range(10, 14):
            source.write_text(f"pub fn current() -> u64 {{ {value} }}")
            expected.write_text(str(value))
            counts = "fallback=8" if value == 10 else "spawned=0 reused=2 fallback=8"
            result = request("graph_hit=1", counts)
            if result.count("test observe ... ok") != 8:
                raise RuntimeError(f"missing integration tests\n{result}")
    for i in range(7):
        (tree / f"tests/t{i}.rs").unlink()

    if os.name == "nt" and "host: x86_64-pc-windows-msvc" in subprocess.check_output(
            [cargo, "-Vv"], text=True, env=env).splitlines():
        # Only the repeat is eligible for a backend limit. Neither the
        # presence of the old image nor a failed check can validate an edit.
        child = dict(env, SKYFORGE_TRACE="1", CARGO_TARGET_DIR=str(tree / "job-caps"))
        with session(launcher, child, tree, "--lib", "--no-run") as (request, _):
            request("warm_cap=0", "graph_hit=0")
            source.write_text("pub fn current() -> u64 { 14 }")
            request(r"backend_jobs=[12] .*warm_cap=2", "graph_hit=1")
            source.write_text("pub fn current() -> u64 { true }")
            request("mismatched types", failure=True)
        source.write_text("pub fn current() -> u64 { 15 }")
        with session(launcher, dict(child, SKYFORGE_BACKEND_JOBS="1"),
                     tree, "--lib", "--no-run") as (request, _):
            request(r"backend_jobs=1 .*warm_cap=0")

    # Toolchain and compiler overrides must never be silently replaced.
    override = subprocess.run([launcher, "session", "test", "--frozen"], cwd=tree,
                              env=dict(env, RUSTC=str(cargo.with_name("rustc" + SUFFIX))),
                              capture_output=True, text=True)
    if not override.returncode or "override" not in override.stderr:
        raise RuntimeError("ignored custom compiler")
    (tree / ".cargo").mkdir()
    (tree / ".cargo/config.toml").write_text('[build]\nrustc="custom-compiler"\n')
    with session(launcher, env, tree, "--test", "isolated") as (request, _):
        request("selects its own compiler", failure=True)
    (tree / ".cargo/config.toml").unlink()

    # Loaded procedural macro libraries carry state. Their consumers must use
    # independent compiler processes, even if nothing else in the graph changes.
    macro = tree / "macro"
    (macro / "src").mkdir(parents=True)
    (macro / "Cargo.toml").write_text(
        '[package]\nname="example_macro"\nversion="0.1.0"\nedition="2021"\n[lib]\nproc-macro=true\n')
    (macro / "src/lib.rs").write_text("""
use std::sync::atomic::{AtomicBool,Ordering};
#[proc_macro]
pub fn number(_: proc_macro::TokenStream) -> proc_macro::TokenStream {
    static USED: AtomicBool = AtomicBool::new(false);
    assert!(!USED.swap(true,Ordering::SeqCst));
    "9".parse().unwrap()
}
""", encoding="ascii")
    with manifest.open("a") as f:
        f.write('[dependencies]\nexample_macro={path="macro"}\n')
    lock()
    source.write_text("pub fn current() -> u64 { example_macro::number!() }")
    expected.write_text("9")
    with session(launcher, env, tree, "--test", "isolated") as (request, _):
        request("1 passed", "spawned=0 reused=0")
        source.write_text("pub fn current() -> u64 { example_macro::number!() + 1 }")
        expected.write_text("10")
        request("1 passed", "graph_hit=1", "spawned=0 reused=0")

    check_sccache(launcher, cargo, env, tree / "sccache-project")
    print("Session ABI edits, copy isolation, failures, recovery, idle exit, overrides, macros and sccache passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("launcher", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="skyforge session ") as tmp:
        check(args.launcher.resolve(), Path(tmp).resolve())
