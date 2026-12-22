"""Check cross-copy registry reuse and checkout-specific values without network access."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import benchmark
from check_graph import replace, sparse_fixture, write
from compare import isolated_cache, port
from oss import counters
from rustc import STABLE
from session_bench import LAUNCHER


def run(launcher, tree, env, snapshot, hit, eligible, *, release=True):
    # Enter requests a second, unchanged build. EOF then closes the session.
    before = snapshot() if snapshot else None
    child = subprocess.run(
        [launcher, "session", "test", *(["--release"] if release else []), "--offline", "--locked", "--lib",
         "--", "--format=pretty"], input="\n", cwd=tree, env=env, text=True, timeout=120,
        encoding="utf-8", errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output = child.stdout
    cycles = [counters(line) for line in output.splitlines()
              if line.startswith("skyforge: session cycle=")]
    if (child.returncode or output.count("test copy_values ... ok") != 2
            or [c["graph_hit"] for c in cycles] != [0, 1]):
        raise RuntimeError(f"failed test session in {tree}\n{output}")
    first, unchanged = cycles
    if any(unchanged[k] for k in ("registry_hits", "registry_stores", "cache_paths")):
        raise RuntimeError(f"unchanged target performed registry work\n{output}")
    if snapshot:
        after = snapshot()
        delta = {k: after[k] - before[k] for k in before}
        if (delta["rust_cache_hits"] != int(hit) or delta["rust_cache_misses"] != int(not hit)
                or any(delta[k] for k in ("cache_errors", "cache_read_errors", "cache_write_errors"))
                or (eligible and not first["cache_paths"])):
            raise RuntimeError(f"unexpected sccache reuse in {tree}: {delta}\n{output}")
    elif ((hit is not None and first["registry_hits"] != hit)
          or first["registry_stores"] + first["registry_hits"] != eligible):
        raise RuntimeError(f"unexpected registry reuse in {tree}\n{output}")
    if first["registry_hits"]:
        dep, = (tree / "target").rglob("sfgraph-*.d")
        if Path(dep.read_text(encoding="utf-8").split(": ", 1)[0]) != dep:
            raise RuntimeError("dep-info points to another checkout")
    return first


def check(launcher, root, base, kind, expression, cached):
    home = root / "home"
    env = dict(base, CARGO_HOME=str(home), SKYFORGE_PORT=str(port()), SKYFORGE_SESSION_TRACE="1",
               SKYFORGE_SESSION_IDLE="30", SKYFORGE_IDLE_SECS="2")
    eligible = {"pure": 1, "parallel": 1, "internal": 1, "dependency": 2}.get(kind, 0)
    # The pure crate has no environment dependencies. Exercise each macro
    # separately so observing one cannot hide an incorrect hit for the other.
    source = ('pub const REV: &str = "old";\n'
              f'pub const HERE: Option<&str> = {expression};\n')
    if kind in ("env", "option_env"):
        source += """
const _: () = assert!(option_env!("CARGO_SKYFORGE_ENV_V1").is_none());
"""
    if kind == "external":
        source = source.replace('"old"', 'include_str!("../../external.txt")')
    if kind == "internal":
        source = source.replace('"old"', 'concat!(env!("CARGO_PKG_VERSION"), include_str!("../note"))')
    if kind == "assembly":
        source += 'core::arch::global_asm!("");\n'
    if kind == "collision":
        source += 'pub const USER_VALUE: &str = env!("CARGO_SKYFORGE_ENV_V1");\n'
    if kind == "dependency":
        _, manifest = sparse_fixture(home, b'pub const REV: &str = "old";', package="sfinner")
        source = source.replace('"old"', 'sfinner::REV')
        sparse_fixture(home, source.encode("ascii"), dep="sfinner")
    else:
        _, manifest = sparse_fixture(home, source.encode("ascii"))
    expected = 'None' if expression == "None" else 'Some(env!("CARGO_RUSTC_CURRENT_DIR"))'
    names = ["a", "b"]
    if kind == "parallel":
        names.append("c")
    if kind in ("internal", "dependency"):
        names.append("changed")
    if kind == "pure":
        if not cached:
            names.extend(["corrupt", "repaired"])
        names.append("changed")
    with (isolated_cache(root, env) if cached else nullcontext((None, None))) as (snapshot, _):
        for name in names:
            tree = root / name
            write(tree / "Cargo.toml", """[package]
