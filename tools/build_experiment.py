"""Build an isolated Windows test driver from the pinned rustc-dev sources.

Run tools/rustc.py --stable session-setup first. No sysroot files change.
This is a local compiler experiment, excluded from the distributed bundle.
"""
import argparse
import hashlib
import os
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
BITCODE_INPUTS = {
    "rustc_codegen_ssa/src/back/lto.rs": "e07616d17cc15c64971257bd9a7a0b8da7c21d3e48bbd9f80754849c092f2475",
    "rustc_codegen_ssa/src/back/write.rs": "0c494a88acb5864b7afbaca382435222fc3eea7a0121d8d5788c7b274c37afcb",
    "rustc_codegen_llvm/src/back/lto.rs": "96fb5dcfc83970f2670cbcc0d9781021799d709e5b65ebb2a450a037f094709b",
    "rustc_fs_util/src/lib.rs": "e16b3ad2da269b017f172688c6357deab3c34caa51e2c74369a9d6035fa85bea",
}
RESOLUTION_INPUTS = {
    "late.rs": "8c1dc36415c6ccd6e52353fd264121e3bad8998f8e25df1a6eb5e57eaf9ab363",
    "lib.rs": "d1e39b5d5fe11d9c82b7b4f4e5dae3ff6da617c88d98f77fe4496e9b54e1df81",
    "ident.rs": "9f8e9e2fe6d172a25746b48c60a220d2d90a0f97c510edeaa4073c18985ef40e",
    "check_unused.rs": "ba30b0c4947fa612bc9437c5cf785fa79eea5b6f28ca3832699d9a11d2393947",
}
OWNER_INPUTS = {
    "rustc_middle/src/ich.rs": "c933f7ece7fe1bfcafa94a521177d8e8b9358cc1d49fa016b6f4c75b9b8f7423",
    "rustc_middle/src/hir/mod.rs": "65f16fbda2ae9c76071a6d3d391be719a2671e62b9d01cabe2b66d21ceefb753",
    "rustc_ast_lowering/src/lib.rs": "ba63d0c70eb617dbcb21eb9438106ddbda7042f30479d41b933a472b3ed307d6",
    "rustc_data_structures/src/stable_hash.rs": "2f3dcaed121b363cfe0102b35aaf52a7579c2ed0408a4921f5c466a2f94676a1",
    "rustc_middle/src/ty/context.rs": "7b484894e3e22aedd8a9152ec10eec544ff37be9a242c346cd37473c2edc2381",
}
GRAPH_INPUTS = {
    **BITCODE_INPUTS,
    "rustc_incremental/src/lib.rs": "55f5fd90cbf3d24edc795584bd406d3d16a09ffe5887240d0aec35e2cfb2f6c9",
    "rustc_incremental/src/persist/save.rs": "95a5588156719d1dc53057387d9709fdbb9aa64fc19cec21f832b0b7ac07cc69",
    "rustc_incremental/src/persist/work_product.rs": "9d180f2bbaaa3e1b990ad6818db7f85c5e5694c6f64bd534e2cc1a3ddf449604",
    "rustc_data_structures/src/flock.rs": "adec3c882aa1ffb8aab1b67497b5c3355321e864b597a52ada92ffe8781d0d09",
    "rustc_incremental/src/persist/mod.rs": "da14d53d197b984b5ca30e8ab241157d8e2019d3a09d43ed666798d61709def8",
    "rustc_incremental/src/persist/file_format.rs": "8a1b82607d27b73f42880daad329cc30fea409dff241716e028b7e68cff4c60a",
    "rustc_incremental/src/persist/load.rs": "278fc1ce4fa12808fae43c26c27d3716e9878569d035a44bfbcfd269de576f7d",
    "rustc_incremental/src/persist/fs.rs": "1dc74c91eb99c0fc45c286dface74273d9bf55dbd55e0418b9f88cf68bc36773",
    "rustc_middle/src/dep_graph/serialized.rs": "db3a06862e8930f1e34734cf7dfff3436cb0884f7ebd3c9f025fde1601ac1b1b",
    "rustc_data_structures/src/memmap.rs": "4fd879fa3478d72256df6bcec9466716c33d3baf31d28b551b873fef267656cf",
}
CRATES = ("rustc_incremental", "rustc_monomorphize", "rustc_ast_lowering", "rustc_interface", "rustc_driver_impl")
PATCHES = ROOT / "patches/rustc"
DEST = ROOT / "target/experiment/release"


def patch(stage, env, *, owners=False, candidates=False):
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
    patches = ["compiler", "partition", "driver", "phases", "views", "gate", "kept", "release", "resolver",
               "reading", "seed", "seed_driver"]
    for name in ("graph.rs", "spare.rs", "seed.rs", "window.rs", "causes.rs"):
        (stage / "rustc_incremental/src" / name).write_bytes((PATCHES / name).read_bytes().replace(b"\r\n", b"\n"))
    shutil.copyfile(PATCHES / "reading.rs", stage / "rustc_incremental/src/persist/reading.rs")
    if candidates:
        patches.append("candidates")
    if owners:
        patches.append("owner")
        shutil.copyfile(PATCHES / "owner.rs", stage / "rustc_ast_lowering/src/owner.rs")
    for name in patches:
        data = (PATCHES / f"{name}.patch").read_bytes().replace(b"\r\n", b"\n")
        subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--no-index", "-"],
                       input=data, check=True, cwd=stage, env=isolated)
    for name in ("isolation.rs", "groups.rs", "layout.rs"):
        shutil.copyfile(PATCHES / name, stage / "rustc_monomorphize/src" / name)
    for name in ("stage.rs", "cleanup.rs", "journal.rs", "receipt.rs", "phases.rs", "kept.rs"):
        shutil.copyfile(PATCHES / name, stage / "rustc_interface/src" / name)
    for name in ("batch.rs", "bitcode.rs", "audit.rs", "lowering.rs", "views.rs", "gate.rs"):
        shutil.copyfile(PATCHES / name, stage / "driver/src" / name)


