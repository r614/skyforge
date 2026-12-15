"""Build an isolated Windows test driver from the pinned rustc-dev sources.

Run tools/rustc.py --stable session-setup first. No sysroot files change.
This is a local compiler experiment, excluded from the distributed bundle.
"""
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
CRATES = ("rustc_incremental", "rustc_interface", "rustc_driver_impl")
PATCHES = ROOT / "patches/rustc"
DEST = ROOT / "target/experiment/release"


def patch(src):
    def replace(name, old, new):
        path = src / name
        text = path.read_text("utf-8")
        if text.count(old) != 1:
            raise RuntimeError(f"unexpected {path} in the pinned compiler")
        path.write_text(text.replace(old, new), encoding="utf-8")

    shutil.copyfile(PATCHES / "graph.rs", src / "rustc_incremental/src/graph.rs")
    # Link the sysroot driver DLL to supply unchanged compiler components.
    replace("rustc_incremental/src/lib.rs", "mod assert_dep_graph;",
            "extern crate rustc_driver as _;\npub mod graph;\nmod assert_dep_graph;")
    replace("rustc_incremental/src/lib.rs", "#![feature(file_buffered)]",
            "#![feature(windows_by_handle)]\n#![feature(file_buffered)]")
    replace("rustc_incremental/src/persist/load.rs",
            "use rustc_serialize::opaque::{FileEncoder, MemDecoder};",
            "use rustc_serialize::opaque::MemDecoder;")
    replace("rustc_incremental/src/persist/load.rs", "FileEncoder::new(&path_buf)",
            "crate::graph::encoder(sess, &path_buf)")
    replace("rustc_incremental/src/persist/fs.rs", "deletion_candidates.all(|(path, lock)| {",
            "deletion_candidates.all(|(path, lock)| {\n        crate::graph::retire(sess, &path);")
    # A peer can still be copying work products under a shared reader lock
    # when our own command-line hash is incompatible. Release our read lock
    # and skip deletion if a peer or GC owns the directory.
    old = "if let Some(old_incr_comp_session_dir) = incr_comp_session.old_session_directory.take() {"
    replace("rustc_incremental/src/persist/fs.rs", old, old + """
        let old = (*old_incr_comp_session_dir).to_owned();
        drop(old_incr_comp_session_dir);
        let Ok(old_incr_comp_session_dir) =
            flock::LockedDir::try_lock(old.clone(), &lock_file_path(&old), false, true)
        else { return; };""")
    replace("rustc_interface/src/passes.rs", "            tcx.finish();",
            "            tcx.finish();\n            rustc_incremental::graph::finish(tcx.sess);")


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
    for name in CRATES:
        shutil.copytree(compiler / name, stage / name)
    patch(stage)
    cfg = dict(env, CFG_RELEASE=STABLE, CFG_VERSION=version.splitlines()[0].removeprefix("rustc "),
               CFG_VER_DATE=fields["commit-date"], CFG_VER_HASH=REV, CFG_RELEASE_CHANNEL="stable",
               RUSTC_INSTALL_BINDIR="bin", CFG_DEFAULT_CODEGEN_BACKEND="llvm",
               SKYFORGE_COMPILER_ID=REV + "-" + HOST)

    def compile_crate(name, *args):
        print("Building", name, flush=True)
        subprocess.run([rustc, "-Copt-level=3", "-Cprefer-dynamic", "-Cdebuginfo=0",
                        "-Cstrip=debuginfo", "--crate-name", name, "-L", f"dependency={stage}",
                        *args], cwd=stage, check=True, env=dict(cfg, RUSTC_BOOTSTRAP=name))

    variants = {}
    for crate in CRATES:
        local = stage / crate
        manifest = tomllib.loads((local / "Cargo.toml").read_text("utf-8"))
        deps = list(manifest["dependencies"])
        if crate == "rustc_driver_impl":
            deps.extend(["windows", "ctrlc"])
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
    compile_crate("skyforge_rustc", "--edition=2021", ROOT / "driver/src/main.rs",
                  "--extern", f"cargo_skyforge={library}",
                  "--extern", f"rustc_interface={variants['rustc_interface']}",
                  "--extern", f"rustc_driver={variants['rustc_driver_impl']}",
                  "-Clink-arg=/MANIFEST:EMBED", f"-Clink-arg=/MANIFESTINPUT:{ROOT / 'driver/windows.manifest.xml'}",
                  "-o", exe)
    for args in (["-vV"], ["--print", "sysroot"]):
        if benchmark.output(env, exe, *args) != benchmark.output(env, rustc, *args):
            raise RuntimeError(f"unexpected compiler identity for {args}")
    DEST.mkdir(parents=True, exist_ok=True)
    for path in tools:
        shutil.copy2(path, DEST / path.name)
    shutil.copytree(runtime, DEST / runtime.name, dirs_exist_ok=True)
    exe.replace(DEST / exe.name)
    print(DEST / exe.name)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="compiler-") as temp:
        build(Path(temp))