name="probe"
version="0.1.0"
edition="2021"
[workspace]
[dependencies]
sfgraph="=1.0.0"
""")
            config = '[env]\nCARGO_RUSTC_CURRENT_DIR={value="",relative=true}\n'
            if kind == "collision":
                config += 'CARGO_SKYFORGE_ENV_V1="1"\nSKYFORGE_REGISTRY_RECORD="v1"\n'
            write(tree / ".cargo/config.toml", config)
            write(tree / "src/lib.rs", """
#[test]
fn copy_values() {
    assert_eq!(std::path::Path::new(env!("CARGO_RUSTC_CURRENT_DIR")),
               std::env::current_dir().unwrap());
    assert_eq!(sfgraph::HERE, EXPECTED);
    assert_eq!(sfgraph::REV, std::fs::read_to_string("expected").unwrap());
}
""".replace("EXPECTED", expected))
            if name == "changed" and kind in ("pure", "dependency"):
                # Same path, byte count and mtime, but different contents.
                # A new target forces Cargo to request the dependency again.
                replace(manifest.parent / "src/lib.rs", b'"old"', b'"new"')
            if name == "corrupt":
                blob, = (home / "skyforge/registry-v1").glob("?" * 64)
                data = bytearray(blob.read_bytes())
                data[-33] ^= 1  # change metadata without changing size or checksum field
                blob.write_bytes(data)
            changed = name == "changed" or (kind == "external" and name == "b")
            value = "new" if changed else "old"
            if kind == "external":
                write(manifest.parent.parent / "external.txt", value)
            if kind == "internal":
                if name == "changed":
                    replace(manifest.parent / "note", b"old", b"new")
                value = "1.0.0" + value
            write(tree / "expected", value)
            subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=tree, env=env, check=True)
            if kind == "internal" and name == "a":
                subprocess.run(["cargo", "fetch", "--offline", "--locked"], cwd=tree, env=env, check=True)
                write(manifest.parent / "note", "old")
            if kind != "parallel":
                expected_hits = eligible if name in ("b", "repaired") else 0
                run(launcher, tree, env, snapshot, expected_hits, eligible)
        if kind == "parallel":
            with ThreadPoolExecutor(max_workers=len(names)) as pool:
                rows = list(pool.map(lambda n: run(launcher, root / n, env, None, None, 1), names))
            if sum(r["registry_stores"] for r in rows) != 1:
                raise RuntimeError(f"expected one registry producer: {rows}")
    print(f"{'sccache' if cached else 'native'} {kind} passed")


def check_registry_paths(launcher, root, base):
    """Compare a changed registry path with independent compilation on GNU/Linux."""
    home, tree = root / "home", root / "app"
    env = dict(base, CARGO_HOME=str(home), SKYFORGE_PORT=str(port()), SKYFORGE_SESSION_TRACE="1",
               SKYFORGE_IDLE_SECS="2", CARGO_BUILD_JOBS="1", CARGO_PROFILE_RELEASE_DEBUG="0")
    _, manifest = sparse_fixture(home, b'pub fn note() -> &\'static str { include_str!("empty/../note") }\n')
    write(tree / "Cargo.toml", '[package]\nname="probe"\nversion="0.1.0"\nedition="2021"\n'
          '[workspace]\n[dependencies]\nsfgraph="=1.0.0"\n')
    write(tree / "src/lib.rs", '#[test] fn copy_values() { assert_eq!(sfgraph::note(), "ok"); }\n')
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=tree, env=env, check=True)
    subprocess.run(["cargo", "fetch", "--frozen"], cwd=tree, env=env, check=True)
    source = manifest.parent / "src"
    write(source / "note", "ok")
    empty = source / "empty"
    empty.mkdir()

    def build(label, enabled=True, hits=0):
        checkout = root / label
        shutil.copytree(tree, checkout)
        settings = dict(env, SKYFORGE_REGISTRY_REUSE=str(int(enabled)))
        run(launcher, checkout, settings, None, hits, int(enabled))
        hashes = []
        for suffix in ("rmeta", "rlib"):
            output, = (checkout / "target").rglob("libsfgraph-*." + suffix)
            hashes.append(hashlib.sha256(output.read_bytes()).hexdigest())
        return hashes

    def rejected(label, error, enabled):
        checkout = root / f"{label}-{enabled}"
        shutil.copytree(tree, checkout)
        settings = dict(env, SKYFORGE_REGISTRY_REUSE=str(int(enabled)))
        result = subprocess.run([launcher, "session", "test", "--release", "--frozen", "--lib"],
                                cwd=checkout, env=settings, input="", text=True, capture_output=True, timeout=60)
        if result.returncode == 0 or error not in result.stderr:
            raise RuntimeError(f"{label} directory was accepted or misdiagnosed with reuse={enabled}"
                               f"\n{result.stderr[-800:]}")

    original = build("prime")
    if original != build("warm", hits=1):
        raise RuntimeError("positive registry control changed the archive")
    # The file still exists, but resolving the recorded compiler input now
    # fails at the empty directory, before '..' can return to its parent.
    empty.rmdir()
    for enabled in (False, True):
        rejected("missing", "os error 2", enabled)
    empty.mkdir()
    permissions = empty.stat().st_mode & 0o777
    try:
        empty.chmod(0o644)
        if not os.access(empty, os.X_OK):
            for enabled in (False, True):
                rejected("inaccessible", "os error 13", enabled)
    finally:
        empty.chmod(permissions)
    if original != build("restored", hits=1):
        raise RuntimeError("restoring the include directory changed the outputs")
    registry = home / "registry/src"
    assert registry.resolve() == registry
    moved = root / "relocated"
    registry.rename(moved)
    registry.symlink_to(moved, target_is_directory=True)
    reference = build("relocated_ref", enabled=False)
    if original == reference:
        raise RuntimeError("relocation did not exercise the non-debug compilation directory")
    if reference != build("relocated_producer") or reference != build("relocated_peer", hits=1):
        raise RuntimeError("non-debug metadata retained the old compilation directory")
    print("empty include directory and non-debug registry relocation passed")


def check_resolution(launcher, root, base, workers):
    """Let Cargo resolve a mutable lockfile, then cache only validated dirty units."""
    from check_persistent import run as invoke

    home = root / "cargo"
    profile = root / "profile"
    profile.mkdir()
    env = dict(base, CARGO_HOME=str(home), CARGO_NET_OFFLINE="true", CARGO_BUILD_JOBS="1",
               SKYFORGE_SESSION_TRACE="1", SKYFORGE_PORT=str(port()), RUST_TEST_THREADS="1",
               SKYFORGE_RUSTC_WORKERS=str(workers), SKYFORGE_IDLE_SECS="2")
    env.setdefault("RUSTUP_HOME", str(Path.home() / ".rustup"))
    env["LOCALAPPDATA" if os.name == "nt" else "HOME"] = str(profile)
    sparse_fixture(home, b"pub fn value() -> usize { 100 }\n")
    index, _ = sparse_fixture(home, b"pub fn value() -> usize { 150 }\n", version="1.0.1")
    sparse_fixture(home, b"pub fn value() -> usize { 200 }\n", package="sfother")
    first, other = root / "first", root / "other"
    manifest = '[package]\nname="sfapp"\nversion="0.1.0"\nedition="2021"\n[workspace]\n[dependencies]\n'
    write(first / "Cargo.toml", manifest + 'sfgraph="1"\n')
    write(first / "src/lib.rs", """
