"""Exercise a prepared persistent Cargo in a disposable offline workspace."""
import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading

from rustc import STABLE, SUFFIX


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("ascii"))
    return path


def replace(path, old, new):
    # Equal length, exact same timestamp, different graph input.
    before = path.stat()
    data = path.read_bytes()
    if len(old) != len(new) or data.count(old) != 1:
        raise RuntimeError(f"ambiguous edit in {path}")
    path.write_bytes(data.replace(old, new))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


def sparse_fixture(home, source=b'pub const VALUE: &str = "reg";\n', *, package="sfgraph", dep=None,
                   proc_macro=False, version="1.0.0"):
    # Cargo 1.100.1 sparse cache v3. No network request or user cache access.
    assert len(package) >= 4
    registry = "index.crates.io-1949cf8c6b5b557f"
    index = home / "registry/index" / registry
    write(index / "config.json", '{"dl":"https://invalid.invalid/"}')
    archive = home / "registry/cache" / registry / f"{package}-{version}.crate"
    archive.parent.mkdir(parents=True, exist_ok=True)
    manifest = f'[package]\nname="{package}"\nversion="{version}"\nedition="2021"\n# a\n'
    if proc_macro:
        manifest += '[lib]\nproc-macro=true\n'
    deps = []
    if dep:
        manifest += f'[dependencies]\n{dep}="=1.0.0"\n'
        deps.append(dict(name=dep, req="=1.0.0", features=[], optional=False,
                         default_features=True, target=None, kind="normal"))
    files = {
        "Cargo.toml": manifest.encode("ascii"),
        "src/lib.rs": source,
    }
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data in files.items():
            entry = tarfile.TarInfo(f"{package}-{version}/" + name)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    blob = gzip.compress(raw.getvalue(), mtime=0)
    record = dict(name=package, vers=version, deps=deps, features={}, yanked=False,
                  cksum=hashlib.sha256(blob).hexdigest())
    cache = index / ".cache" / package[:2] / package[2:4] / package
    prefix = '\x03\x02\0\0\0etag: "a"\0'
    if cache.is_file():
        prefix = cache.read_bytes().decode("ascii")
        if '\0' + version + '\0' in prefix:
            raise ValueError("duplicate version in disposable sparse index")
    archive.write_bytes(blob)
    write(cache, prefix + version + '\0' + json.dumps(record) + '\0')
    return cache, home / "registry/src" / registry / f"{package}-{version}/Cargo.toml"


