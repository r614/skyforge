"""Install only from a trusted local build. Digests detect damage, not authorship."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

source, target = map(Path, sys.argv[1:3])
manifest = "skyforge-component.json"
marker = "skyforge-partition-v2"
revision = "20ddd01716a87c0fcf06ae4752d85a4abc15bcdf"
host = {"linux": "x86_64-unknown-linux-gnu", "win32": "x86_64-pc-windows-msvc"}.get(sys.platform)
suffix = ".exe" if os.name == "nt" else ""
driver = "skyforge-rustc" + suffix
raw = (source / manifest).read_bytes()
spec = json.loads(raw)
files = spec["files"]
if (not host or spec["version"] != sys.argv[3] or spec["host"] != host
        or spec["revision"] != revision or driver not in files or marker not in files):
    sys.exit("Incompatible compiler component")
rustc = Path(subprocess.check_output(["rustup", "which", "--toolchain", "1.100.1", "rustc"],
                                    text=True).strip())
meta = rustc.stat()
expected = f"{meta.st_size} {meta.st_mtime_ns}\n{rustc}".encode()
if (source / marker).read_bytes() != expected:
    sys.exit("Rebuild the component using the local Rust 1.100.1 installation")
runtime = "sf_test_v2_" + revision[:16]
if target.exists():
    if ((target / manifest).read_bytes() == raw and all(
            hashlib.sha256((target / key).read_bytes()).hexdigest() == digest
            for key, digest in files.items())):
        sys.exit(0)
    sys.exit(f"A different component already exists at {target}. Move it aside before installing.")
with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
    stage = Path(tmp) / "install"
    stage.mkdir()
    for key, digest in files.items():
        path = Path(key)
        if key not in (driver, marker, "skyforge-cargo" + suffix) and not (
                path.parent == Path(runtime) and path.name not in ("", "..") and ":" not in key):
            sys.exit("Unexpected component file")
        src = source / path
        if src.is_symlink() or not src.is_file() or source not in src.resolve().parents:
            sys.exit("Invalid component source")
        dest = stage / path
        dest.parent.mkdir(exist_ok=True)
        shutil.copy(src, dest)
        if hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
            sys.exit(f"Checksum mismatch for {key}")
    (stage / manifest).write_bytes(raw)
    stage.rename(target)