#[test] fn resolved() {
    assert_eq!(sfgraph::value().to_string(), std::fs::read_to_string("expected").unwrap());
}
""")
    write(first / "expected", "100")
    invoke(["cargo", "generate-lockfile", "--offline"], first, env)
    invoke(["cargo", "update", "-p", "sfgraph", "--precise", "1.0.0", "--offline"], first, env)
    shutil.copytree(first, other)

    def build(tree, cycle, hits, stores):
        # No --locked, --offline, --frozen or persistence flag. The
        # environment keeps every request offline, including on CI.
        _, log = invoke([launcher, "test", "--release", "--lib"], tree, env,
                        required_stdout="test resolved ... ok")
        reports = [counters(s) for s in log.splitlines() if s.startswith("skyforge: session cycle=")]
        if len(reports) != 1:
            raise RuntimeError(f"expected one prepared Cargo session cycle\n{log[-1500:]}")
        report = reports[0]
        observed = tuple(report[k] for k in ("cycle", "graph_hit", "registry_hits", "registry_stores"))
        if observed != (cycle, 0, hits, stores) or report["registry_candidates"] != hits + stores:
            raise RuntimeError(f"unexpected fresh resolution {observed}\n{log[-1500:]}")
        if tree == other and cycle == 2 and report["reused"] != workers:
            raise RuntimeError(f"unexpected compiler handoff\n{log[-1500:]}")
        if cycle == 3 and workers and ("graph invalidated" not in log or "Cargo.lock" not in log):
            raise RuntimeError(f"missed lockfile invalidation before worker transfer\n{log[-1500:]}")

    try:
        build(first, 1, 0, 1)
        build(other, 1, 1, 0)
        if workers:
            with (other / "src/lib.rs").open("a") as stream:
                stream.write("\nconst _: usize = 1;\n")
        build(other, 2, 0, 0)
        # Upgrade only Cargo.lock under the original semver requirement.
        # The host, Cargo command and manifest all stay the same.
        lockfile = other / "Cargo.lock"
        before = lockfile.stat()
        index_before = index.read_bytes()
        invoke(["cargo", "update", "-p", "sfgraph", "--precise", "1.0.1", "--offline"], other, env)
        if ('version = "1.0.1"' not in lockfile.read_text()
                or before.st_size != lockfile.stat().st_size or index_before != index.read_bytes()):
            raise RuntimeError("expected a locked version change with a fixed sparse index and lockfile size")
        os.utime(lockfile, ns=(before.st_atime_ns, before.st_mtime_ns))
        write(other / "expected", "150")
        build(other, 3, 0, 1)
        # An alias changes the package while keeping the crate name.
        # The same detached host must let Cargo rewrite the lockfile.
        write(other / "Cargo.toml", manifest + 'sfgraph={ package="sfother", version="=1.0.0" }\n')
        write(other / "expected", "200")
        # Rewriting Cargo.lock invalidates the observation for this very
        # build. Neither lookup nor publication is permitted on that pass.
        build(other, 4, 0, 0)
        lock = (other / "Cargo.lock").read_text()
        if 'name = "sfother"' not in lock or 'name = "sfgraph"' in lock:
            raise RuntimeError("Cargo did not update the dependency in the lockfile")
        # Change the source kind, keeping the previous package ID's
        # name and version. A path dependency must not hit the registry.
        write(other / "local/Cargo.toml", '[package]\nname="sfother"\nversion="1.0.0"\nedition="2021"\n')
        write(other / "local/src/lib.rs", "pub fn value() -> usize { 300 }\n")
        write(other / "Cargo.toml", manifest + 'sfgraph={ package="sfother", path="local" }\n')
        write(other / "expected", "300")
        build(other, 5, 0, 0)
        if "registry+" in (other / "Cargo.lock").read_text():
            raise RuntimeError("Cargo left a stale registry entry")
        # The graph is now local only. Capture the new lockfile before
        # attempting to reuse it on the next request.
        build(other, 6, 0, 0)
        _, log = invoke([launcher, "test", "--release", "--lib"], other, env,
                        required_stdout="test resolved ... ok")
        if "cycle=7 graph_hit=1" not in log:
            raise RuntimeError(f"failed to recover local graph reuse\n{log[-800:]}")
    finally:
        invoke([launcher, "session", "shutdown"], first, env, required_stdout="skipped 0 busy")
    print(f"ordinary Cargo resolution, cache hit, package and path replacement passed ({workers} workers)")


def check_embedded_debug(launcher, root, base, release):
    """Share DWARF across roots and compare final ELF bytes at the consumer path."""
    home, tree = root / "home", root / "app"
    env = dict(base, CARGO_HOME=str(home), SKYFORGE_PORT=str(port()), SKYFORGE_SESSION_TRACE="1",
               SKYFORGE_SESSION_IDLE="30", SKYFORGE_IDLE_SECS="2", CARGO_BUILD_JOBS="1")
    if release:
        env["CARGO_PROFILE_RELEASE_DEBUG"] = "1"
    profile = "RELEASE" if release else "TEST"
    _, inner = sparse_fixture(home, b"""