def check(cargo, root):
    rustc = Path(subprocess.check_output(
        ["rustup", "which", "--toolchain", STABLE, "rustc"], text=True).strip())
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("SKYFORGE_", "RUSTC", "CARGO", "RUST_TEST_", "GIT_"))
        and k not in {"RUSTFLAGS", "RUSTDOCFLAGS", "MAKEFLAGS", "MFLAGS"}}
    home, tree = root / "home", root / "app"
    env.update(RUSTUP_TOOLCHAIN=STABLE, RUSTC=str(rustc), CARGO_HOME=str(home),
               PATH=str(rustc.parent) + os.pathsep + env["PATH"], CARGO_TERM_COLOR="never",
               SKYFORGE_SESSION_TRACE="1", SKYFORGE_SESSION_IDLE="60", SKYFORGE_BATCH_VALIDATION="1")
    index, registry_manifest = sparse_fixture(home)
    write(tree / "Cargo.toml", """[package]
name = "app"
version = "1.0.0"
edition = "2021"
[workspace]
members = ["crates/*"]
resolver = "2"
[dependencies]
local_dep = { path = "crates/local_dep" }
sfgraph = "=1.0.0"
""")
    write(tree / "src/lib.rs", """#[test]
fn skyforge_oracle() {
    let got = format!("{} {} {} {}", local_dep::value(), sfgraph::VALUE,
        option_env!("SKYFORGE_GRAPH_CFG").unwrap_or("-"),
        option_env!("SKYFORGE_GRAPH_BUILD").unwrap_or("-"));
    assert_eq!(std::fs::read_to_string("expected").unwrap(), got);
}
""")
    dep = tree / "crates/local_dep"
    dep_manifest = write(dep / "Cargo.toml", """[package]
name = "local_dep"
version = "1.0.0"
edition = "2021"
[features]
default = ["red"]
red = []
sky = []
""")
    source = write(dep / "src/lib.rs",
                   'pub fn value() -> &\'static str { if cfg!(feature="red") { "a" } else { "b" } }\n')
    (tree / "tests/suite").mkdir(parents=True)
    subprocess.run([rustc.with_name("cargo" + SUFFIX), "generate-lockfile", "--offline"],
                   env=env, cwd=tree, check=True, timeout=30)
    lock = tree / "Cargo.lock"
    lock.write_bytes(lock.read_bytes() + b"# a\n")
    cmd = [cargo, "test", "--skyforge-session", "--frozen", "--tests"]
    write(tree / "expected", "a reg - -")
    with subprocess.Popen(cmd, env=env, cwd=tree, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace") as p:
        timer = threading.Timer(120, p.kill)
        timer.start()
        cycle = 0

        def request(hit, expected=None, extra=None, writer=None):
            nonlocal cycle
            if expected is not None:
                write(tree / "expected", expected)
            if writer:
                path, description, change = writer
                # Simulate another Cargo holding its update lock. Wait for
                # Cargo's own contention diagnostic instead of guessing when
                # the validation thread will run.
                with path.open("r+b") as held:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    p.stdin.write("\n")
                    p.stdin.flush()
                    for line in p.stdout:
                        if "waiting for file lock on " + description in line:
                            break
                        if "skyforge: ready" in line or "graph invalidated" in line:
                            raise RuntimeError(f"did not respect {description} lock: {line}")
                    else:
                        raise RuntimeError(f"Cargo exited waiting for {description}")
                    change(held)
            elif cycle:
                p.stdin.write("\n")
                p.stdin.flush()
            cycle += 1
            lines = []
            for line in p.stdout:
                lines.append(line)
                if line.strip() == f"skyforge: ready cycle={cycle}":
                    break
            text = "".join(lines)
            if (f"skyforge: session cycle={cycle} graph_hit={hit} " not in text
                    or "test skyforge_oracle ... ok" not in text or (extra and extra not in text)):
                raise RuntimeError(f"graph check failed in cycle {cycle}\n{text}")
            return text

        try:
            request(0)
            request(1)
            write(tree / "src/other_module.rs", "")
            source.write_bytes(source.read_bytes().replace(b'"a"', b'"c"'))
            request(1, "c reg - -")
            replace(dep_manifest, b'default = ["red"]', b'default = ["sky"]')
            request(0, "b reg - -")
            config = write(tree / ".cargo/config.toml", '[env]\nSKYFORGE_GRAPH_CFG = "x"\n')
            request(0, "b reg x -")
            replace(config, b'"x"', b'"y"')
            request(0, "b reg y -")
            write(tree / "build.rs", 'fn main(){println!("cargo:rustc-env=SKYFORGE_GRAPH_BUILD=v");}')
            request(0, "b reg y v")
            added = write(tree / "tests/suite/main.rs", "#[test] fn added() {}")
            request(0, extra="test added ... ok")
            added.unlink()
            if "test added ... ok" in request(0):
                raise RuntimeError("Cargo executed a removed target")
            replace(lock, b"# a\n", b"# b\n")
            request(0)
            replace(index, b'etag: "a"', b'etag: "b"')
            request(0)
            request(0, writer=(home / ".package-cache", "registry index",
                               lambda _: replace(index, b'etag: "b"', b'etag: "c"')))

            def change_lock(held):
                held.seek(-2, os.SEEK_END)
                held.write(b"c")

            request(0, writer=(lock, "Cargo.lock file", change_lock))
            replace(registry_manifest, b"# a\n", b"# b\n")
            request(0)
            registry_manifest.with_name(".cargo-ok").unlink()
            request(0)
            if b"# a\n" not in registry_manifest.read_bytes():
                raise RuntimeError("Cargo did not repair its interrupted extraction")
            request(1)
            # A new glob member with a broken manifest must abort this request.
            write(tree / "crates/bad/Cargo.toml", "[package\n")
            out, _ = p.communicate("\n", timeout=30)
            if p.returncode != 101 or "workspace member" not in out or "skyforge: ready" in out:
                raise RuntimeError(f"stale workspace membership or wrong exit code {p.returncode}\n{out}")
        finally:
            timer.cancel()
            if p.poll() is None:
                p.kill()

    (tree / "crates/bad/Cargo.toml").unlink()
    (tree / "crates/bad").rmdir()

    def expect_fallback(command, child):
        out = subprocess.check_output(command, cwd=tree, env=child, text=True, input="\nq\n",
                                      stderr=subprocess.STDOUT, timeout=60)
        if re.findall(r"graph_hit=(\d)", out) != ["0", "0"] or out.count("test skyforge_oracle ... ok") != 2:
            raise RuntimeError(out)

    # Unsupported CLI configuration and a different executable reporting
    # exactly the same rustc version must both leave Cargo in control.
    expect_fallback([*cmd, "--config", 'term.color="never"'], env)
    other = root / ("other-rustc" + SUFFIX)
    if os.name == "nt":
        shutil.copy2(rustc, other)
    else:
        write(other, '#!/bin/sh\nexec "$SKYFORGE_GRAPH_RUSTC" "$@"\n').chmod(0o700)
    expect_fallback(cmd, dict(env, RUSTC=str(other), SKYFORGE_GRAPH_RUSTC=str(rustc)))

    # An explicit target outside Cargo's automatic discovery directories is
    # checked during create_bcx, even when its normalized dep-info is fresh.
    lib = tree / "src/lib.rs"
    explicit = tree / "entry.rs"
    lib.rename(explicit)
    with (tree / "Cargo.toml").open("a", encoding="ascii") as f:
        f.write('\n[lib]\npath = "entry.rs"\n')
    with subprocess.Popen(cmd, env=env, cwd=tree, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace") as p:
        timer = threading.Timer(60, p.kill)
        timer.start()
        try:
            for line in p.stdout:
                if line.strip() == "skyforge: ready cycle=1":
                    break
            else:
                raise RuntimeError("explicit target failed to build")
            explicit.rename(lib)
            out, _ = p.communicate("\n", timeout=30)
            if p.returncode != 101 or "can't find" not in out or "skyforge: ready" in out:
                raise RuntimeError(f"stale explicit root or wrong error {p.returncode}\n{out}")
        finally:
            timer.cancel()
    try:
        explicit.symlink_to(lib)
    except OSError:
        pass  # Symlink creation requires privileges on some Windows hosts.
    else:
        expect_fallback(cmd, env)
    print("Graph validation passed for source edits, config, targets, lockfile, registry and workspace changes.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cargo", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="sf-graph-") as tmp:
        check(args.cargo.resolve(), Path(tmp).resolve())
