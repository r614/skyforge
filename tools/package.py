"""Build an offline, host-only Skyforge installer. Requires a pinned rustup sysroot."""
import argparse
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile

from rustc import PIN, ROOT, SUFFIX

RUSTC = "d080e7dff1b0fc54541545252818f8cccf995d05"
CARGO = "3d7cf6e937d6127d0f49881bf689c560b36d35c4"
TARGET = ROOT / "target"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def build(directory, name, output, env):
    subprocess.run(["cargo", "build", "--release", "--locked", "--target-dir", output],
                   cwd=directory, env=env, check=True)
    return output / "release" / (name + SUFFIX)


def contents(root, host, cargo, launcher, driver, label):
    # The rustup component manifests deliberately exclude rustc-dev's private
    # rlibs and the compiler sources. Keep rustdoc, linker tools and notices.
    files = {}
    for component in ("rustc", "rust-std", "cargo"):
        manifest = root / "lib/rustlib" / f"manifest-{component}-{host}"
        for line in manifest.read_text(encoding="utf8").splitlines():
            kind, rel = line.split(":", 1)
            if kind != "file" or Path(rel).is_absolute() or ".." in Path(rel).parts:
                raise ValueError(f"unsupported manifest entry: {line}")
            if not rel.endswith(".pdb"):
                files["runtime/" + rel] = root / rel
    files.update({"skyforge-runtime": label,
                  "bin/skyforge" + SUFFIX: launcher,
                  "bin/cargo-skyforge" + SUFFIX: launcher,
                  "runtime/bin/cargo" + SUFFIX: cargo,
                  "runtime/bin/rustc" + SUFFIX: driver})
    return files


def archive(path, files):
    with path.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb",
                                              compresslevel=3, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w|", dereference=True) as tar:
            for rel, src in sorted(files.items()):
                header = tarfile.TarInfo(rel)
                header.size = src.stat().st_size
                header.mode = 0o755 if "/bin/" in "/" + rel or src.stat().st_mode & 0o111 else 0o644
                with src.open("rb") as f:
                    tar.addfile(header, f)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stock-cargo", action="store_true", help="package unpatched Cargo for comparison")
    args = parser.parse_args()
    env = dict(os.environ, RUSTUP_TOOLCHAIN=PIN, RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="")
    for key in ("RUSTC", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", "CARGO_BUILD_TARGET"):
        env.pop(key, None)
    rustc = Path(subprocess.check_output(["rustup", "which", "rustc"], env=env, text=True).strip())
    root = rustc.parent.parent
    version = subprocess.check_output([rustc, "-vV"], env=env, text=True)
    if f"commit-hash: {RUSTC}" not in version:
        sys.exit("wrong rustc revision")
    host = next(line[6:] for line in version.splitlines() if line.startswith("host: "))
    cargo = (root / "bin" if args.stock_cargo else TARGET / "cargo-src/target/release") / ("cargo" + SUFFIX)
    if not cargo.is_file():
        sys.exit("Build the pinned Cargo first with python tools/build_cargo.py")
    version = subprocess.check_output([cargo, "-Vv"], env=env, text=True)
    if CARGO not in version or (not args.stock_cargo and "Skyforge" not in version):
        sys.exit(f"unexpected Cargo build: {version}")
    launcher = build(ROOT, "cargo-skyforge", TARGET / "bundle",
                     dict(env, SKYFORGE_BUNDLE_HOST=host))
    driver = build(ROOT / "driver", "skyforge-rustc", TARGET / "bundle", env)
    out = TARGET / "dist"
    out.mkdir(exist_ok=True)
    flavor = "-stock" if args.stock_cargo else ""
    name = "skyforge-install-" + host + flavor + SUFFIX
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        tmp = Path(tmp)
        label = tmp / "skyforge-runtime"
        label.write_bytes(f"skyforge-v1 {host}\n".encode())
        payload = tmp / "runtime.tar.gz"
        archive(payload, contents(root, host, cargo, launcher, driver, label))
        pin = digest(payload)
        bootstrap = build(ROOT / "bootstrap", "skyforge-install", TARGET / "bootstrap",
                          dict(env, SKYFORGE_ARCHIVE_SHA256=pin))
        binary = tmp / name
        with binary.open("wb") as output, bootstrap.open("rb") as stub, payload.open("rb") as data:
            shutil.copyfileobj(stub, output)
            shutil.copyfileobj(data, output)
            output.write(struct.pack("<Q8s", payload.stat().st_size, b"SKYFRG01"))
        binary.chmod(0o755)
        checksum = digest(binary)
        binary.replace(out / name)
        (out / (name + ".sha256")).write_text(f"{checksum}  {name}\n", encoding="ascii")
        print(f"runtime {pin}\ninstaller {out / name}\nsha256 {checksum}")


if __name__ == "__main__":
    main()