#[derive(Debug)] pub struct Sample<T>(pub T);
pub const VALUE: u64 = 100;
#[inline(never)] pub fn convert<T>(sample: Sample<T>) -> T { std::hint::black_box(sample).0 }
""", package="sfinner")
    _, manifest = sparse_fixture(home, b"""
#[inline(never)] pub fn read() -> u64 {
    sfinner::convert(sfinner::Sample(sfinner::VALUE + 0))
}
""", dep="sfinner")
    write(tree / "Cargo.toml", """[package]
name="debug_test"
version="0.1.0"
edition="2021"
[workspace]
[dependencies]
sfgraph="=1.0.0"
""")
    write(tree / "src/lib.rs", """
#[test] fn copy_values() {
    assert_eq!(sfgraph::read().to_string(), std::fs::read_to_string("expected").unwrap());
}
""")
    write(tree / "expected", "100")
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=tree, env=env, check=True)

    peer = root / "peer"
    shutil.copytree(tree, peer)

    def build(label, hits=0, eligible=0, checkout=tree, **settings):
        stats = run(launcher, checkout, dict(env, **settings), None, hits, eligible, release=release)
        if stats["registry_candidates"] != eligible:
            raise RuntimeError(f"unexpected DWARF candidate count for {label}: {stats}")
        target = checkout / "target"
        rlib, = target.rglob("libsfgraph-*.rlib")
        rmeta, = target.rglob("libsfgraph-*.rmeta")
        leaf, = target.rglob("libsfinner-*.rlib")
        leaf_meta, = target.rglob("libsfinner-*.rmeta")
        binary, = [f for f in target.rglob("debug_test-*")
                   if f.is_file() and os.access(f, os.X_OK) and f.parent.name in ("out", "deps")]
        result = tuple(hashlib.sha256(f.read_bytes()).hexdigest() for f in (rlib, rmeta, leaf, leaf_meta, binary))
        if label != "split":
            archive = rlib.read_bytes()
            if b".debug_info" not in archive or os.fsencode(manifest.parent.resolve()) not in archive:
                raise RuntimeError(f"missing DWARF or current compilation directory for {label}")
        assert not target.is_symlink() and target.resolve().parent == checkout
        target.rename(root / label)
        return result

    reference = build("direct", SKYFORGE_REGISTRY_DEBUG="0")
    producer = build("producer", eligible=2, checkout=peer)
    consumer = build("consumer", hits=2, eligible=2)
    if producer[:-1] != reference[:-1] or consumer != reference:
        raise RuntimeError("registry DWARF outputs differ from independent compilation")
    # Change the embedded level in place. Neither level may consume
    # the other's entry. Exercise the default test profile without flags.
    other = {f"CARGO_PROFILE_{profile}_DEBUG": "2" if release else "1"}
    alternate = build("other_direct", SKYFORGE_REGISTRY_DEBUG="0", **other)
    published = build("other_publisher", eligible=2, checkout=peer, **other)
    fetched = build("other_consumer", hits=2, eligible=2, **other)
    if (alternate[0] == reference[0] or alternate[:-1] != published[:-1] or fetched != alternate):
        raise RuntimeError("changing DWARF level reused stale or inconsistent outputs")
    build("split", **{f"CARGO_PROFILE_{profile}_SPLIT_DEBUGINFO": "unpacked"})
    # Keep every Cargo argument and the source bytes unchanged. Real
    # compiler working directories are recorded in DW_AT_comp_dir.
    sources = home / "registry/src"
    assert not sources.is_symlink() and sources.resolve() == sources
    moved = root / "relocated"
    sources.rename(moved)
    sources.symlink_to(moved, target_is_directory=True)
    relocated = build("relocated_ref", SKYFORGE_REGISTRY_DEBUG="0")
    relocated_peer = build("relocated_publisher", eligible=2, checkout=peer)
    restored = build("relocated_user", hits=2, eligible=2)
    if relocated_peer[:-1] != relocated[:-1] or restored != relocated:
        raise RuntimeError("DWARF retained the previous registry location")
    replace(inner.parent / "src/lib.rs", b"100", b"200")
    write(tree / "expected", "200")
    changed = build("edit", eligible=2)
    edited = build("edited_consumer", hits=2, eligible=2)
    if changed == relocated or changed != edited:
        raise RuntimeError("changed registry inputs produced stale or inconsistent outputs")
    replace(manifest.parent / "src/lib.rs", b"+ 0", b"+ 3")
    write(tree / "expected", "203")
    direct_edit = build("direct_edit", hits=1, eligible=2)
    if direct_edit == edited or direct_edit != build("direct_edit_ref", SKYFORGE_REGISTRY_DEBUG="0"):
        raise RuntimeError("recompiling a dependent after a metadata hit changed its outputs")
    print(f"{profile} full and limited DWARF, split fallback, relocation and dependency edit passed")


def check_codegen(launcher, root, env):
    # This macro deliberately does not track the file it reads with rustc.
    # Every expansion must run, even when every object is reusable.
    home = root / "home"
    sparse_fixture(home, b"""