def check_target(stage, cargo, env):
    # An older prepared Cargo recognizes session commands but would put
    # development executables into the ordinary session's target tree.
    work = stage / "check-target"
    work.mkdir()
    (work / "Cargo.toml").write_text(
        '[package]\nname="probe"\nversion="0.0.0"\nedition="2021"\n[lib]\npath="lib.rs"\n[workspace]\n')
    (work / "lib.rs").touch()
    child = dict(env, CARGO_TARGET_DIR=str(work / "target"), SKYFORGE_SESSION_DRIVER="1",
                 SKYFORGE_MSVC_INCREMENTAL="tests", SKYFORGE_RUSTC_WORKERS="0", SKYFORGE_TEST_RUNTIME="0")
    subprocess.run([cargo, "test", "--skyforge-session", "--offline", "--no-run", "--lib", "-q"],
                   env=child, cwd=work, stdin=subprocess.DEVNULL, check=True)
    if not (work / "target/skyforge-dev").is_dir():
        raise RuntimeError("update Cargo with python tools/rustc.py --stable session-setup")


def build(stage, *, bitcode=False, candidates=False, owners=False):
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
    for name, expected in GRAPH_INPUTS.items():
        if hashlib.sha256((compiler / name).read_text("utf-8").encode()).hexdigest() != expected:
            raise RuntimeError(f"unexpected dependency graph reader in {name}")
    for name, expected in LINK_INPUTS.items():
        source = compiler / "rustc_codegen_ssa/src" / name
        if hashlib.sha256(source.read_text("utf-8").encode()).hexdigest() != expected:
            raise RuntimeError(f"unknown linker object ordering in {name}")
    if bitcode:
        check_target(stage, BIN / "skyforge-cargo.exe", env)
    crates = list(CRATES)
    if owners:
        for name, expected in OWNER_INPUTS.items():
            if hashlib.sha256((compiler / name).read_text("utf-8").encode()).hexdigest() != expected:
                raise RuntimeError(f"unexpected HIR fingerprint implementation in {name}")
    if candidates:
        for name, expected in RESOLUTION_INPUTS.items():
            source = compiler / "rustc_resolve/src" / name
            if hashlib.sha256(source.read_text("utf-8").encode()).hexdigest() != expected:
                raise RuntimeError(f"unexpected name resolution implementation in {name}")
        crates.insert(crates.index("rustc_interface"), "rustc_resolve")
    for name in crates:
        shutil.copytree(compiler / name, stage / name)
    patch(stage, env, owners=owners, candidates=candidates)
    cfg = dict(env, CFG_RELEASE=STABLE, CFG_VERSION=version.splitlines()[0].removeprefix("rustc "),
               CFG_VER_DATE=fields["commit-date"], CFG_VER_HASH=REV, CFG_RELEASE_CHANNEL="stable",
               RUSTC_INSTALL_BINDIR="bin", CFG_DEFAULT_CODEGEN_BACKEND="llvm",
               SKYFORGE_COMPILER_ID=REV + "-" + HOST)

    host = stage / "skyforge-bitcode-host.exe"

    def compile_crate(name, *args):
        print("Building", name, flush=True)
        # The compiler loads the toolchain DLLs. The session launcher must
        # also start from a normal shell with no toolchain bin on PATH.
        dynamic = [] if name == "skyforge" else ["-Cprefer-dynamic"]
        program = [rustc]
        settings = dict(cfg, RUSTC_BOOTSTRAP=name)
        if bitcode and name == "skyforge_rustc":
            # This host only compiles the experiment driver. It is never
            # installed or used for a project, a dependency or a test.
            program = [host, "--sysroot", rustc.parent.parent, "--cfg", "skyforge_bitcode"]
            settings["PATH"] = str(rustc.parent) + os.pathsep + settings["PATH"]
        subprocess.run([*program, "-Copt-level=3", *dynamic, "-Cdebuginfo=0",
                        "-Cstrip=debuginfo", "--crate-name", name, "-L", f"dependency={stage}",
                        *args], cwd=stage, check=True, env=settings)

    variants = {}
    for crate in crates:
        local = stage / crate
        manifest = tomllib.loads((local / "Cargo.toml").read_text("utf-8"))
        deps = [name.replace("-", "_") for name in manifest["dependencies"]]
        if crate == "rustc_driver_impl":
            deps.extend(["windows", "ctrlc"])
        if crate in ("rustc_interface", "rustc_incremental"):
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
    if bitcode:
        compile_crate("skyforge_bitcode_host", "--edition=2021", PATCHES / "bitcode_host.rs",
                      "-o", host)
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
                  *(["--cfg", "skyforge_bitcode"] if bitcode else []),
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
    (DEST / "skyforge-seed-v1").touch()
    print(DEST / exe.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bitcode", action="store_true",
                        help="enable the build-time hook for deferred ThinLTO bitcode links")
    parser.add_argument("--candidates", action="store_true",
                        help="compile the isolated late-resolution experiment")
    parser.add_argument("--owners", action="store_true", help="compile the HIR owner fingerprint experiment")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="compiler-") as temp:
        build(Path(temp), **vars(options))
