"""Check cross-copy registry reuse and checkout-specific values without network access."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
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


def run(launcher, tree, env, snapshot, hit, eligible):
    # Enter requests a second, unchanged build. EOF then closes the session.
    before = snapshot() if snapshot else None
    child = subprocess.run(
        [launcher, "session", "test", "--release", "--offline", "--locked", "--lib",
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("launcher", type=Path, nargs="?", default=LAUNCHER)
    args = parser.parse_args()
    env = {k: v for k, v in benchmark.environment(STABLE).items()
           if not k.startswith("SCCACHE") and k != "RUST_LOG"}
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