extern crate proc_macro;
#[proc_macro]
pub fn value(_: proc_macro::TokenStream) -> proc_macro::TokenStream {
    let dir = std::path::PathBuf::from(std::env::var_os("CARGO_RUSTC_CURRENT_DIR").unwrap());
    assert!(!std::env::args_os().any(|arg| {
        let arg = arg.to_string_lossy();
        arg.starts_with("incremental=") || arg.starts_with("codegen-units=")
    }), "injected flags visible to proc macro");
    let text = std::fs::read_to_string(dir.join("expected")).unwrap();
    use std::io::Write;
    std::fs::File::create_new(dir.join("ran")).unwrap().write_all(text.as_bytes()).unwrap();
    text.parse().unwrap()
}
""", package="sfmacro", proc_macro=True)
    source = "#[inline(never)] pub fn value() -> u32 { sfmacro::value!() }\n"
    for i in range(32):
        source += f"pub mod u{i} {{ #[inline(never)] pub fn inc(n:u32)->u32 {{ n+{i} }} }}\n"
    sparse_fixture(home, source.encode("ascii"), dep="sfmacro")
    env = dict(env, CARGO_HOME=str(home), SKYFORGE_PORT=str(port()), SKYFORGE_SESSION_TRACE="1",
               SKYFORGE_REGISTRY_CGU="1", SKYFORGE_SESSION_IDLE="30", SKYFORGE_IDLE_SECS="2")
    store = home / "skyforge/cgu-v1"

    def build(name, value):
        tree = root / name
        write(tree / "Cargo.toml", """[package]
