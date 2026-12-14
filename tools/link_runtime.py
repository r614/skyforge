"""Prepare the toolchain-specific Windows test runtime for the optional driver."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def prepare(driver, toolchain="1.100.1"):
    if sys.platform != "win32":
        raise RuntimeError("the split test runtime currently requires Windows MSVC")
    driver = Path(driver).resolve(strict=True)
    compiler = Path(subprocess.check_output(
        ["rustup", "which", "--toolchain", toolchain, "rustc"], text=True).strip())
    env = dict(os.environ, PATH=str(compiler.parent) + os.pathsep + os.environ["PATH"],
               RUSTUP_TOOLCHAIN=toolchain)
    for key in ("RUSTC_BOOTSTRAP", "LINK", "_LINK_"):
        env.pop(key, None)

    def probe(binary, *args):
        return subprocess.check_output([binary, *args], env=env, text=True).strip()

    version = probe(compiler, "-vV")
    if (probe(driver, "-vV") != version or
            probe(driver, "--print", "sysroot") != probe(compiler, "--print", "sysroot")):
        raise RuntimeError("driver and compiler disagree on version or sysroot")
    info = dict(line.split(": ", 1) for line in version.splitlines() if ": " in line)
    commit, host = info["commit-hash"], info["host"]
    if host != "x86_64-pc-windows-msvc" or not re.fullmatch("[a-f0-9]{40}", commit):
        raise RuntimeError("unsupported test runtime compiler")
    name = "sf_test_v2_" + commit[:16]
    root = driver.with_name(name)

    def manifest(directory):
        files = (directory / f"lib{name}.rlib", directory / f"{name}.dll.lib",
                 directory / f"{name}.dll")
        return "\n".join([f"{commit}-{host}",
                          *(hashlib.sha256(f.read_bytes()).hexdigest() for f in files)]) + "\n"

    if not root.exists():
        with tempfile.TemporaryDirectory(dir=driver.parent) as temp:
            stage = Path(temp) / "rt"
            stage.mkdir()
            # Restrict private libtest access to this trusted, fixed source.
            subprocess.run(
                [compiler, "--crate-name", name, "--crate-type=rlib,dylib",
                 "-O", "--edition=2021", "-"],
                input=b"#![feature(test)]\npub extern crate test;\n", cwd=stage, check=True,
                env=dict(env, RUSTC_BOOTSTRAP=name))
            (stage / "manifest").write_text(manifest(stage), encoding="ascii")
            try:
                stage.rename(root)
            except FileExistsError:
                pass  # A competing setup won. Validate its files below.
    if (root / "manifest").read_text(encoding="ascii") != manifest(root):
        raise RuntimeError(f"incomplete test runtime at {root}")
    return root


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", required=True, type=Path)
    parser.add_argument("--toolchain", default="1.100.1")
    args = parser.parse_args()
    print(prepare(args.driver, args.toolchain))
