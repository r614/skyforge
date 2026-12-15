"""Build an isolated Windows test driver from the pinned rustc-dev sources.

Run tools/rustc.py --stable session-setup first. No sysroot files change.
This is a local compiler experiment, excluded from the distributed bundle.
"""
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib

import benchmark
from rustc import ROOT, STABLE
from session_bench import BIN


HOST = "x86_64-pc-windows-msvc"
REV = "20ddd01716a87c0fcf06ae4752d85a4abc15bcdf"
LLVM_BACKEND = "db5a883cf038c30af18de09151c86e295bfca022434f0f9c8f87c2d7bd005646"
METADATA_LOADER = "cb11be9978528bdd6950b7c07c61a9ad914569cc0a20281cb7a564a7bae1881b"
LINK_INPUTS = {
    "base.rs": "2243d85f293c1caaf1cc91d4d2792f28bdb6491d7ab9ebbaf22a64309f1038bf",
    "back/link.rs": "d9fd84376138d95ad87bd8e08f095dc4cb1ef62e44f9c27e2ea4ce4eb78e26ef",
    "back/linker.rs": "1bfbc4295667556ffd37fd1e89796315f01f028757ca84f6b7a0853e1488879c",
}
CRATES = ("rustc_incremental", "rustc_monomorphize", "rustc_ast_lowering", "rustc_interface", "rustc_driver_impl")
PATCHES = ROOT / "patches/rustc"
DEST = ROOT / "target/experiment/release"


def patch(stage, env):
    shutil.copytree(ROOT / "driver/src", stage / "driver/src")
    (stage / "src").mkdir()
    shutil.copyfile(ROOT / "src/protocol.rs", stage / "src/protocol.rs")
    # The installed sources and the checkout may have different line endings.
    # Apply the diffs to untracked temporary copies outside the Git index.
    for path in stage.rglob("*.rs"):
        raw = path.read_bytes()
        if b"\r\n" in raw:
            path.write_bytes(raw.replace(b"\r\n", b"\n"))
    isolated = dict(env, GIT_CEILING_DIRECTORIES=str(stage.parent))
    for name in ("compiler", "partition", "driver", "phases", "views", "gate", "kept", "release", "resolver"):
        data = (PATCHES / f"{name}.patch").read_bytes().replace(b"\r\n", b"\n")
        subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--no-index", "-"],
                       input=data, check=True, cwd=stage, env=isolated)
    for name in ("graph.rs", "spare.rs"):
        shutil.copyfile(PATCHES / name, stage / "rustc_incremental/src" / name)
    for name in ("isolation.rs", "groups.rs", "layout.rs"):
        shutil.copyfile(PATCHES / name, stage / "rustc_monomorphize/src" / name)
    for name in ("stage.rs", "cleanup.rs", "journal.rs", "receipt.rs", "phases.rs", "kept.rs"):
        shutil.copyfile(PATCHES / name, stage / "rustc_interface/src" / name)
    for name in ("batch.rs", "lowering.rs", "views.rs", "gate.rs"):
        shutil.copyfile(PATCHES / name, stage / "driver/src" / name)