name="consumer"
version="0.1.0"
edition="2021"
[workspace]
[dependencies]
sfgraph="=1.0.0"
""")
        write(tree / ".cargo/config.toml", '[env]\nCARGO_RUSTC_CURRENT_DIR={value="",relative=true}\n')
        write(tree / "src/lib.rs", """
#[test]
fn copy_values() {
    let s = std::fs::read_to_string("expected").unwrap();
    assert_eq!(sfgraph::value(), s.parse::<u32>().unwrap());
    assert_eq!(sfgraph::u17::inc(1), 18);
}
""")
        write(tree / "expected", str(value))
        subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=tree, env=env, check=True)
        if name == "failed":
            result = subprocess.run([launcher, "session", "test", "--frozen", "--release", "--lib"],
                                    cwd=tree, env=env, capture_output=True, input="", text=True, timeout=60)
            if not result.returncode or "macro_failure" not in result.stderr:
                raise RuntimeError(f"expected macro failure: {result.stderr}")
            return None
        stats = run(launcher, tree, env, None, 0, 0)
        if (tree / "ran").read_text() != str(value):
            raise RuntimeError("macro side effect was not local")
        dep, = (tree / "target").rglob("sfgraph-*.d")
        if "skyforge/cgu-v1" in dep.read_text().replace("\\", "/"):
            raise RuntimeError("scratch output path escaped into private dep-info")
        return stats

    seed = build("seed", 11)
    same = build("same", 11)
    changed = build("changed", 12)
    if (seed["cgu_stores"] != 1 or seed["cgu_seeds"] or same["cgu_seeds"] != 1
            or not same["cgu_reused"] or same["cgu_reused"] != same["cgu_objects"]
            or not 0 < changed["cgu_reused"] < changed["cgu_objects"]):
        raise RuntimeError(f"unexpected registry codegen reuse: {seed}, {same}, {changed}")
    obj = next(store.glob("*/ready/inc/*/s-*/*.o"))
    data = bytearray(obj.read_bytes())
    data[-1] ^= 1
    obj.write_bytes(data)
    if build("corrupt", 13)["cgu_runs"]:
        raise RuntimeError("corrupt registry seed accepted")
    if build("recovered", 14)["cgu_stores"] != 1:
        raise RuntimeError("missing replacement seed")
    seal, = store.glob("*/ready/seal")
    seal.write_bytes(b"x" * 41)
    if build("bad seal", 15)["cgu_runs"] or list(store.glob("*/ready")):
        raise RuntimeError("invalid registry seal accepted")
    if build("restored", 16)["cgu_stores"] != 1:
        raise RuntimeError("missing replacement after seal failure")
    build("failed", 'compile_error!("macro_failure")')
    if list(store.glob("*/ready")) or list(store.glob("*/working")):
        raise RuntimeError("failed compiler invocation left a published or reserved session")
    with ThreadPoolExecutor(max_workers=3) as pool:
        stats = list(pool.map(lambda i: build(f"peer{i}", 20 + i), range(3)))
    runs = sum(s["cgu_runs"] for s in stats)
    if (not runs or runs + sum(s["cgu_busy"] for s in stats) != 3
            or sum(s["cgu_seeds"] for s in stats) != runs - 1):
        raise RuntimeError(f"expected one producer across three fresh copies: {stats}")
    # A later non-CGU build must never consume the experimental profile's
    # dependency metadata. Changing an untracked macro input exposes this.
    tree = root / "peer0"
    write(tree / "expected", "24")
    (tree / "ran").unlink()
    result = run(launcher, tree, dict(env, SKYFORGE_REGISTRY_CGU="0"), None, 0, 0)
    if result["cgu_runs"] or (tree / "ran").read_text() != "24":
        raise RuntimeError("registry CGU profile leaked into a default session")
    if os.name == "nt":
        config = tree / ".cargo/config.toml"
        original = config.read_bytes()
        with config.open("a", encoding="ascii") as f:
            f.write('skyforge_registry_cgu={value="0",force=true}\n')
        write(tree / "expected", "25")
        (tree / "ran").unlink()
        result = run(launcher, tree, dict(env, CARGO_TARGET_DIR=str(tree / "alias")), None, 0, 0)
        if result["cgu_runs"] or (tree / "ran").read_text() != "25":
            raise RuntimeError("case-insensitive registry override was ignored")
        config.write_bytes(original)
    # A project must not be able to smuggle an internal request into a
    # normal compiler fallback by overriding the launcher id at the same time.
    trap = root / "working"
    write(trap / "owner-fake", "")
    config = tree / ".cargo/config.toml"
    key = "SKYFORGE_INTERNAL_REGISTRY_V1_7"
    if os.name == "nt":
        key = key.lower()
    with config.open("a", encoding="utf-8") as f:
        f.write('SKYFORGE_BUILD={value="7",force=true}\n')
        f.write(f'{key}={{value="cgu:{(trap / "owner-fake").as_posix()}",force=true}}\n')
    bad = dict(env, SKYFORGE_REGISTRY_CGU="0", CARGO_TARGET_DIR=str(tree / "forced"))
    res = subprocess.run([launcher, "session", "test", "--frozen", "--release", "--lib"],
                         cwd=tree, env=bad, capture_output=True, input="", text=True, timeout=60)
    # Cargo can probe rustc -vV before constructing the executor.
    if (not res.returncode or not any(reason in res.stderr for reason in (
            "reserved Skyforge registry environment variable", "invalid registry reservation"))
            or {p.name for p in trap.iterdir()} != {"owner-fake"}):
        raise RuntimeError(f"unexpected protocol collision result: {res.stderr}")
    config.unlink()
    write(tree / ".cargo/config.toml", '[env]\nCARGO_RUSTC_CURRENT_DIR={value="",relative=true}\n')
    (tree / "ran").unlink()
    write(tree / "build.rs", f"""fn main() {{
        println!("cargo:rustc-env=SKYFORGE_BUILD=7");
        println!("cargo:rustc-env={key}=cgu:{(trap / 'owner-fake').as_posix()}");
    }}
