"""Build Skyforge's pinned Cargo from upstream plus the reviewed local diff."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from rustc import PIN, ROOT, SUFFIX


REV = "3d7cf6e937d6127d0f49881bf689c560b36d35c4"
URL = "https://github.com/rust-lang/cargo.git"
SOURCE = ROOT / "target/cargo-src"
PATCH = ROOT / "patches/cargo/0001-startup.patch"
RELEASE = "1.101.0-nightly"


def prepare(env):
    def git(*args, data=None, process_env=env):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-c", "core.autocrlf=false",
             "-c", "core.hooksPath=", *args], input=data, cwd=SOURCE, env=process_env)

    if not SOURCE.exists():
        SOURCE.mkdir(parents=True)
        git("init", "-q")
    if not (SOURCE / ".git").is_dir():
        sys.exit(f"Expected a dedicated Cargo git checkout at {SOURCE}")
    if not git("ls-files") and not git("status", "--porcelain"):
        git("fetch", "--depth=1", URL, REV)
        git("checkout", "-q", "--detach", REV)
    if git("rev-parse", "HEAD").decode().strip() != REV:
        sys.exit(f"Unexpected upstream revision at {SOURCE}")
    patch = PATCH.read_bytes().replace(b"\r\n", b"\n")
    if not git("status", "--porcelain"):
        git("apply", "-", data=patch)
    # Verify the tracked tree using a private index, independent of git diff
    # preferences. Never reset, restore or delete local source changes.
    with tempfile.TemporaryDirectory() as tmp:
        index = dict(env, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        git("read-tree", REV, process_env=index)
        git("apply", "--cached", "-", data=patch, process_env=index)
        if (git("diff", "--name-only", "--no-ext-diff", process_env=index)
                or git("ls-files", "--others", "--exclude-standard", process_env=index)):
            sys.exit(f"Unexpected Cargo source changes in {SOURCE}, refusing to build")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=8)
    args = parser.parse_args()
    if not 1 <= args.jobs <= 256:
        parser.error("--jobs must be in 1..256")
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("GIT_", "SKYFORGE_", "CARGO_BUILD_", "CARGO_PROFILE_", "CFG_", "RUSTC"))
        and k not in ("CARGO_ENCODED_RUSTFLAGS", "RUSTFLAGS", "CARGO_TARGET_DIR")}
    env.update(RUSTUP_TOOLCHAIN=PIN, CFG_RELEASE=RELEASE, CFG_RELEASE_CHANNEL="nightly",
               CFG_VER_DESCRIPTION="Skyforge", CARGO_PROFILE_RELEASE_LTO="off")
    prepare(env)
    cargo = Path(subprocess.check_output(["rustup", "which", "--toolchain", PIN, "cargo"],
                                         env=env, text=True).strip())
    env.update(RUSTC=str(cargo.with_name("rustc" + SUFFIX)), RUSTC_WRAPPER="",
               RUSTC_WORKSPACE_WRAPPER="", PATH=str(cargo.parent) + os.pathsep + env["PATH"])
    target = SOURCE / "target"
    subprocess.run([cargo, "build", "--locked", "--release", "--bin", "cargo",
                    "--target-dir", target, "--jobs", str(args.jobs)],
                   env=env, cwd=SOURCE, check=True)
    binary = target / "release" / ("cargo" + SUFFIX)
    info = subprocess.check_output([binary, "-Vv"], env=env, text=True)
    if (f"commit-hash: {REV}" not in info.splitlines()
            or f"release: {RELEASE}" not in info.splitlines()
            or "(Skyforge)" not in info.splitlines()[0]):
        sys.exit(f"Unexpected Cargo build identity\n{info}")
    print(binary)


if __name__ == "__main__":
    main()