def build(stage):
    env = benchmark.environment(STABLE)
    rustc = Path(benchmark.output(env, "rustup", "which", "--toolchain", STABLE, "rustc"))
    version = benchmark.output(env, rustc, "-vV")
    fields = dict(line.split(": ", 1) for line in version.splitlines()[1:] if ": " in line)
    if (fields.get("host"), fields.get("commit-hash")) != (HOST, REV):
        raise RuntimeError(f"this experiment requires {HOST} at {REV}")
    compiler = rustc.parent.parent / "lib/rustlib/rustc-src/rust/compiler"
    runtime = BIN / ("sf_test_v2_" + REV[:16])
    library = BIN / "libcargo_skyforge.rlib"
    tools = [BIN / (name + ".exe") for name in ("skyforge", "skyforge-cargo", "cargo-skyforge")]
    if not compiler.is_dir() or not all(p.exists() for p in [*tools, library, runtime / "manifest"]):
        raise RuntimeError("install rustc-dev and run python tools/rustc.py --stable session-setup")
    # The concrete backend constructor is an invariant of batch::start.
    backend = compiler / "rustc_codegen_llvm/src/back/llvm_backend.rs"
    if hashlib.sha256(backend.read_text("utf-8").encode()).hexdigest() != LLVM_BACKEND:
        raise RuntimeError("unknown LLVM backend implementation")
    metadata = compiler / "rustc_codegen_ssa/src/back/metadata.rs"
    if hashlib.sha256(metadata.read_text("utf-8").encode()).hexdigest() != METADATA_LOADER:
        raise RuntimeError("unknown rlib metadata extraction")
    for name, expected in LINK_INPUTS.items():
        source = compiler / "rustc_codegen_ssa/src" / name
        if hashlib.sha256(source.read_text("utf-8").encode()).hexdigest() != expected:
            raise RuntimeError(f"unknown linker object ordering in {name}")
    for name in CRATES:
        shutil.copytree(compiler / name, stage / name)
    patch(stage, env)
    cfg = dict(env, CFG_RELEASE=STABLE, CFG_VERSION=version.splitlines()[0].removeprefix("rustc "),
               CFG_VER_DATE=fields["commit-date"], CFG_VER_HASH=REV, CFG_RELEASE_CHANNEL="stable",
               RUSTC_INSTALL_BINDIR="bin", CFG_DEFAULT_CODEGEN_BACKEND="llvm",
               SKYFORGE_COMPILER_ID=REV + "-" + HOST)

    def compile_crate(name, *args):
        print("Building", name, flush=True)
        # The compiler loads the toolchain DLLs. The session launcher must
        # also start from a normal shell with no toolchain bin on PATH.
        dynamic = [] if name == "skyforge" else ["-Cprefer-dynamic"]
        subprocess.run([rustc, "-Copt-level=3", *dynamic, "-Cdebuginfo=0",
                        "-Cstrip=debuginfo", "--crate-name", name, "-L", f"dependency={stage}",
                        *args], cwd=stage, check=True, env=dict(cfg, RUSTC_BOOTSTRAP=name))

    variants = {}
    for crate in CRATES:
        local = stage / crate
        manifest = tomllib.loads((local / "Cargo.toml").read_text("utf-8"))
        deps = [name.replace("-", "_") for name in manifest["dependencies"]]
        if crate == "rustc_driver_impl":
            deps.extend(["windows", "ctrlc"])
        if crate == "rustc_interface":
            deps.append("windows")
        args = []
        for dep in deps:
            args.extend(["--extern", f"{dep}={variants[dep]}" if dep in variants else dep])
        name = "sf_" + crate
        variants[crate] = stage / f"lib{name}.rlib"
        compile_crate(name, "-Zunstable-options", "-Zcrate-attr=feature(rustc_private)",
                      "--edition=2024", "--crate-type=rlib", "--cfg", 'feature="llvm"',
                      "--cfg", 'feature="max_level_info"', local / "src/lib.rs",
                      "-o", variants[crate], *args)

    exe = stage / "skyforge-rustc.exe"
    compile_crate("skyforge_rustc", "--edition=2021", stage / "driver/src/main.rs",
                  "--extern", f"cargo_skyforge={library}",
                  "--extern", f"rustc_interface={variants['rustc_interface']}",
                  "--extern", f"rustc_driver={variants['rustc_driver_impl']}",
                  "-Clink-arg=/MANIFEST:EMBED", f"-Clink-arg=/MANIFESTINPUT:{ROOT / 'driver/windows.manifest.xml'}",
                  "-o", exe)
    for args in (["-vV"], ["--print", "sysroot"]):
        if benchmark.output(env, exe, *args) != benchmark.output(env, rustc, *args):
            raise RuntimeError(f"unexpected compiler identity for {args}")
    launcher = stage / "skyforge.exe"
    compile_crate("skyforge", "--edition=2021", PATCHES / "session.rs",
                  "--extern", f"cargo_skyforge={library}", "-o", launcher)
    if benchmark.output(env, launcher, "--version") != benchmark.output(env, BIN / "skyforge.exe", "--version"):
        raise RuntimeError("unexpected experimental launcher version")
    DEST.mkdir(parents=True, exist_ok=True)
    for path in tools:
        if path.name != launcher.name:
            shutil.copy2(path, DEST / path.name)
    shutil.copytree(runtime, DEST / runtime.name, dirs_exist_ok=True)
    exe.replace(DEST / exe.name)
    launcher.replace(DEST / launcher.name)
    print(DEST / exe.name)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="compiler-") as temp:
        build(Path(temp))
