"""Run independent Cargo tests against the split test runtime."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import perf_counter_ns

from link_runtime import prepare


UNIT = """
#[test]
fn expected() {
    assert_eq!(std::fs::read_to_string("expected").unwrap(), "@value");
    assert!(option_env!("RUSTC_BOOTSTRAP").is_none());
    assert_eq!(std::env::current_dir().unwrap(), std::path::Path::new(env!("CARGO_MANIFEST_DIR")));
}
#[test]
#[should_panic(expected = "expected panic")]
fn catches() { panic!("expected panic"); }
#[test]
#[ignore]
fn ignored() { panic!("never"); }
"""

# With a dynamically linked std, the wrong allocator can be silently used.
# Verify that an actual allocation reaches the program's shim.
ALLOCATOR = """
use std::alloc::{GlobalAlloc, Layout, System};
use std::sync::atomic::{AtomicUsize, Ordering};
static CALLS: AtomicUsize = AtomicUsize::new(0);
struct Counting;
unsafe impl GlobalAlloc for Counting {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        CALLS.fetch_add(1, Ordering::Relaxed);
        unsafe { System.alloc(layout) }
    }
    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        unsafe { System.dealloc(ptr, layout) }
    }
}
#[global_allocator] static A: Counting = Counting;
pub fn verify() {
    let count = CALLS.load(Ordering::Relaxed);
    let text = std::hint::black_box(format!("count {count}"));
    assert!(!text.is_empty() && CALLS.load(Ordering::Relaxed) > count);
}
"""


def check(driver, toolchain, root, rounds, incremental, gnu_tools=False):
    runtime = prepare(driver, toolchain)
    linux = sys.platform == "linux"
    cargo = Path(subprocess.check_output(
        ["rustup", "which", "--toolchain", toolchain, "cargo"], text=True).strip())
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("RUSTC", "RUSTFLAGS", "CARGO_", "SKYFORGE_", "RUST_TEST_"))}
    env.update(CARGO_HOME=str(root / "home"), RUSTC=str(driver), CARGO_BUILD_JOBS="1",
               PATH=str(cargo.parent) + os.pathsep + env["PATH"],
               CARGO_INCREMENTAL="1", RUSTUP_TOOLCHAIN=toolchain, SKYFORGE_TRACE="1")
    if linux:
        env["LD_LIBRARY_PATH"] = str(cargo.parent.parent / "lib")
        env["LC_ALL"] = "C"
    (root / "Cargo.toml").write_text(
        '[package]\nname="split"\nversion="0.0.1"\nedition="2021"\n'
        '[dependencies]\nalloc_probe={path="alloc_probe"}\n[workspace]\n', encoding="ascii")
    (root / "src").mkdir()
    (root / "alloc_probe/src").mkdir(parents=True)
    (root / "alloc_probe/Cargo.toml").write_text(
        '[package]\nname="alloc_probe"\nversion="0.0.1"\nedition="2021"\n', encoding="ascii")
    aux = root / "alloc_probe/src/lib.rs"
    aux.write_text("pub fn verify() {}", encoding="ascii")
    source = root / "src/lib.rs"
    expected = root / "expected"

    def edit(value, extra=""):
        expected.write_text(value, encoding="ascii")
        source.write_text(UNIT.replace("@value", value) + extra, encoding="ascii")

    edit("control")
    subprocess.run([cargo, "generate-lockfile", "--offline"], cwd=root, env=env, check=True)
    lock = (root / "Cargo.lock").read_bytes()
    checksums = {}

    def run(mode, target, trial, fail=False, fresh=False, allocator=False,
            conflicting=False, raw=False, dynamic=False):
        child = dict(env, CARGO_TARGET_DIR=str(target))
        use_tools = mode.endswith("-tools")
        if use_tools:
            child["SKYFORGE_GNU_TOOLS"] = "1"
        runtime_requested = mode in ("split", "split-tools", "incremental", "lld")
        if runtime_requested:
            child["SKYFORGE_TEST_RUNTIME"] = "1"
        if mode == "incremental":
            child.update(SKYFORGE_MSVC_INCREMENTAL="force", RUSTFLAGS="-Wlinker_info")
        if mode == "lld":
            child.update(SKYFORGE_RUST_LLD="1", SKYFORGE_LLD_JOBS="1")
        if mode == "stock":
            child.pop("RUSTC")
        start = perf_counter_ns()
        p = subprocess.run([cargo, "test", "--release", "--lib", "--offline", "--locked",
                            "--", "--format=pretty"], cwd=root, env=child, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
        wall = (perf_counter_ns() - start) // 1000
        text = p.stdout
        if use_tools and "gnu_tools=1" not in text:
            raise RuntimeError(text)
        compiled = "Compiling split " in text
        if (p.returncode != 0) != fail or compiled == fresh:
            raise RuntimeError(text)
        if fail:
            if "test expected ... FAILED" not in text:
                raise RuntimeError(text)
            return
        if (not re.search(r"test result: ok\. [23] passed; 0 failed; 1 ignored", text)
                or (root / "Cargo.lock").read_bytes() != lock):
            raise RuntimeError(text)
        if not fresh and runtime_requested and not dynamic:
            marker = ("test_runtime unavailable" if conflicting else
                      f"test_runtime shared={int(not allocator)}")
            if marker not in text:
                raise RuntimeError(text)
        if mode == "lld" and not fresh and "rust_lld=1" not in text:
            raise RuntimeError(f"expected rust-lld\n{text}")
        if linux:
            binaries = [p for p in target.rglob("split-*") if p.is_file()
                        and not p.suffix and os.access(p, os.X_OK)]
            if len(binaries) != 1:
                raise RuntimeError(f"unexpected test images {list(target.rglob('split-*'))}")
            exe = binaries[0]
            if gnu_tools and isinstance(trial, int):
                digest = hashlib.sha256(exe.read_bytes()).digest()
                if checksums.setdefault((trial, runtime_requested), digest) != digest:
                    raise RuntimeError("binutils lookup changed the executable")
            dll = exe.with_name("lib" + runtime.name + ".so")
            tags = subprocess.check_output(["readelf", "-dW", exe], text=True, env=env)
            headers = subprocess.check_output(["readelf", "-lW", exe], text=True, env=env)
            imports_runtime = f"[$ORIGIN/{dll.name}]" in tags
            if "GNU_RELRO" not in headers or "BIND_NOW" not in tags or "RWE" in headers:
                raise RuntimeError("unexpected ELF permissions or relocation protection")
            if imports_runtime:
                assert "RPATH" not in tags and "RUNPATH" not in tags
                # A direct launch must resolve the same private helper even
                # without Cargo's dynamic search path.
                direct = {k: v for k, v in env.items() if k != "LD_LIBRARY_PATH"}
                subprocess.run([exe, "--test-threads=1"], env=direct, cwd=root, check=True,
                               stdout=subprocess.DEVNULL, timeout=20)
        else:
            exe, = target.rglob("split-*.exe")
            dll = exe.with_name(runtime.name + ".dll")
            imports_runtime = dll.name.encode() in exe.read_bytes()
        if imports_runtime != (runtime_requested and not allocator and not conflicting and not dynamic):
            raise RuntimeError(f"unexpected test runtime imports in {exe}\n{text}")
        result = dict(mode=mode, trial=trial, image_bytes=exe.stat().st_size,
                      runtime_bytes=dll.stat().st_size if imports_runtime else 0,
                      wall_us=wall, runtime=imports_runtime)
        if not fresh and mode != "stock":
            result["link_us"] = int(re.findall(r"\blink_us=(\d+)", text)[-1])
            checks = re.findall(r"\bruntime_check_us=(\d+)", text)
            if checks:
                result["runtime_check_us"] = int(checks[-1])
        if mode == "incremental":
            full = "performing full link" in text
            result.update(full_link=full, update=not full and "modules have changed" in text,
                          stable_import="stable_import=1" in text)
            if result["stable_import"] == raw:
                raise RuntimeError(text)
        print(json.dumps(result), flush=True)
        return dll

    # Warm all histories separately. Timed trials alternate mode order.
    modes = ["driver", "split"]
    if gnu_tools:
        modes.extend(["driver-tools", "split-tools"])
    if incremental:
        modes.extend(["incremental", "lld"])
    original = None
    for trial in range(-1, rounds):
        edit(f"round.{trial:04}")
        for mode in modes if trial % 2 else reversed(modes):
            target = root / mode
            dll = run(mode, target, trial)
            if mode == "split":
                identity = (dll.stat().st_ino, dll.stat().st_mtime_ns)
                if original and identity != original:
                    raise RuntimeError("test runtime was replaced after an edit")
                if dll.samefile(runtime / dll.name):
                    raise RuntimeError("a test could modify the installed runtime")
                original = identity

    if incremental:
        target = root / "incremental"
        database, = target.rglob("split-*.ilk")
        database.unlink()
        edit("missing database")
        run("incremental", target, "missing database")
        edit("more imports", """
            #[link(name="kernel32", kind="raw-dylib")]
            extern "system" { fn GetCurrentProcessId() -> u32; }
            #[test] fn pid() { assert_eq!(unsafe { GetCurrentProcessId() }, std::process::id()); }
        """)
        run("incremental", target, "extra raw import", raw=True)
        edit("restored")
        run("incremental", target, "restored")
        library, = target.rglob("sf_test_*_indirect.lib")
        library.write_bytes(b"unexpected import")
        edit("conflicted")
        run("incremental", target, "conflicting import", raw=True)
        if library.read_bytes() != b"unexpected import":
            raise RuntimeError("overwrote a conflicting import library")
        edit("after import")
        run("split", root / "split", "back to compact")

    target = root / "split"
    dll = run("split", target, "unchanged", fresh=True)
    # A successful prior invocation can never stand in for a fresh process.
    current = expected.read_bytes()
    expected.write_text("not the value", encoding="ascii")
    run("split", target, "runtime failure", fail=True, fresh=True)
    expected.write_bytes(current)
    dll.unlink()
    run("split", target, "missing DLL")
    run("stock", target, "return to Cargo")
    edit("allocator", ALLOCATOR + "\n#[test] fn allocator() { verify(); }")
    run("split", target, "local allocator", allocator=True)
    aux.write_text(ALLOCATOR, encoding="ascii")
    edit("upstream", "\n#[test] fn allocator() { alloc_probe::verify(); }")
    run("split", target, "dependency allocator", allocator=True)
    aux.write_text("pub fn verify() {}", encoding="ascii")
    edit("restored")
    run("split", target, "ordinary edit")
    if linux:
        # Keep the identity, length and timestamp. Verify the last byte
        # is checked and that a foreign file never gets overwritten.
        before = dll.stat()
        data = bytearray(dll.read_bytes())
        data[-1] ^= 1
        dll.write_bytes(data)
        os.utime(dll, ns=(before.st_atime_ns, before.st_mtime_ns))
        edit("same size")
        run("split", target, "conflict in final byte", conflicting=True)
        if dll.read_bytes() != data:
            raise RuntimeError("overwrote a modified runtime")
        dll.unlink()
        private = root / "private-copy"
        private.write_bytes((runtime / dll.name).read_bytes())
        dll.symlink_to(private)
        edit("link")
        run("split", target, "redirected runtime", conflicting=True)
        if not dll.is_symlink():
            raise RuntimeError("replaced a redirected runtime")
        dll.unlink()
    dll.write_bytes(b"unexpected data")
    edit("invalid")
    run("split", target, "conflicting DLL", conflicting=True)
    if dll.read_bytes() != b"unexpected data":
        raise RuntimeError("overwrote a conflicting DLL")

    # A dylib-only dependency forces rustc to retry with dynamic linkage.
    # The split helper must not compete with that dependency's copy of std.
    dependency = root / "alloc_probe/Cargo.toml"
    package = dependency.read_text(encoding="ascii")
    dependency.write_text(package + '[lib]\ncrate-type=["dylib"]\n', encoding="ascii")
    edit("direct", "\n#[test] fn dynamic() { alloc_probe::verify(); }")
    run("split", root / "direct", "direct dylib", dynamic=True)
    (root / "leaf/src").mkdir(parents=True)
    (root / "leaf/Cargo.toml").write_text(
        '[package]\nname="leaf"\nversion="0.0.1"\nedition="2021"\n[lib]\ncrate-type=["dylib"]\n',
        encoding="ascii")
    (root / "leaf/src/lib.rs").write_text("pub fn value() -> u32 { 47 }", encoding="ascii")
    dependency.write_text(package + '[dependencies]\nleaf={path="../leaf"}\n', encoding="ascii")
    aux.write_text("pub fn verify() { assert_eq!(leaf::value(), 47); }", encoding="ascii")
    subprocess.run([cargo, "generate-lockfile", "--offline"], cwd=root, env=env, check=True)
    lock = (root / "Cargo.lock").read_bytes()
    edit("transitive", "\n#[test] fn dynamic() { alloc_probe::verify(); }")
    run("split", root / "transitive", "transitive dylib", dynamic=True)
    print(json.dumps(dict(invalidation="ok")), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", required=True, type=Path)
    parser.add_argument("--toolchain", default="1.100.1")
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--incremental", action="store_true",
                        help="also verify native LINK with the split runtime")
    parser.add_argument("--gnu-tools", action="store_true",
                        help="compare an explicit GNU tool prefix and check identical ELF images")
    args = parser.parse_args()
    if args.gnu_tools and sys.platform != "linux":
        parser.error("--gnu-tools requires Linux")
    if args.incremental and sys.platform != "win32":
        parser.error("--incremental requires MSVC LINK")
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    with tempfile.TemporaryDirectory(prefix="sf link ") as tmp:
        check(args.driver.resolve(strict=True), args.toolchain, Path(tmp).resolve(),
              args.rounds, args.incremental, args.gnu_tools)
