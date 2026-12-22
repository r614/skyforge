"""Build Skyforge's pinned Cargo from upstream plus the reviewed local diff."""
import argparse
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile

from rustc import PIN, ROOT, STABLE, SUFFIX


REV = "3d7cf6e937d6127d0f49881bf689c560b36d35c4"
URL = "https://github.com/rust-lang/cargo.git"
SOURCE = ROOT / "target/cargo-src"
PATCH = ROOT / "patches/cargo/0001-startup.patch"
RELEASE = "1.101.0-nightly"


def prepare(env, source, revision, patch_files):
    def git(*args, data=None, process_env=env):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-c", "core.autocrlf=false",
             "-c", "core.hooksPath=", *args], input=data, cwd=source, env=process_env)

    if not source.exists():
        source.mkdir(parents=True)
        git("init", "-q")
    if not (source / ".git").is_dir():
        sys.exit(f"Expected a dedicated Cargo git checkout at {source}")
    if not git("ls-files") and not git("status", "--porcelain"):
        git("fetch", "--depth=1", URL, revision)
        git("checkout", "-q", "--detach", revision)
    if git("rev-parse", "HEAD").decode().strip() != revision:
        sys.exit(f"Unexpected upstream revision at {source}")
    patches = [p.read_bytes().replace(b"\r\n", b"\n") for p in patch_files]
    # Upgrade only an exact prefix of our patch series. Verify against a
    # private index before writing anything to an existing Cargo checkout.
    with tempfile.TemporaryDirectory() as tmp:
        index = dict(env, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        git("read-tree", revision, process_env=index)

        def changed():
            return git("diff", "--name-only", "--no-ext-diff", process_env=index)

        applied = None if changed() else 0
        for number, patch in enumerate(patches, 1):
            git("apply", "--cached", "-", data=patch, process_env=index)
            if not changed():
                applied = number
        if (applied is None or git("diff", "--cached", "--name-only", "--no-ext-diff")
                or git("ls-files", "--others", "--exclude-standard", process_env=index)):
            sys.exit(f"Unexpected Cargo source changes in {source}, refusing to build")
        if applied < len(patches):
            git("apply", "-", data=b"".join(patches[applied:]))
            if changed():
                sys.exit(f"Cargo patch verification failed in {source}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stable", action="store_true", help="build the opt-in stable session executable")
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--vendored-openssl", action="store_true",
                        help="build Cargo with its vendored OpenSSL feature")
    args = parser.parse_args()
    if not 1 <= args.jobs <= 256:
        parser.error("--jobs must be in 1..256")
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("GIT_", "SKYFORGE_", "CARGO_BUILD_", "CARGO_PROFILE_", "CFG_", "RUSTC"))
        and k not in ("CARGO_ENCODED_RUSTFLAGS", "RUSTFLAGS", "CARGO_TARGET_DIR")}
    pin, release, channel, revision, source, patches = PIN, RELEASE, "nightly", REV, SOURCE, [PATCH]
    if args.stable:
        pin = release = STABLE
        channel = "stable"
        revision = "3acc79c0c841844675bc53a605922dbfc441e750"
        source = ROOT / "target/cargo-stable-src"
        patches = [ROOT / "patches/cargo" / name for name in
                   ("0002-session.patch", "0003-session-sccache.patch", "0004-registry-cgu.patch",
                    "0005-warm-directories.patch", "0006-fresh-work.patch", "0007-segment-heap.patch",
                    "0008-development-target.patch", "0009-fresh-units.patch",
                    "0010-frontend.patch", "0011-foreground.patch", "0012-shared-target.patch",
                    "0013-shared-development.patch", "0014-literal-data.patch",
                    "0015-literal-metadata.patch", "0016-library-metadata.patch")]
    env.update(RUSTUP_TOOLCHAIN=pin, CFG_RELEASE=release, CFG_RELEASE_CHANNEL=channel,
               CFG_VER_DESCRIPTION="Skyforge", CARGO_PROFILE_RELEASE_LTO="off")
    prepare(env, source, revision, patches)
    cargo = Path(subprocess.check_output(["rustup", "which", "--toolchain", pin, "cargo"],
                                         env=env, text=True).strip())
    if sys.platform == "linux":
        # Build scripts can call rustc directly, bypassing the rustup proxy.
        env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, [
            str(cargo.parent.parent / "lib"), env.get("LD_LIBRARY_PATH")]))
    env.update(RUSTC=str(cargo.with_name("rustc" + SUFFIX)), RUSTC_WRAPPER="",
               RUSTC_WORKSPACE_WRAPPER="", PATH=str(cargo.parent) + os.pathsep + env["PATH"])
    target = source / "target"
    subprocess.run([cargo, "build", "--locked", "--release", "--bin", "cargo",
                    "--target-dir", target, "--jobs", str(args.jobs),
                    *(["--features", "vendored-openssl"] if args.vendored_openssl else [])],
                   env=env, cwd=source, check=True)
    binary = target / "release" / ("cargo" + SUFFIX)
    info = subprocess.check_output([binary, "-Vv"], env=env, text=True)
    if (f"commit-hash: {revision}" not in info.splitlines()
            or f"release: {release}" not in info.splitlines()
            or "(Skyforge)" not in info.splitlines()[0]):
        sys.exit(f"Unexpected Cargo build identity\n{info}")
    if args.stable:
        copied = ROOT / "target/stable/release" / ("skyforge-cargo" + SUFFIX)
        copied.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=copied.parent) as stage:
            staged = Path(stage) / copied.name
            shutil.copy2(binary, staged)
            staged.replace(copied)
        binary = copied
    print(binary)


if __name__ == "__main__":
    main()