""")
    res = subprocess.run([launcher, "session", "test", "--frozen", "--release", "--lib"],
                         cwd=tree, env=bad, capture_output=True, input="", text=True, timeout=60)
    if (not res.returncode or "reserved Skyforge registry environment variable" not in res.stderr
            or {p.name for p in trap.iterdir()} != {"owner-fake"}):
        raise RuntimeError(f"unexpected build script collision result: {res.stderr}")
    print("registry codegen passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("launcher", type=Path, nargs="?", default=LAUNCHER)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--codegen-only", action="store_true")
    group.add_argument("--debug-only", action="store_true")
    group.add_argument("--resolution-only", action="store_true")
    args = parser.parse_args()
    env = {k: v for k, v in benchmark.environment(STABLE).items()
           if not k.startswith("SCCACHE") and k != "RUST_LOG"}
    if args.resolution_only:
        if not args.launcher.with_name("skyforge-session-v3").is_file():
            parser.error("--resolution-only needs the prepared launcher from tools/rustc.py --stable session-setup")
        for workers in (0, 1):
            with tempfile.TemporaryDirectory(prefix="sf-resolution-") as tmp:
                check_resolution(args.launcher.resolve(), Path(tmp).resolve(), env, workers)
        return
    if args.debug_only:
        host = subprocess.check_output(["rustc", "-vV"], env=env, text=True)
        if "host: x86_64-unknown-linux-gnu" not in host.splitlines():
            parser.error("--debug-only requires x86_64-unknown-linux-gnu")
        with tempfile.TemporaryDirectory(prefix="sf-registry-paths-") as tmp:
            check_registry_paths(args.launcher.resolve(), Path(tmp).resolve(), env)
        for release in (True, False):
            with tempfile.TemporaryDirectory(prefix="sf-debug-") as tmp:
                check_embedded_debug(args.launcher.resolve(), Path(tmp).resolve(), env, release)
        return
    with tempfile.TemporaryDirectory(prefix="sf-codegen-") as tmp:
        check_codegen(args.launcher.resolve(), Path(tmp).resolve(), env)
    if args.codegen_only:
        return
    for cached in (False, True):
        if cached and (not shutil.which("sccache", path=env["PATH"])
                       or benchmark.output(env, "sccache", "--version") != "sccache 0.18.0"):
            print("Skipping sccache checks (requires sccache 0.18.0)")
            continue
        for kind, expression in [("pure", "None"), ("env", 'Some(env!("CARGO_RUSTC_CURRENT_DIR"))'),
                                 ("collision", 'Some(env!("CARGO_RUSTC_CURRENT_DIR"))'),
                                 ("option_env", 'option_env!("CARGO_RUSTC_CURRENT_DIR")')]:
            with tempfile.TemporaryDirectory(prefix="sf-reuse-") as tmp:
                check(args.launcher.resolve(), Path(tmp).resolve(), env, kind, expression, cached)
    for kind in ("parallel", "external", "internal", "dependency", "assembly"):
        with tempfile.TemporaryDirectory(prefix="sf-reuse-") as tmp:
            check(args.launcher.resolve(), Path(tmp).resolve(), env, kind, "None", False)


if __name__ == "__main__":
    main()
