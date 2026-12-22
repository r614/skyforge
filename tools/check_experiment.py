"""Check the isolated compiler and compare its output with the pinned rustc."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import hashlib
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile
from threading import Barrier
import time
from unittest.mock import patch

import benchmark
from build_experiment import DEST, PATCHES, parse_experiment
from rustc import ROOT, STABLE
from scaling import check_layouts, graph_counters, group_counters, input_history, measurement, object_counters


def claim_test(root):
    """Exercise exactly the compiler's NTFS claim code with synchronized writers."""
    env = benchmark.environment(STABLE)
    shutil.copyfile(PATCHES / "spare.rs", root / "spare.rs")
    (root / "claim.rs").write_text("""
#![feature(windows_by_handle)]
mod spare;
use std::{fs, path::Path, sync::Barrier, thread};
fn main() {
    let gate = Barrier::new(2);
    let src = Path::new("spare");
    thread::scope(|scope| {
        for (mine, other) in [("a", "b"), ("b", "a")] {
            let gate = &gate;
            scope.spawn(move || {
                for _ in 0..128 {
                    if mine == "a" { fs::write(src, b"graph").unwrap(); }
                    gate.wait();
                    let dst = Path::new(mine);
                    let owned = spare::claim(src, dst);
                    gate.wait();
                    assert_eq!(owned.is_some(), dst.exists());
                    assert_ne!(dst.exists(), Path::new(other).exists());
                    assert!(!src.exists());
                    gate.wait();
                    if let Some((file, len)) = owned {
                        assert_eq!(len, 5);
                        fs::rename(dst, "published").unwrap();
                        drop(file);
                        assert_eq!(fs::read("published").unwrap(), b"graph");
                        fs::remove_file("published").unwrap();
                    }
                    gate.wait();
                }
            });
        }
    });
}
""", encoding="utf-8")
    subprocess.run(["rustc", "--crate-name", "claim", "claim.rs", "--edition=2024", "-Cpanic=abort"], cwd=root,
                   env=dict(env, RUSTC_BOOTSTRAP="claim"), check=True)
    subprocess.run([root / "claim.exe"], cwd=root, env=env, check=True, timeout=30)
    print("Verified single ownership in 128 simultaneous graph claims")


def cleanup_test(root):
    """A failed LINK may clean up its aliases, never later replacements."""
    env = benchmark.environment(STABLE)
    shutil.copyfile(PATCHES / "cleanup.rs", root / "cleanup.rs")
    (root / "unwind.rs").write_text("""
#![feature(rustc_private, windows_by_handle)]
extern crate rustc_driver as _;
extern crate rustc_session;
extern crate windows;
#[allow(dead_code)]
mod cleanup;
use std::{fs, panic, path::Path};
fn main() {
    let alias = Path::new("alias.o");
    let cache = Path::new("product.o");
    let other = Path::new("other.o");
    fs::write(cache, b"object").unwrap();
    fs::hard_link(cache, alias).unwrap();
    fs::write(other, b"first").unwrap();
    panic::set_hook(Box::new(|_| {}));
    let result = panic::catch_unwind(|| {
        let mut inputs = cleanup::Pending::default();
        inputs.track(alias);
        inputs.track(other);
        fs::rename(other, "relocated.o").unwrap();
        fs::write(other, b"second").unwrap();
        panic!("failed link");
    });
    assert!(result.is_err());
    assert!(!alias.try_exists().unwrap());
    assert_eq!(fs::read(cache).unwrap(), b"object");
    assert_eq!(fs::read("relocated.o").unwrap(), b"first");
    assert_eq!(fs::read(other).unwrap(), b"second");
}
""", encoding="utf-8")
    subprocess.run(["rustc", "--crate-name", "unwind", "unwind.rs", "--edition=2024"],
                   cwd=root, env=dict(env, RUSTC_BOOTSTRAP="unwind"), check=True)
    subprocess.run([root / "unwind.exe"], cwd=root, env=env, check=True, timeout=30)
    print("Verified failed-link cleanup preserves replacement names and other hard links")


def phase_test(root):
    """The driver must release its extra slot before asking for its link slot."""
    import socket
    from scaling import LIMIT_FIELDS, check_limits
    work = root / "windows"
    work.mkdir()
    env = dict(benchmark.environment(STABLE), SKYFORGE_SESSION_DRIVER="1")
    driver = DEST / "skyforge-rustc.exe"
    args = ["main.rs", "--test", "--out-dir", ".", "--crate-name", "window", "-O",
            "-Cincremental=inc", "-Cextra-filename=-abcd1234"]
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(15)
        token = f"--skyforge-link={listener.getsockname()[1]}:8"

        def compile(phase, slots, n):
            code = (f"#[test] fn version() {{ assert_eq!({n}, {n}); }}" if n
                    else "pub const INVALID: i32 = true;")
            (work / "main.rs").write_text(code, encoding="utf-8")
            with subprocess.Popen([driver, token, *args], env=dict(env, SKYFORGE_PHASE_LIMIT=phase),
                                  cwd=work, stderr=subprocess.PIPE, text=True) as child:
                try:
                    # A one-slot server. Only grant the link request after EOF
                    # on the previous slot, just as the real broker would.
                    for _ in range(slots):
                        channel, _ = listener.accept()
                        with channel:
                            channel.settimeout(15)
                            request = bytearray()
                            while len(request) < 21:
                                data = channel.recv(21 - len(request))
                                if not data:
                                    break
                                request.extend(data)
                            if request != b"SKF1P" + struct.pack(">QQ", 8, 0):
                                raise RuntimeError(f"unexpected phase request {request!r}")
                            channel.sendall(b"SKF1\x01\x02")
                            if channel.recv(1):
                                raise RuntimeError("unexpected lease payload")
                    _, output = child.communicate(timeout=15)
                except BaseException:
                    child.kill()
                    child.communicate()
                    raise
                if child.returncode != (0 if n else 1) or (not n and "mismatched types" not in output):
                    raise RuntimeError(output)
                row = measurement(output, *LIMIT_FIELDS)
                if not n or slots == 2:
                    check_limits([row], [15_000_000], phase)
                elif row is not None:
                    raise RuntimeError("an ineligible invocation used a phase limit")
            if n:
                subprocess.run([work / "window-abcd1234.exe"], cwd=work, env=env,
                               capture_output=True, check=True, timeout=15)

        compile("analysis", 1, 1)  # Cold, link only.
        compile("expansion", 2, 2)
        compile("analysis", 2, 3)
        compile("analysis", 1, 0)  # Errors must release the slot too.
        compile("backend", 2, 4)
        compile("off", 1, 5)
    print("Verified optional phase limits under a single link slot and recovery after a diagnostic")


def graph_read_test(root):
    """Compare the guarded graph mapping with the pinned compiler and exercise fallback."""
    from scaling import GRAPH_READ_FIELDS, check_graph_reads
    work = root / "graph-reads"
    work.mkdir()
    env = benchmark.environment(STABLE)
    env.update(SKYFORGE_TRACE="1")
    exe = DEST / "skyforge-rustc.exe"
    args = ["read.rs", "--test", "--edition=2021", "-Cincremental=inc"]

    def build(value, mode, opt="0"):
        (work / "read.rs").write_text(
            '#[test] fn value() { assert_eq!(std::env::var("EXPECTED").unwrap(), '
            f'{value}.to_string()); }}', encoding="utf-8")
        result = subprocess.run([exe, *args, f"-Copt-level={opt}"], cwd=work,
                                env=dict(env, SKYFORGE_GRAPH_READ=mode), text=True, capture_output=True)
        if result.returncode:
            raise RuntimeError(result.stderr[-1800:])
        data = measurement(result.stderr, *GRAPH_READ_FIELDS)
        if mode != "off":
            check_graph_reads([data], 1, mode)
        elif data is not None:
            raise RuntimeError("reported graph mapping without opting in")
        subprocess.run([work / "read.exe"], cwd=work, env=dict(env, EXPECTED=str(value)),
                       capture_output=True, check=True, timeout=30)
        return data

    def graph():
        graph, = (work / "inc").glob("*/s-*/dep-graph.bin")
        return graph

    cold = build(3, "read")
    if cold["graph_read_bytes"] or cold["graph_decoded"]:
        raise RuntimeError("graph loaded on a cold build")
    build(4, "off")
    for n, mode in enumerate(("control", "verify", "read"), 5):
        size = graph().stat().st_size
        current = build(n, mode)
        if (current["graph_read_bytes"] != size or not current["graph_decoded"]
                or bool(current["graph_read_only"]) != (mode != "control")):
            raise RuntimeError(f"unexpected graph mapping in {mode}: {current}")

    # Deny the new read-only reservation while still permitting rustc's
    # cleanup of its previous session. Never write during compilation.
    import _winapi
    handle = _winapi.CreateFile(str(graph()), 0xC0000000, 7, 0, 3, 0, 0)
    try:
        busy = build(8, "verify")
    finally:
        _winapi.CloseHandle(handle)
    if not busy["graph_read_fallback"] or not busy["graph_decoded"]:
        raise RuntimeError(f"graph writer failed to trigger ordinary mapping: {busy}")
    if not build(9, "verify")["graph_read_verified"]:
        raise RuntimeError("did not recover after a writer")
    changed = build(10, "read", "1")
    if changed["graph_decoded"]:
        raise RuntimeError("accepted incompatible compiler settings")
    with graph().open("r+b") as file:
        file.write(b"corrupt")
    invalid = build(11, "verify", "1")
    if invalid["graph_decoded"] or invalid["graph_read_bytes"]:
        raise RuntimeError("accepted incompatible graph header")
    if not build(12, "verify", "1")["graph_decoded"]:
        raise RuntimeError("invalid graph did not recover")
    # A rejected query index must also invalidate an otherwise loadable
    # graph, even when compiling without the optional query adapter.
    with graph().with_name("query-cache.bin").open("r+b") as file:
        file.write(b"corrupt")
    build(13, "off", "1")
    if not build(14, "verify", "1")["graph_decoded"]:
        raise RuntimeError("graph did not recover after rejecting the query index")
    for n, offset in enumerate((-37, -29, -21), 15):
        with graph().open("r+b") as file:
            file.seek(offset, 2)
            file.write(b"\xff" * 8)
        if build(n, "read", "1")["graph_decoded"]:
            raise RuntimeError(f"accepted corrupt graph counts at {offset}")
    if not build(18, "verify", "1")["graph_decoded"]:
        raise RuntimeError("failed to recover from corrupt graph counts")
    print("Verified read-only graph bytes, guard fallback and invalidation")


def query_view_test(root):
    """Exercise rustc's actual OnDiskCache lifetime through expansion, failure and publication."""
    import _winapi
    from scaling import QUERY_VIEW_FIELDS, check_mapping

    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1")
    work = root / "query-views"
    peer = root / "query-peer"
    work.mkdir()
    peer.mkdir()
    gate = root / "view_gate.dll"
    (work / "gate.rs").write_text("""
extern crate proc_macro;
#[proc_macro_attribute]
pub fn wait(_: proc_macro::TokenStream, item: proc_macro::TokenStream) -> proc_macro::TokenStream {
    if std::env::var_os("HOLD_QUERY").is_some() {
        std::fs::write("ready", b"").unwrap();
        let start = std::time::Instant::now();
        while !std::path::Path::new("release").exists() {
            assert!(start.elapsed().as_secs() < 60);
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
    }
    item
}
""", encoding="ascii")
    subprocess.run(["rustc", "gate.rs", "--edition=2021", "--crate-type=proc-macro", "-o", gate],
                   cwd=work, env=env, check=True)

    def start(n, mode, tree=work, *, hold=False, invalid=False, opt=0):
        expression = '"bad"' if invalid else str(n)
        (tree / "read.rs").write_text(
            f'#[view_gate::wait] fn value() -> u32 {{ {expression} }}\n'
            '#[test] fn check() { assert_eq!(value().to_string(), std::env::var("EXPECTED").unwrap()); }',
            encoding="utf-8")
        child = dict(env, SKYFORGE_QUERY_VIEW=mode, EXPECTED=str(n))
        if hold:
            child["HOLD_QUERY"] = "1"
        driver = "rustc" if mode == "stock" else DEST / "skyforge-rustc.exe"
        proc = subprocess.Popen([driver, "read.rs", "--test", "--edition=2021", "-Cincremental=inc",
                                 *(f"--remap-path-prefix={t}=/skyforge/src" for t in (work, peer)),
                                 f"-Copt-level={opt}", "--extern", f"view_gate={gate}"], cwd=tree, env=child,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return proc, tree, child, invalid

    def finish(job):
        proc, tree, child, invalid = job
        _, output = proc.communicate(timeout=90)
        if proc.returncode != int(invalid) or invalid and "E0308" not in output:
            raise RuntimeError(output[-1800:])
        if not invalid:
            subprocess.run([tree / "read.exe"], cwd=tree, env=child, capture_output=True, check=True, timeout=30)
        sample = measurement(output, *QUERY_VIEW_FIELDS)
        mode = child["SKYFORGE_QUERY_VIEW"]
        if mode in ("stock", "off"):
            if sample is not None:
                raise RuntimeError("unexpected query view")
        else:
            check_mapping([sample], 1, mode, QUERY_VIEW_FIELDS)
        return sample

    def cache():
        path, = (work / "inc").glob("*/s-*/query-cache.bin")
        return path

    if finish(start(1, "read"))["query_view_bytes"]:
        raise RuntimeError("cold build opened a query cache")
    finish(start(2, "stock"))
    finish(start(3, "off"))
    for n, mode in enumerate(("control", "read", "verify"), 4):
        size = cache().stat().st_size
        result = finish(start(n, mode))
        if (result["query_view_bytes"] != size or not result["query_cache_loaded"]
                or bool(result["query_view_read"]) != (mode != "control")):
            raise RuntimeError(f"query reader did not load {mode}: {result}")

    # Both processes use distinct old sessions backed by the same guarded
    # query bytes. The extra name allows an independent check after GC.
    old = cache()
    alias = root / "original-query.bin"
    alias.hardlink_to(old)
    shutil.copytree(work / "inc", peer / "inc",
                    copy_function=lambda a, b: os.link(a, b) if Path(a) == old else shutil.copyfile(a, b))
    jobs = []
    try:
        for tree in (work, peer):
            jobs.append(start(7, "verify", tree, hold=True, invalid=tree == peer))
        end = time.monotonic() + 45
        for proc, tree, _, _ in jobs:
            while not (tree / "ready").exists():
                if proc.poll() is not None or time.monotonic() > end:
                    raise RuntimeError("query reader did not reach expansion")
                time.sleep(.01)
        try:
            writer = _winapi.CreateFile(str(alias), 0x40000000, 7, 0, 3, 0, 0)
        except OSError as err:
            if err.winerror != 32:
                raise
        else:
            _winapi.CloseHandle(writer)
            raise RuntimeError("live query cache admitted a writer")
    finally:
        for _, tree, _, _ in jobs:
            (tree / "release").touch()
        with ThreadPoolExecutor(max_workers=2) as pool:
            observed = list(pool.map(finish, jobs))
    if not all(r["query_cache_loaded"] and r["query_view_verified"] for r in observed):
        raise RuntimeError(f"incomplete simultaneous query loads: {observed}")
    with alias.open("r+b"):
        pass
    alias.unlink()
    finish(start(8, "stock", peer))
    handle = _winapi.CreateFile(str(cache()), 0xC0000000, 7, 0, 3, 0, 0)
    try:
        busy = finish(start(9, "read"))
    finally:
        _winapi.CloseHandle(handle)
    if not busy["query_view_fallback"] or busy["query_cache_loaded"] or busy["query_view_bytes"]:
        raise RuntimeError(f"writer did not disqualify the old session: {busy}")
    if not finish(start(10, "verify"))["query_view_verified"]:
        raise RuntimeError("query mapping did not recover")
    with cache().open("r+b") as bad:
        bad.write(b"corrupt")
    if finish(start(11, "verify"))["query_cache_loaded"]:
        raise RuntimeError("invalid query header accepted")
    if not finish(start(12, "verify"))["query_cache_loaded"]:
        raise RuntimeError("invalid query header did not recover")
    if finish(start(13, "read", opt=1))["query_cache_loaded"]:
        raise RuntimeError("accepted a cache after incompatible compiler options")
    finish(start(14, "stock", opt=1))
    cache().unlink()
    if finish(start(15, "read", opt=1))["query_cache_loaded"]:
        raise RuntimeError("accepted a missing query index")
    if not finish(start(16, "verify", opt=1))["query_cache_loaded"]:
        raise RuntimeError("missing query index did not recover")
    with cache().open("r+b") as bad:
        bad.seek(-1, 2)
        bad.truncate()
    if finish(start(17, "verify", opt=1))["query_cache_loaded"]:
        raise RuntimeError("accepted a truncated query index")
    if not finish(start(18, "read", opt=1))["query_cache_loaded"]:
        raise RuntimeError("truncated query index did not recover")
    finish(start(19, "stock", opt=1))
    for n in (20, 22, 24):
        with cache().open("r+b") as bad:
            if n == 24:
                bad.seek(-22, 2)
                last = bad.read(1)[0]
                bad.seek(-22, 2)
                bad.write(bytes([last ^ 1]))
            else:
                bad.seek(-21, 2)
                if n == 22:
                    bad.seek(int.from_bytes(bad.read(8), "little"))
                bad.write(b"\xff" * 8)
        if finish(start(n, "read", opt=1))["query_cache_loaded"]:
            raise RuntimeError("accepted an invalid query footer")
        if not finish(start(n + 1, "verify", opt=1))["query_cache_loaded"]:
            raise RuntimeError("invalid query footer did not recover")
    print("Verified query views, reader lifetime, writer fallback, invalidation, recovery and stock interchange")


def external_inputs_test(root, *, sysroot_view=False, modules=False):
    """Measure only eligible files. Keep normal path lookup, errors and execution."""
    from scaling import TABLE_FIELDS, check_tables
    work = root / "external-inputs"
    work.mkdir()
    env = benchmark.environment(STABLE)
    exe = DEST / "skyforge-rustc.exe"
    flags = ["--test", "--edition=2021", "read.rs", "-Cincremental=inc"]
    (work / "read.rs").write_text(
        '#[path="separate.rs"] mod input;\n#[test] fn check() { '
        'assert_eq!(input::number().to_string(), std::env::var("CHECK_VALUE").unwrap()); }\n',
        encoding="utf-8")
    module = work / "separate.rs"

    def build(n, mode, extra=(), error=None):
        source = f'pub fn number() -> usize {{ {n} + include!("offset.in") }}\n'
        module.write_bytes(source.encode())
        (work / "offset.in").write_text(str(2 * n), encoding="ascii")
        opts = dict(env, SKYFORGE_TRACE="1", SKYFORGE_SYSROOT_VIEW=mode,
                    SKYFORGE_MODULE_PROFILE="1" if modules and mode != "off" else "0")
        tool = "rustc" if mode == "stock" else exe
        p = subprocess.run([tool, *flags, *extra], cwd=work, env=opts, timeout=90, capture_output=True, text=True)
        if error:
            if p.returncode != 1 or error not in p.stderr:
                raise RuntimeError(p.stderr[-1600:])
            return
        if p.returncode:
            raise RuntimeError(p.stderr[-1600:])
        if not extra:
            subprocess.run([work / "read.exe"], env=dict(env, CHECK_VALUE=str(3 * n)), cwd=work,
                           check=True, capture_output=True, timeout=30)
        trace = {}
        for key, active, setting in (("sysroot_view", sysroot_view, mode), ("module_profile", modules, "1")):
            sample = measurement(p.stderr, *TABLE_FIELDS[key])
            if active and mode not in ("off", "stock"):
                check_tables(key, [sample], 1, setting)
                trace[key] = sample
            elif sample is not None:
                raise RuntimeError(f"unexpected {key} measurement")
        if "module_profile" in trace:
            s = trace["module_profile"]
            if s["module_files"] != 1 or s["module_bytes"] != len(source):
                raise RuntimeError(f"out-of-line module counted incorrectly: {s}")
        return trace.get("sysroot_view")

    build(1, "off")
    control = build(2, "control")
    verified = build(3, "verify")
    direct = build(4, "read")
    build(5, "stock")
    if sysroot_view:
        for view in (verified, direct):
            if (not view["sysroot_read"] or view["sysroot_read"] != control["sysroot_files"]
                    or view["sysroot_bytes"] != control["sysroot_bytes"]):
                raise RuntimeError((view, control))
        # Exercise conflicting writers only in a disposable metadata-only
        # sysroot. No installed file is mutated, aliased or opened for writing.
        target_lib = Path(benchmark.output(env, "rustc", "--print", "target-libdir"))
        disposable = work / "sysroot"
        libs = disposable / "lib/rustlib/x86_64-pc-windows-msvc/lib"
        libs.mkdir(parents=True)
        for path in target_lib.glob("lib*.rmeta"):
            shutil.copyfile(path, libs / path.name)
        core, = libs.glob("libcore-*.rmeta")
        metadata = ["--emit=metadata", "--sysroot", disposable]
        normal = build(6, "verify", metadata)
        with core.open("r+b"):
            busy = build(7, "verify", metadata)
        if not normal["sysroot_read"] or busy["sysroot_fallback"] != normal["sysroot_fallback"] + 1:
            raise RuntimeError((normal, busy))
        with core.open("r+b") as broken:
            broken.write(b"damaged")
        build(8, "stock", metadata, "error")
        build(8, "read", metadata, "error")
        shutil.copyfile(target_lib / core.name, core)
        if build(9, "read", metadata)["sysroot_fallback"]:
            raise RuntimeError("failed to recover after replacing the private metadata file")
    print(f"Verified out-of-line module edits, stock interchange, modules={modules}, sysroot={sysroot_view}")

def metadata_test(root):
    """Exercise rustc fallback, same-path edits and the lifetime of the file guard."""
    from scaling import metadata_counters, check_views
    env = benchmark.environment(STABLE)
    work = root / "metadata"
    work.mkdir()
    lib = work / "libprobe.rlib"
    driver = DEST / "skyforge-rustc.exe"
    args = ["--edition=2021", "--test", "read.rs", "--extern", f"probe={lib}", "-Cincremental=inc"]
    (work / "read.rs").write_text("""
#[test]
fn version() {
    assert_eq!(probe::ANSWER.to_string(), std::env::var("EXPECTED").unwrap());
}
""", encoding="utf-8")

    def library(n):
        (work / "probe.rs").write_text(f"pub const ANSWER: i32 = {n};", encoding="utf-8")
        subprocess.run(["rustc", "--crate-type=rlib", "probe.rs", "-o", lib], cwd=work, check=True, env=env)

    def build(mode, expected):
        # LINK refuses an open writer even with stock rustc. Stop at native
        # objects when exercising the loader with a conflicting handle.
        flags = ["--emit=obj"] if expected is None else []
        p = subprocess.run([driver, *args, *flags], env=dict(env, SKYFORGE_METADATA_VIEW=mode, SKYFORGE_TRACE="1"),
                           cwd=work, capture_output=True, text=True)
        if p.returncode:
            raise RuntimeError(p.stderr)
        view = metadata_counters(p.stderr)
        if mode == "off":
            if view is not None:
                raise RuntimeError("active metadata reader without opt-in")
        else:
            check_views([view], 1, mode)
        if expected is not None:
            subprocess.run([work / "read.exe"], env=dict(env, EXPECTED=str(expected)), cwd=work,
                           check=True, capture_output=True, timeout=30)
        return view

    library(8)
    build("off", 8)
    first = build("verify", 8)
    library(9)
    current = build("read", 9)
    build("check-reuse", 9)
    library(10)
    build("reuse", 10)
    control = build("verify", None)
    with lib.open("r+b"):
        guarded = build("verify", None)
    if (current["mapped_rlibs"] != first["mapped_rlibs"]
            or guarded["fallback_rlibs"] <= control["fallback_rlibs"]
            or guarded["mapped_rlibs"] >= control["mapped_rlibs"]):
        raise RuntimeError((first, current, control, guarded))

    # Test the exact guard code in isolation, including the lifetime of a cloned slice.
    shutil.copyfile(PATCHES / "views.rs", work / "views.rs")
    (work / "lifetime.rs").write_text(r"""
#![feature(rustc_private, windows_by_handle)]
#![allow(dead_code)]
extern crate rustc_driver as _;
extern crate rustc_data_structures;
extern crate rustc_metadata;
extern crate rustc_session;
extern crate rustc_target;
mod views;
""", encoding="utf-8")
    with (work / "views.rs").open("a", encoding="utf-8") as harness:
        harness.write(r"""
#[test]
fn lifetime() {
    let src = Path::new("libprobe.rlib");
    let alias = Path::new("alias.rlib");
    std::fs::hard_link(src, alias).unwrap();
    let (owner, len) = guarded(src).unwrap();
    let last = owner.clone();
    drop(owner);
    assert!(last.len() > 0 && last.len() < len);
    let attempt = || File::options().write(true).open(alias);
    assert_eq!(attempt().unwrap_err().raw_os_error(), Some(32));
    assert!(std::fs::remove_file(src).is_err());
    drop(last);
    let writer = attempt().unwrap();
    assert!(guarded(src).is_none());
    drop(writer);
    assert!(guarded(src).is_some());
    let policy = Policy::default();
    let (mapped, size) = reused(src, &policy).unwrap();
    let (hit, hit_size) = reused(alias, &policy).unwrap();
    assert_eq!(mapped.as_ptr(), hit.as_ptr());
    assert_eq!(size, hit_size);
    assert_eq!(&*mapped, &*hit);
    assert_eq!(policy.hits.load(Relaxed), 1);
    assert_eq!(policy.hit_bytes.load(Relaxed), size as u64);
    drop(mapped);
    assert!(attempt().is_err());
    drop(hit);
    // A weak entry must not keep the mapping or handle alive.
    let writer = attempt().unwrap();
    assert!(reused(src, &policy).is_none());
    drop(writer);
    let _fresh = reused(src, &policy).unwrap();
    assert_eq!(policy.hits.load(Relaxed), 1);
    assert_eq!(policy.misses.load(Relaxed), 2);
    drop(_fresh);
    std::fs::remove_file(alias).unwrap();
}
""")
    subprocess.run(["rustc", "--crate-name", "lifetime", "--edition=2021", "-Cprefer-dynamic",
                    "--test", "lifetime.rs"],
                   cwd=work, check=True, env=dict(env, RUSTC_BOOTSTRAP="lifetime"))
    subprocess.run([work / "lifetime.exe"], cwd=work, check=True, env=env, timeout=30)
    lib.write_bytes(b"!<arch>\n")
    for compiler in ("rustc", driver):
        p = subprocess.run([compiler, *args], env=dict(env, SKYFORGE_METADATA_VIEW="read"),
                           cwd=work, capture_output=True, text=True)
        if p.returncode != 1 or "E0786" not in p.stderr:
            raise RuntimeError(f"unexpected bad archive handling: {p.stderr}")
    print("Verified metadata bytes, dependency replacement, guard lifetime and fallback")


def check(root):
    env = benchmark.environment(STABLE)
    driver = DEST / "skyforge-rustc.exe"
    inc = root / "shared-history"
    first = root / "first"
    second = root / "second"
    first.mkdir()
    second.mkdir()

    def compile(tree, number, mode="verify", *, count=130, fail=False, reader=None,
                missing_lib=False, keep_dead=False, delta=None):
        token = f"{tree.name}-{number}"
        (tree / "data").write_text(token, encoding="ascii")
        code = "\n".join(f"pub fn f{i}() -> u32 {{ {i + number} }}" for i in range(count))
        code += """
#[test]
fn reads_own_inputs() {
    let expected = std::env::var("CHECK_TOKEN").unwrap();
    assert_eq!(env!("TREE_TOKEN"), expected);
    assert_eq!(include_str!("data"), expected);
    assert_eq!(file!(), "main.rs");
    assert_eq!(f0(), expected.split('-').next_back().unwrap().parse::<u32>().unwrap());
}
"""
        if fail:
            code += 'const INVALID: u32 = "expected failure";\n'
        if missing_lib:
            code += '#[link(name="missing_skyforge_9164")] extern "C" {}'
        (tree / "main.rs").write_bytes(code.encode())
        compiler = "rustc" if mode == "stock" else driver
        child = dict(env, TREE_TOKEN=token, SKYFORGE_TRACE="1", SKYFORGE_GRAPH_WRITES=mode)
        cmd = [compiler, "main.rs", "--crate-name", "graph_test", "--edition=2021", "--test",
               "-O", "-C", f"incremental={inc}", "--out-dir", tree]
        if keep_dead:
            cmd.extend(["-C", "link-dead-code=yes", "-C", "debuginfo=2"])
        if reader:
            cmd = [root / "reader.exe", reader, *cmd, "--cfg", "incompatible"]
        result = subprocess.run(cmd, cwd=tree, capture_output=True, text=True, env=child)
        if missing_lib:
            if (not result.returncode or "missing_skyforge_9164" not in result.stderr
                    or measurement(result.stderr, "checkpoint_step") != dict(checkpoint_step=1)):
                raise RuntimeError(result.stderr[-1500:])
            return
        if fail:
            if result.returncode != 1 or "mismatched types" not in result.stderr:
                raise RuntimeError(result.stderr)
            return
        if result.returncode:
            raise RuntimeError(result.stderr)
        done = subprocess.run([tree / "graph_test.exe"], cwd=tree, capture_output=True, text=True,
                              check=True, env=dict(env, CHECK_TOKEN=token))
        if "1 passed" not in done.stdout:
            raise RuntimeError(done.stdout)
        if mode == "checkpoint":
            step = measurement(result.stderr, "checkpoint_step")["checkpoint_step"]
            if delta is not None:
                from scaling import check_deltas, delta_counters
                sample = delta_counters(result.stderr)
                check_deltas([sample], [step], env["SKYFORGE_GRAPH_DELTA"])
                delta.append(sample)
            return step
        return graph_counters(result.stderr)

    def require(row, verified):
        if row is None or row["graph_verified"] != verified or not row["graph_bytes"]:
            raise RuntimeError(f"expected a graph write, received {row}")
        return row["graph_bytes"]

    # Grow and shrink across the encoder's buffer boundary. Exchange the
    # directory with the stock compiler at both ends of the series.
    compile(first, 1, "stock")
    compile(first, 2)
    base = require(compile(first, 3), True)
    large = require(compile(first, 4, count=512), True)
    small = require(compile(first, 5), True)
    if not (small < large and base < large):
        raise RuntimeError("expected the graph to grow and shrink")
    require(compile(first, 6, "compare"), False)
    compile(first, 7, "stock")
    compile(first, 8, fail=True)
    compile(first, 9)
    require(compile(first, 10), True)

    folder, = inc.glob("graph_test-*")
    spare = folder / "skyforge-spare-graph-v2"
    # A spare is just scratch. It might be incomplete or already shared with
    # an immutable checkpoint. It must never be trusted for any byte.
    spare.unlink(missing_ok=True)
    spare.write_bytes(b"short")
    require(compile(first, 11), True)
    spare.unlink(missing_ok=True)
    original = root / "other-file"
    original.write_bytes(b"never mutate another link")
    os.link(original, spare)
    if compile(first, 12) is not None or original.read_bytes() != b"never mutate another link":
        raise RuntimeError("the compiler accepted an aliased scratch file")
    spare.unlink(missing_ok=True)
    spare.write_bytes(b"busy")
    with spare.open("rb") as handle:
        if compile(first, 13) is not None or handle.read() != b"busy":
            raise RuntimeError("the compiler accepted an open scratch file")

    # Hold the same shared lock as a real incremental reader during the
    # other compiler's entire lifetime. Waiting for a race would be flaky.
    (root / "reader.rs").write_text("""
fn main() {
    let mut args = std::env::args_os().skip(1);
    let file = std::fs::File::open(args.next().unwrap()).unwrap();
    file.try_lock_shared().unwrap();
    let status = std::process::Command::new(args.next().unwrap()).args(args).status().unwrap();
    assert!(status.success());
}
""", encoding="utf-8")
    subprocess.run(["rustc", "reader.rs"], cwd=root, env=env, check=True)
    previous, = (p for p in folder.glob("s-*") if p.is_dir() and not p.name.endswith("-working"))
    lock = folder / (previous.name.rsplit("-", 1)[0] + ".lock")

    def contents():
        return {p.name: hashlib.sha256(p.read_bytes()).digest() for p in previous.iterdir()}

    before = contents()
    compile(second, 14, reader=lock)
    if not before or contents() != before:
        raise RuntimeError("incompatible flags invalidated a concurrent reader's files")

    with ThreadPoolExecutor(max_workers=2) as pool:
        for step in range(6):
            pending = [pool.submit(compile, tree, 15 + step) for tree in (first, second)]
            for item in pending:
                item.result()
    compile(first, 21, "stock")
    compile(second, 22, "control")
    print("Verified compiler interchange, graph bytes, aliases, failure recovery and concurrent publication")

    def completed():
        return [p for p in folder.glob("s-*") if p.is_dir() and not p.name.endswith("-working")]

    def checkpoint(n, expected):
        observed = compile(first, n, "checkpoint")
        if observed != expected:
            raise RuntimeError(f"unexpected checkpoint {observed}, expected {expected} at {n}")

    # A changed working directory and an intervening stock publication
    # must both start a fresh sequence with an ordinary save.
    checkpoint(22, 0)
    compile(first, 22, "stock")
    checkpoint(23, 0)
    previous, = completed()
    before = contents()
    # The deliberately failed earlier build may still have its own
    # working directory until rustc's garbage collection grace period.
    existing = set(folder.glob("s-*-working"))
    checkpoint(24, 1)
    checkpoint(25, 2)
    if completed() != [previous] or contents() != before or set(folder.glob("s-*-working")) - existing:
        raise RuntimeError("an intermediate compile replaced or changed an earlier checkpoint")
    checkpoint(26, 0)
    if completed() == [previous]:
        raise RuntimeError("exhausted checkpoint budget without publishing")
    previous, = completed()
    before = contents()
    compile(first, 27, "checkpoint", fail=True)
    if completed() != [previous] or contents() != before:
        raise RuntimeError("failed edit changed the checkpoint")
    checkpoint(28, 2)
    checkpoint(29, 0)
    token = folder / "skyforge-checkpoint-v3"
    saved = token.read_bytes()
    other = root / "checkpoint-alias"
    os.link(token, other)
    checkpoint(30, 0)
    if other.read_bytes() != saved:
        raise RuntimeError("modified a hard-linked admission counter")
    other.unlink()
    with token.open("rb"):
        checkpoint(31, 0)
    for i, bad in enumerate((b"partial", saved[:-1], saved[:8] + b"\0" + saved[9:], saved[:-1] + b"!")):
        token.write_bytes(bad)
        checkpoint(32 + i, 0)
        if token.read_bytes() != bad:
            raise RuntimeError("modified an unknown checkpoint file")
    token.unlink()
    checkpoint(36, 0)
    previous, = completed()
    before = contents()
    compile(first, 37, "checkpoint", missing_lib=True)
    if completed() != [previous] or contents() != before:
        raise RuntimeError("failed link changed the checkpoint")
    checkpoint(38, 2)
    checkpoint(39, 0)
    previous, = completed()
    next(previous.glob("*.o")).unlink()
    checkpoint(40, 0)
    for value in (41, 42):
        if compile(first, value, "checkpoint", keep_dead=True) != 0:
            raise RuntimeError("deferred saving with a potentially incremental debug link")
    compile(second, 43, "stock")
    env["SKYFORGE_CHECKPOINT_SESSION"] = "a" * 16
    checkpoint(44, 0)
    checkpoint(45, 1)
    env["SKYFORGE_CHECKPOINT_SESSION"] = "b" * 16
    checkpoint(46, 0)
    checkpoint(47, 1)
    env.pop("SKYFORGE_CHECKPOINT_SESSION")
    checkpoint(48, 0)
    env["SKYFORGE_CHECKPOINT_INTERVAL"] = "6"
    checkpoint(49, 0)
    previous, = completed()
    before = contents()
    for step in range(1, 6):
        checkpoint(49 + step, step)
        if completed() != [previous] or contents() != before:
            raise RuntimeError("longer checkpoint interval changed the baseline")
    checkpoint(55, 0)
    if completed() == [previous]:
        raise RuntimeError("did not refresh at the requested checkpoint interval")
    env["SKYFORGE_CHECKPOINT_INTERVAL"] = "12"
    checkpoint(56, 0)
    checkpoint(57, 1)
    env["SKYFORGE_CHECKPOINT_INTERVAL"] = "6"
    checkpoint(58, 0)
    env["SKYFORGE_CHECKPOINT_INTERVAL"] = "invalid"
    checkpoint(59, 0)
    checkpoint(60, 0)
    env.pop("SKYFORGE_CHECKPOINT_INTERVAL")
    checkpoint(61, 0)
    env["SKYFORGE_CHECKPOINT_INTERVAL"] = "1"
    checkpoint(161, 0)
    published = completed()
    checkpoint(162, 0)
    if completed() == published:
        raise RuntimeError("expected a complete checkpoint on every edit")
    env.pop("SKYFORGE_CHECKPOINT_INTERVAL")
    print("Verified checkpoint refresh, immutable baselines, failed edits and busy or aliased counters")

    def save(n, expected, mode="verify", *, session=None, claimed=True):
        env["SKYFORGE_GRAPH_DELTA"] = mode
        if session is not None:
            env["SKYFORGE_CHECKPOINT_SESSION"] = f"{session:016x}"
        samples = []
        step = compile(first, n, "checkpoint", delta=samples)
        row, = samples
        if (step != expected or (not step and row["delta_claimed"] != claimed)
                or list(folder.glob("*/skyforge-reference.bin"))):
            raise RuntimeError(f"unexpected checkpoint {n}: {step} / {row}")
        return row

    spare.unlink(missing_ok=True)
    save(62, 0, session=1, claimed=False)
    if not spare.is_file() or spare.stat().st_nlink != 1:
        raise RuntimeError("no private graph retired")
    previous, = completed()
    state = contents()
    save(63, 1)
    save(64, 2)
    if completed() != [previous] or contents() != state:
        raise RuntimeError("deferred delta changed the prior session")
    row = save(65, 0)
    if not row["delta_views"] or not row["delta_matched_bytes"]:
        raise RuntimeError(f"no graph matches on a small edit: {row}")
    spare.unlink()
    spare.write_bytes(bytes(300_000))
    if not save(66, 0, session=2)["delta_fallback"]:
        raise RuntimeError("dense changes escaped the bounded delta buffer")
    spare.unlink()
    spare.write_bytes(b"short")
    if not save(67, 0, session=3)["delta_fallback"]:
        raise RuntimeError("short scratch avoided growth fallback")
    with spare.open("ab") as output:
        output.write(bytes(600_000))
    save(68, 0, session=4)
    save(69, 0, mode="stream", session=5)
    with spare.open("rb") as handle:
        before = handle.read()
        save(70, 0, session=6, claimed=False)
        if spare.read_bytes() != before:
            raise RuntimeError("a busy scratch file changed")
    spare.unlink()
    os.link(original, spare)
    save(71, 0, session=7, claimed=False)
    if original.read_bytes() != b"never mutate another link":
        raise RuntimeError("aliased delta target changed")
    spare.unlink()
    # The first save consumes one additional admission for session 10.
    # Subsequent full checkpoints resume the unshortened period.
    env["SKYFORGE_CHECKPOINT_SPREAD"] = "1"
    save(72, 0, session=10, claimed=False)
    for n, step in enumerate((2, 0, 1, 2, 0), 73):
        save(n, step)
    previous, = completed()
    state = contents()
    compile(first, 78, "checkpoint", fail=True)
    if completed() != [previous] or contents() != state:
        raise RuntimeError("failed edit changed a staggered checkpoint")
    save(79, 2)
    compile(first, 80, "stock")
    print("Verified bounded graph windows, fallbacks, byte equality, deferral and staggered saves")


@contextmanager
def hold_receipt(root, env, *, slots=False):
    """Run the same lifetime owner as the experimental session launcher."""
    shutil.copyfile(PATCHES / "receipt.rs", root / "receipt.rs")
    (root / "owner.rs").write_text("""
#![feature(windows_by_handle)]
mod receipt;
use std::io::{BufRead, Seek, Write};
fn main() {
    let (mut f, token) = receipt::create().unwrap();
    let _slots = if std::env::args().nth(1).as_deref() == Some("slots") {
        let (owner, id) = receipt::create_slots(&token).unwrap();
        println!("{}", id);
        Some(owner)
    } else { None };
    println!("{}", token);
    println!("{}", std::env::temp_dir().join(format!("skyforge-link-{}.tmp", &token[..32])).display());
    for command in std::io::stdin().lock().lines() {
        match &*command.unwrap() {
            "busy" => f.try_lock().unwrap(),
            "release" => f.unlock().unwrap(),
            "damage" => {
                f.seek(std::io::SeekFrom::End(-1)).unwrap();
                f.write_all(&[9, 8, 7]).unwrap();
            }
            "size" => (),
            _ => panic!("unexpected command"),
        }
        println!("{}", f.metadata().unwrap().len());
    }
}
""", encoding="utf-8")
    subprocess.run(["rustc", "--crate-name", "owner", "owner.rs", "--edition=2024"],
                   cwd=root, env=dict(env, RUSTC_BOOTSTRAP="owner"), check=True)
    # CI checkouts and the ambient temp folder can be on different
    # volumes. Exercise the hardlink path on the fixture's own volume.
    local = patch.dict(env, TMP=str(root), TEMP=str(root)) if slots else nullcontext()
    with local, subprocess.Popen([root / "owner.exe", "slots" if slots else "plain"], cwd=root,
                                 env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        slot_id = proc.stdout.readline().strip() if slots else None
        token = proc.stdout.readline().strip()
        path = Path(proc.stdout.readline().strip())
        if len(token) != 56 or not path.is_file():
            raise RuntimeError("could not open session receipt")
        env["SKYFORGE_LINK_RECEIPT"] = token
        if slots:
            env["SKYFORGE_LINK_SLOTS"] = slot_id
            pool = path.with_name("skyforge-objects-" + token[:32])
            if not pool.is_dir() or len(slot_id) != 24:
                raise RuntimeError("missing slot directory")

        def command(text):
            proc.stdin.write(text + "\n")
            proc.stdin.flush()
            return int(proc.stdout.readline())

        try:
            yield command
        finally:
            if slots:
                env.pop("SKYFORGE_LINK_SLOTS")
            env.pop("SKYFORGE_LINK_RECEIPT")
            proc.stdin.close()
            if proc.wait(timeout=10) or path.exists() or (slots and pool.exists()):
                raise RuntimeError("session receipt survived shutdown")


def object_test(root, *, bitcode=False):
    driver = DEST / "skyforge-rustc.exe"
    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1")
    extra = "-0123456789abcdef"
    stage = root / (".sf" + extra)
    src = root / "objects.rs"
    inc = root / "objects"
    exe = root / f"objects{extra}.exe"

    def directory_at(units):
        padding = units - len(str(root).encode("utf-16-le")) // 2 - 1
        if padding < 3:
            raise RuntimeError("run the path-boundary check from a shorter checkout")
        # This character occupies two UTF-16 code units.
        return root / ("\U0001f332" + "x" * (padding - 2))

    def compile(number, mode, *, reserve=None, functions=72, opt="-O", step=None, busy=False,
                require_fresh=False, missing_lib=False, history=None, output=root, keep_all=False):
        # The expected answer comes from the test environment, so a stale
        # program with matching stale constants cannot pass.
        terms = "+".join(f"m{i}::f()" for i in range(functions))
        code = "\n".join(
            f"mod m{i} {{ #[inline(never)] pub fn f()->u32 {{ std::hint::black_box({i or number}) }} }}"
            for i in range(functions))
        code += '\n#[test] fn value() { assert_eq!(std::env::var("EXPECTED").unwrap(), ('
        code += terms + ').to_string()); }'
        if missing_lib:
            code += '\n#[link(name="missing_skyforge_9164")] extern "C" {}'
        src.write_text(code, encoding="utf-8")
        compiler = "rustc" if mode == "stock" else driver
        child = dict(env, SKYFORGE_BATCH_CGU=mode)
        if mode in ("retain", "slots"):
            child["SKYFORGE_RELEASE_GRAPH"] = "early"
            if bitcode:
                child.update(SKYFORGE_BORROW_BITCODE="1", SKYFORGE_VERIFY_BITCODE="1")
        if mode in ("scratch", "retain", "slots"):
            child.update(SKYFORGE_PHASE_PROFILE="1", SKYFORGE_INPUT_IO="1")
        if step is not None:
            child["SKYFORGE_GRAPH_WRITES"] = "checkpoint"
        if mode == "prefetch":
            child.update(SKYFORGE_FRONTEND_JOBS="4", SKYFORGE_PREFETCH_HIR="1")
        if reserve:
            child.update(SKYFORGE_OBJECT_STAGE=reserve, SKYFORGE_MSVC_INCREMENTAL="force")
        cmd = [compiler, src, "--test", "--edition=2021", opt, "-C", f"incremental={inc}",
               "-C", f"extra-filename={extra}", "--out-dir", output]
        result = subprocess.run(cmd, cwd=root, env=child, capture_output=True, text=True)
        if (mode in ("retain", "slots")) != (measurement(result.stderr, "early_graph") == {"early_graph": 1}):
            raise RuntimeError(f"unexpected graph lifetime at edit {number}: {result.stderr[-1000:]}")
        borrowed = measurement(result.stderr, "borrowed_bitcode")
        if mode in ("retain", "slots") and bitcode:
            count = borrowed["borrowed_bitcode"] if borrowed else -1
            if (step and count < 32) or (not step and count != 0):
                raise RuntimeError(f"unexpected pre-LTO input count at edit {number}: {borrowed}")
        elif borrowed is not None:
            raise RuntimeError("used bitcode redirection without opting in")
        if missing_lib:
            if (not result.returncode or "missing_skyforge_9164" not in result.stderr
                    or measurement(result.stderr, "checkpoint_step") != dict(checkpoint_step=step)
                    or not measurement(result.stderr, "digested", "generated")
                    or list(root.glob("*.--*")) or marker.exists()):
                raise RuntimeError(f"failed digest link did not clean up: {result.stderr[-1000:]}")
            return
        if result.returncode:
            raise RuntimeError(result.stderr)
        checkpoint = measurement(result.stderr, "checkpoint_step")
        if step is not None and checkpoint != dict(checkpoint_step=step):
            raise RuntimeError(f"expected batch checkpoint step {step} at {number}, got {checkpoint}")
        digest = measurement(result.stderr, "digested", "generated")
        journal = input_history(result.stderr)
        if history is not None:
            if not journal or journal["compared"] < 32:
                raise RuntimeError(f"missing link input comparison at edit {number} in {output}: "
                                   f"{result.stderr[-1000:]}")
            if ((journal["matching"] > 0) != (history != "new")
                    or (journal["renamed"] > 0) != (history == "revert")
                    or (history == "replay" and not journal["refreshed"])):
                raise RuntimeError(f"unexpected {history} history at {number}: {journal}")
        elif journal:
            raise RuntimeError("used a link receipt without a valid owner")
        if reserve == "digest" and not busy:
            if not digest or digest["digested"] < 32:
                raise RuntimeError(f"incomplete object naming at {number}: {digest}")
            if mode == "control" and digest["generated"] != 0:
                raise RuntimeError("trusted a fresh object without an LLVM decision")
            if require_fresh and not digest["generated"]:
                raise RuntimeError("missing fresh LLVM input for reversion check")
        elif digest and not journal:
            raise RuntimeError("took the digest path without a reservation")
        if mode == "prefetch":
            counters = measurement(result.stderr, "hir_prefetched", "index_us", "prefetch_us")
            if not counters or counters["hir_prefetched"] < functions:
                raise RuntimeError(f"missing HIR owners: {counters}")
        expected = str(number + sum(range(functions)))
        subprocess.run([output / exe.name], cwd=root, env=dict(env, EXPECTED=expected), check=True,
                       stdout=subprocess.PIPE)
        batch = object_counters(result.stderr)
        import input_costs
        costs = measurement(result.stderr, *input_costs.FIELDS)
        if mode in ("scratch", "retain", "slots"):
            input_costs.check(dict(input_costs=[costs], object_batches=[batch]), 1)
            if mode == "scratch" and batch and batch.get("scratch_objects") and (
                    costs["copied_objects"] < batch["scratch_objects"] or not costs["copied_bytes"]):
                raise RuntimeError(f"missed private object copies: {costs}")
            if mode == "slots" and journal and journal["refreshed"] and not costs["copied_objects"]:
                raise RuntimeError(f"missed private journal input: {costs}")
            if keep_all and (not batch or batch["retained_objects"] != batch["batched_cgus"]
                             or batch["batched_cgus"] != len(products()) or costs["copied_objects"]):
                raise RuntimeError(f"ordinary temporary for an unchanged object: {batch} {costs}")
        elif costs is not None:
            raise RuntimeError("reported input costs without opting in")
        if mode == "scratch":
            import phase_costs as phases
            phases.check_tasks(dict(compiler_phases=[phases.parse(result.stderr)], object_batches=[batch],
                                    backend_tasks=[phases.parse_tasks(result.stderr)]))
        return batch, "stage_reserved=1" in result.stderr

    def products():
        directory, = (p for p in inc.glob("*/s-*") if p.is_dir() and not p.name.endswith("-working"))
        return {p.name: p for p in directory.glob("*.o")}

    compile(1, "stock")
    compile(2, "control")
    # Keep the exact same initial history for each branch, including its
    # work-product names. Compare all object bytes with stock rustc.
    baseline = root / "baseline"
    shutil.copytree(inc, baseline, copy_function=os.link)
    old = {p.name: p for p in baseline.glob("*/s-*/*.o")}
    if len(old) < 32:
        raise RuntimeError("expected many codegen units")
    expected = None
    for index, mode in enumerate(("stock", "after", "overlap", "prefetch")):
        if index:
            inc.rename(root / f"finished-{index}")
            shutil.copytree(baseline, inc, copy_function=os.link)
        stats, staged = compile(3, mode)
        files = products()
        identities = {name for name, path in files.items()
                      if name in old and path.samefile(old[name])}
        hashes = {name: hashlib.sha256(p.read_bytes()).digest() for name, p in files.items()}
        if mode == "stock":
            expected = identities, hashes
        elif mode != "prefetch" and (not stats or stats["batched_cgus"] != len(identities)):
            raise RuntimeError(f"expected {len(identities)} reused objects, got {stats}")
        if staged or expected != (identities, hashes):
            raise RuntimeError("object bytes or identities differ from stock rustc")

    # Exercise a zero-change command, an unbatched fallback, a change in
    # codegen-unit layout, and reading the result back with the stock driver.
    compile(3, "overlap")
    compile(4, "overlap", functions=3)
    compile(5, "overlap", functions=96)
    compile(6, "stock", functions=96)
    compile(7, "overlap", opt="-Copt-level=0")

    stage.mkdir()
    guard = stage / "owner"
    guard.write_bytes(b"occupied")
    _, staged = compile(8, "overlap", reserve="1")
    if staged or guard.read_bytes() != b"occupied" or list(stage.iterdir()) != [guard]:
        raise RuntimeError("staging touched a directory it did not reserve")
    guard.unlink()
    stage.rmdir()
    for number in (9, 10, 11):
        stats, staged = compile(number, "overlap", reserve="1")
        if not staged or stage.exists() or (number > 9 and not stats):
            raise RuntimeError("missing batched objects or leaked staging directory")
    # Start with the regular incremental linker. The first switch to tag
    # mode must retain work, unlike switching to a different temporary dir.
    marker = root / ".sf-temporaries"
    compile(12, "overlap", reserve="0")
    for number, setting in ((13, "tag"), (14, "0"), (15, "tag")):
        stats, staged = compile(number, "overlap", reserve=setting)
        if not stats or staged != (setting == "tag") or marker.exists():
            raise RuntimeError("switching the tag lost incremental state or leaked the marker")
        if any(".--." in p.name for p in root.iterdir()):
            raise RuntimeError("temporary object left behind after successful link")
    marker.mkdir()
    guard = marker / "owner"
    guard.write_bytes(b"alive")
    stats, staged = compile(16, "overlap", reserve="tag")
    if staged or not stats or guard.read_bytes() != b"alive" or list(marker.iterdir()) != [guard]:
        raise RuntimeError("a competing or interrupted compiler lost its reservation")
    guard.unlink()
    marker.rmdir()
    # Abandoned hardlinks must never be opened for writing. Force the
    # collision path with a genuine work-product alias.
    before = next(iter(products().values()))
    alias = root / "unrelated-π.--.rcgu.o"
    os.link(before, alias)
    digest = hashlib.sha256(alias.read_bytes()).digest()
    stats, staged = compile(17, "overlap", reserve="tag")
    if staged or not stats or marker.exists() or hashlib.sha256(alias.read_bytes()).digest() != digest:
        raise RuntimeError("tag staging failed to protect an abandoned object")
    alias.unlink()
    stats, staged = compile(18, "overlap", reserve="tag")
    if not staged or not stats or marker.exists():
        raise RuntimeError("tag reservation did not recover")
    compile(19, "control")
    compile(20, "after", step=0)
    baseline = products()
    for number, mode, step in [(21, "after", 1), (20, "overlap", 2), (22, "after", 0)]:
        stats, _ = compile(number, mode, step=step)
        if not stats or (products() == baseline) != (step != 0):
            raise RuntimeError("inconsistent checkpoint publication after batch copying")
    if len(products()) != len(baseline):
        raise RuntimeError("checkpoint lost native products")
    compile(23, "overlap", reserve="tag", step=0)
    compile(24, "stock")
    digest = dict(reserve="digest")
    # The third command restores an old object after a different program
    # was linked. The only expected value is outside the executable.
    compile(25, "overlap", **digest, step=0)
    baseline = products()
    for number, step in [(26, 1), (25, 2), (27, 0)]:
        stats, staged = compile(number, "overlap", **digest, step=step)
        if not stats or not staged or (products() == baseline) != (step != 0):
            raise RuntimeError("inconsistent incremental-link checkpoint")
    # A busy reservation must keep rustc's private temporary names and
    # force an ordinary save. The next free build must start a new cycle.
    marker.mkdir()
    guard.write_bytes(b"alive")
    _, staged = compile(28, "overlap", **digest, busy=True, step=0)
    if staged or guard.read_bytes() != b"alive" or list(marker.iterdir()) != [guard]:
        raise RuntimeError("digest staging disturbed a competing reservation")
    guard.unlink()
    marker.rmdir()
    compile(29, "control", **digest, step=0)
    compile(30, "control", **digest, step=1)
    compile(29, "overlap", **digest, step=2)
    compile(31, "overlap", reserve="tag", step=0)
    compile(32, "stock")
    compile(33, "overlap", **digest, step=0)
    compile(34, "overlap", **digest, step=1, require_fresh=True)
    compile(33, "overlap", reserve="tag", step=0)
    compile(35, "overlap", **digest, step=0)
    saved = next(iter(products().values())).parent
    def inventory():
        return {f.name: hashlib.sha256(f.read_bytes()).digest() for f in saved.iterdir() if f.is_file()}
    hashes = inventory()
    compile(36, "overlap", **digest, step=1, missing_lib=True)
    if inventory() != hashes:
        raise RuntimeError("failed digest link damaged its baseline")
    compile(35, "overlap", **digest, step=2)
    compile(37, "fused", **digest, step=0, require_fresh=True)
    baseline = products()
    stats, staged = compile(38, "fused", **digest, step=1, require_fresh=True)
    if not stats or not staged or products() != baseline:
        raise RuntimeError("unexpected fused checkpoint state")
    compile(37, "fused", **digest, step=2)
    compile(39, "fused", **digest, step=0)
    compile(40, "fused", **digest, step=1, missing_lib=True)
    compile(39, "fused", **digest, step=2)
    compile(41, "stock")
    compile(401, "scratch", **digest, step=0)
    def native_state():
        files = list(products().values())
        if bitcode:
            files += list(files[0].parent.glob("*.pre-lto.bc"))
        return {path.name: (path.stat().st_ino, path.stat().st_mtime_ns, path.stat().st_file_attributes,
                            hashlib.sha256(path.read_bytes()).digest()) for path in files}
    saved = native_state()
    for number, step in [(402, 1), (401, 2), (403, 0)]:
        counts, staged = compile(number, "scratch", **digest, step=step)
        if (not staged or not counts or not counts.get("scratch_objects")
                or (step and native_state() != saved)):
            raise RuntimeError("scratch inputs missing or changed the original archive")
    compile(404, "scratch", **digest, step=1, missing_lib=True)
    compile(403, "scratch", **digest, step=2)
    # Recompile identical source so no fresh regular object can supply
    # the filename for either Windows linker helper.
    compile(501, "stock")
    pool = root / ".sf-objects-v1"
    initial, _ = compile(501, "retain", **digest, step=0, keep_all=True)
    if not initial or initial.get("new_aliases", 0) < 32:
        raise RuntimeError(f"did not pin expected linker inputs: {initial}")
    saved = native_state()
    if bitcode and sum(name.endswith(".pre-lto.bc") for name in saved) < 32:
        raise RuntimeError("missing bitcode after full checkpoint")
    aliases = {p.name: p.stat().st_ino for p in pool.iterdir()}
    if len(aliases) != initial["new_aliases"] or len(aliases) > 512:
        raise RuntimeError("unexpected retained input directory")
    for number, step in [(502, 1), (501, 2), (503, 0)]:
        counts, staged = compile(number, "retain", **digest, step=step)
        if (not staged or counts["retained_objects"] - counts["new_aliases"] < 32
                or (step and native_state() != saved) or list(root.glob("*.--*"))):
            raise RuntimeError(f"failed retained-input check: {counts}")
    if any((pool / k).stat().st_ino != inode for k, inode in aliases.items()):
        raise RuntimeError("renamed or replaced a retained object")
    # A matching name cannot authorize reuse. Break a link before writing
    # so even this adversarial fixture leaves incremental inputs intact.
    saved = native_state()
    ids = {v[0] for v in saved.values()}
    stale, same = [p for p in pool.iterdir() if p.stat().st_ino in ids][:2]
    stale.unlink()
    stale.write_bytes(b"unrelated occupant")
    identical = same.read_bytes()
    same.unlink()
    same.write_bytes(identical)
    compile(504, "retain", **digest, step=1, missing_lib=True)
    checked, _ = compile(503, "retain", **digest, step=2)
    if (stale.read_bytes() != b"unrelated occupant" or native_state() != saved
            or same.read_bytes() != identical or checked["equal_aliases"] != 1):
        raise RuntimeError("touched a replaced input or original native archive")
    obstacle = pool / "unknown"
    obstacle.write_bytes(b"other")
    fallback, _ = compile(505, "retain", **digest, step=0)
    if fallback["retained_objects"] or obstacle.read_bytes() != b"other":
        raise RuntimeError("used an unrecognized retention directory")
    pool.rename(root / "pool-test")
    for limit, n, length in (("slots", 512, 0), ("bytes", 1, 64 << 20)):
        pool.mkdir()
        for i in range(n):
            with (pool / f"-h{i:064x}.o").open("xb") as item:
                item.truncate(length)
        counts, _ = compile(506 if n > 1 else 507, "retain", **digest)
        if (counts["retained_objects"] or len(list(pool.iterdir())) != n
                or any(p.stat().st_size != length for p in pool.iterdir())):
            raise RuntimeError(f"exceeded {limit} budget for retained objects")
        pool.rename(root / f"full-{limit}")
    compile(41, "stock")
    print("Verified retained LINK inputs, collisions, failed links and immutable checkpoints")
    def tracked(n, step, history=None, *, missing_lib=False):
        return compile(n, "overlap", reserve="journal", step=step, history=history, missing_lib=missing_lib)

    with hold_receipt(root, env) as book:
        tracked(42, 0, "new")
        size = book("size")
        if size < 193 or size > 4096 * 65 + 128:
            raise RuntimeError("unexpected session record size")
        tracked(43, 1, "repeat")
        tracked(42, 2, "replay")
        tracked(42, 0, "replay")
        tracked(44, 1, "repeat")
        tracked(45, 2, missing_lib=True)
        if book("size") != 40:
            raise RuntimeError("retained a receipt after failed LINK")
        tracked(44, 0, "new")
        book("busy")
        _, staged = tracked(46, 0)
        book("release")
        if staged:
            raise RuntimeError("used a busy journal")
        # The intervening non-journal link changed a clean name. Its
        # cached bytes now need a new name instead of a timestamp guess.
        tracked(46, 0, "revert")
        tracked(47, 1, "repeat")
        book("damage")
        _, staged = tracked(48, 0)
        if staged or book("size") != size + 2:
            raise RuntimeError("used or modified a corrupt journal")
    with hold_receipt(root, env):
        tracked(48, 0, "new")
        images = (exe, exe.with_suffix(".ilk"))
        for path in images:
            shutil.copy2(path, root / ("saved" + path.suffix))
        tracked(49, 1, "repeat")
        tracked(49, 2, "repeat")
        tracked(49, 0, "repeat")
        # Restore an older EXE and ILK in place. The compiler now has
        # *all* of the newer objects cached, including the changed one.
        for path in images:
            shutil.copy2(root / ("saved" + path.suffix), path)
        def snapshot():
            return {name: (path.stat().st_ino, path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).digest())
                    for name, path in products().items()}
        original = snapshot()
        tracked(49, 1, "replay")
        if snapshot() != original:
            raise RuntimeError("refresh changed a cached object or its timestamp")
    with hold_receipt(root, env):
        # A new live session starts with a complete save even when the
        # last session left a deferral available.
        abandoned = root / ("stale.--j" + "0" * 32 + ".rcgu.o")
        abandoned.write_bytes(b"old")
        tracked(50, 0, "new")
        if abandoned.read_bytes() != b"old":
            raise RuntimeError("the new namespace touched an abandoned input")
        abandoned.unlink()
        # A single object with a coarse timestamp must not disable
        # journal use, poison the watermark or invalidate other names.
        def coarse_timestamp():
            coarse = next(iter(products().values()))
            replacement = root / "private-object"
            shutil.copyfile(coarse, replacement)
            stamp = int(coarse.stat().st_mtime)
            os.utime(replacement, (stamp, stamp))
            replacement.replace(coarse)

        coarse_timestamp()
        tracked(50, 1, "revert")
        tracked(50, 2, "revert")
        # The longest journal path adds a separator, a 24-unit stem and
        # an 84-unit assembly suffix. Leave one UTF-16 unit for the NUL.
        deep = directory_at(150)
        deep.mkdir()
        compile(50, "overlap", reserve="journal", step=0, history="new", output=deep)
        coarse_timestamp()
        compile(50, "overlap", reserve="journal", step=1, history="revert", output=deep)
        if list(deep.glob("*.--*")) or (deep / ".sf-temporaries").exists():
            raise RuntimeError("abandoned a long journal path after reversion")
        oversized = directory_at(151)
        oversized.mkdir()
        _, staged = compile(50, "overlap", reserve="journal", step=0, output=oversized)
        if staged or list(oversized.glob("*.--*")) or (oversized / ".sf-temporaries").exists():
            raise RuntimeError("used a journal name beyond the Windows path limit")
        compile(51, "overlap", reserve="tag", step=0)
        # Do not carry a deliberately coarse timestamp into the all-hit
        # case. Give only the disposable name a new file and precise time.
        for obj in products().values():
            if obj.stat().st_mtime_ns % 10_000_000 == 0:
                replacement = root / "precise-object"
                shutil.copyfile(obj, replacement)
                stamp = (int(time.time()) - 1) * 1_000_000_000 + 1_000_000
                os.utime(replacement, ns=(stamp, stamp))
                replacement.replace(obj)
    print("Verified link history, reversion, failed links, busy sessions, restored EXE/ILK and immutable inputs")
    with hold_receipt(root, env, slots=True) as receipt:
        def slotted(n, step, history, **opts):
            batch, staged = compile(n, "slots", reserve="journal", step=step, history=history, **opts)
            if not staged or not batch or batch.get("retained_objects", 0) < 32:
                raise RuntimeError(f"did not retain session links: {batch}")
            return batch

        initial = slotted(51, 0, "new", keep_all=True)
        if initial["new_aliases"] != initial["retained_objects"]:
            raise RuntimeError("the new session inherited someone else's slots")
        # Replace only disposable aliases. Equal content with a future
        # mtime must not move the journal watermark past all later edits.
        slots = root / ("skyforge-objects-" + env["SKYFORGE_LINK_RECEIPT"][:32])
        aliases = sorted(slots.glob("-h*.o"))
        if len(aliases) < 12:
            raise RuntimeError("no persistent session inputs to exercise")
        future = time.time() + 86400
        for alias in aliases[:6]:
            private = root / "future-object"
            shutil.copyfile(alias, private)
            os.utime(private, (future, future))
            private.replace(alias)
        for path in images:
            shutil.copy2(path, root / ("saved" + path.suffix))
        # Mark a private snapshot input read-only. Neither its mode nor its
        # bytes should change, and no extra alias may survive this edit.
        immutable = next(p for p in products().values() if p.samefile(aliases[10]))
        private = root / "readonly-object"
        shutil.copyfile(immutable, private)
        private.replace(immutable)
        immutable.chmod(stat.S_IREAD)
        try:
            protected = snapshot()
            again = slotted(52, 1, "repeat")
            if (snapshot() != protected or immutable.stat().st_nlink != 1
                    or immutable.stat().st_mode & stat.S_IWRITE):
                raise RuntimeError("read-only work product was linked or mutated")
        finally:
            immutable.chmod(stat.S_IWRITE)
        if again["new_aliases"] >= again["retained_objects"]:
            raise RuntimeError("did not preserve any names across edits")
        slotted(51, 2, "replay")
        slotted(52, 0, "repeat")
        for path in images:
            shutil.copy2(root / ("saved" + path.suffix), path)
        prior = snapshot()
        # Slot receipts bind both LINK outputs. Replacing the image and its
        # database must start a fresh namespace, even with restored mtimes.
        restarted = slotted(52, 0, "new")
        if restarted["new_aliases"] != restarted["retained_objects"]:
            raise RuntimeError("restored LINK outputs reused stale slot names")
        if snapshot() != prior:
            raise RuntimeError("restoring an old image changed a compiler input")
        slotted(52, 1, "repeat")
        compile(53, "slots", reserve="journal", step=2, missing_lib=True)
        if receipt("size") != 40:
            raise RuntimeError("failed link left the slot namespace valid")
        slotted(54, 0, "new")
        slot_id = env["SKYFORGE_LINK_SLOTS"]
        env["SKYFORGE_LINK_SLOTS"] = "0" * 24
        # Losing the slot directory must still permit a read-only source.
        # Break the link before changing attributes shared by all its names.
        linked = {p.stat().st_ino for p in slots.glob("-h*.o")}
        protected = next(p for p in products().values() if p.stat().st_ino in linked)
        shutil.copy2(protected, private)
        private.replace(protected)
        protected.chmod(stat.S_IREAD)
        try:
            saved = snapshot()
            batch, _ = compile(55, "slots", reserve="journal", step=1, history="repeat")
            if (saved != snapshot() or protected.stat().st_nlink != 1
                    or protected.stat().st_mode & stat.S_IWRITE):
                raise RuntimeError("slot fallback changed a protected work product")
        finally:
            protected.chmod(stat.S_IWRITE)
        if not batch or batch.get("retained_objects") != 0:
            raise RuntimeError("used a directory with an unverified ID")
        env["SKYFORGE_LINK_SLOTS"] = slot_id
        slotted(56, 2, "repeat")
    print("Verified session slot identity, reuse, reversion, restored EXE/ILK, failed links and cleanup")
    if list(root.glob("*.--*")) or marker.exists():
        raise RuntimeError("a digest input or reservation survived linking")
    # Cover both object preparation paths at the 259-character limit.
    # Start each run from the same source shape and execute every image.
    edge = directory_at(175)
    edge.mkdir()
    for number, mode in enumerate(("control", "overlap", "retain", "retain"), 77):
        stats, staged = compile(number, mode, reserve="digest", output=edge)
        if not staged or list(edge.glob("*.--*")) or (edge / ".sf-temporaries").exists():
            raise RuntimeError("failed to use or release the compact digest reservation")
        if mode == "retain" and not (stats and stats["retained_objects"]):
            raise RuntimeError("long paths disabled the retained input pool")
    # One additional UTF-16 code unit makes the longest retained path
    # exceed MAX_PATH including its terminator. Stay on the stock path.
    deep = directory_at(176)
    deep.mkdir()
    with hold_receipt(root, env, slots=True):
        for number, reserve in enumerate(("digest", "journal", "digest"), 81):
            _, staged = compile(number, "overlap", reserve=reserve, step=0, busy=True, output=deep)
            if staged or (deep / ".sf-temporaries").exists():
                raise RuntimeError("used long content names despite an oversized output path")
    print("Verified incremental checkpoint reversion, competing reservations and stock interchange")
    print(f"Verified {len(old)} objects against stock rustc, batch fallback, staging conflicts and warm tag changes")


def thin_input_test(root):
    """Use compact links and exercise both ThinLocal and explicit ThinLTO."""
    work = root / "thin-inputs"
    work.mkdir()
    src = work / "changed.rs"
    driver = DEST / "skyforge-rustc.exe"
    base = benchmark.environment(STABLE)
    terms = "+".join(f"m{i}::f()" for i in range(64))
    code = "".join(f"mod m{i} {{ #[inline(never)] pub fn f() -> u32 "
                   f"{{ std::hint::black_box({i}) }} }}" for i in range(64))
    for thin in (False, True):
        inc = work / ("thin" if thin else "local")
        flags = ["-Clto=thin", "-Cembed-bitcode=yes"] if thin else []
        for number, step in enumerate((None, 0, 1, 2, 0, None)):
            value = number if step != 2 else 1
            src.write_text(code + f"#[test] fn answer() {{ let x = {terms} + {value};"
                           'assert_eq!(x.to_string(), std::env::var("EXPECTED").unwrap()); }', encoding="utf-8")
            env = base.copy()
            if step is not None:
                env.update(SKYFORGE_GRAPH_WRITES="checkpoint", SKYFORGE_BATCH_CGU="overlap",
                           SKYFORGE_BORROW_BITCODE="1", SKYFORGE_VERIFY_BITCODE="1", SKYFORGE_TRACE="1")
            cmd = ["rustc" if step is None else driver, src, "--test", "-O", "-Ccodegen-units=32",
                   f"-Cincremental={inc}", *flags]
            result = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True)
            if result.returncode:
                raise RuntimeError(result.stderr[-1500:])
            if step is not None:
                part = measurement(result.stderr, "borrowed_bitcode")
                if (measurement(result.stderr, "checkpoint_step") != dict(checkpoint_step=step)
                        or not part or (part["borrowed_bitcode"] > 0) != bool(step)):
                    raise RuntimeError(f"invalid ThinLTO transfer at step {step}: {result.stderr[-1000:]}")
            subprocess.run([work / "changed.exe"], cwd=work,
                           env=dict(base, EXPECTED=str(sum(range(64)) + value)),
                           stdout=subprocess.PIPE, check=True)
    print("Verified compact links with guarded local and explicit ThinLTO bitcode and stock interchange")


def candidate_test(root):
    """Repeat names across module, block, trait and macro scopes, including import lints."""
    from scaling import TRAIT_FIELDS, check_candidates
    work = root / "candidates"
    work.mkdir()
    inc = work / "cache"
    src = work / "same.rs"
    driver = DEST / "skyforge-rustc.exe"
    base = benchmark.environment(STABLE)
    code = """
#![deny(unused_imports)]
pub struct Item(pub u32);
pub mod left {
    pub trait Read { fn value(&self) -> u32; }
    impl Read for crate::Item { fn value(&self) -> u32 { self.0 + OFFSET } }
}
mod bridge { pub use super::left::*; }
pub mod right {
    pub trait Read { fn value(&self) -> u32; }
    impl Read for crate::Item { fn value(&self) -> u32 { self.0 + 20 } }
}
macro_rules! twice { ($x:expr) => { $x.value() + $x.value() }; }
mod a {
    use super::bridge::*;
    pub fn run(x: &crate::Item) -> u32 { twice!(x) }
}
mod b {
    use super::right::Read as _;
    pub fn run(x: &crate::Item) -> u32 { x.value() + x.value() }
}
trait Increment {
    fn value(&self) -> u32 { 1 }
    fn sum(&self) -> u32 { self.value() + self.value() }
}
impl Increment for () {}
#[test]
fn actual() {
    let n = Item(1);
    let first = { use left::Read; twice!(n) };
    let second = { use right::Read; twice!(n) };
    let total = first + second + a::run(&n) + b::run(&n) + ().sum();
    assert_eq!(total.to_string(), std::env::var("EXPECTED").unwrap());
}
"""
    flags = [src, "--test", "--edition=2021", "-O", f"-Cincremental={inc}"]
    for i, mode in enumerate((None, "verify", "reuse", "index", "both", "verify", None)):
        offset = 1 + i
        src.write_text(code.replace("OFFSET", str(offset)), encoding="utf-8")
        env = dict(base, EXPECTED=str(4 * (1 + offset) + 4 * 21 + 2))
        if mode:
            env.update(SKYFORGE_TRAIT_CANDIDATES=mode, SKYFORGE_TRACE="1")
        result = subprocess.run([driver if mode else "rustc", *flags], cwd=work,
                                env=env, capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(result.stderr[-1800:])
        if mode:
            visits = measurement(result.stderr, *TRAIT_FIELDS)
            check_candidates([visits], 1, mode)
            if mode != "index" and not visits["trait_nonempty"]:
                raise RuntimeError(f"missing nonempty candidate hits: {visits}")
            if mode != "reuse" and not visits["trait_indexed"]:
                raise RuntimeError(f"missing prelude lookups: {visits}")
        subprocess.run([work / "same.exe"], cwd=work, env=env, check=True, stdout=subprocess.PIPE)
        if mode in ("reuse", "both"):
            # Omitting a used import or adding a same-name trait must
            # still report the same errors as the unmodified compiler.
            for edit, message in (("use super::left::Read;", "multiple applicable items"),
                                  ("", "no method named"), ("use std::io::Write;", "unused import")):
                extra = "use super::right::Read as _;" if edit else ""
                broken = code.replace("OFFSET", str(offset)).replace(
                    "use super::right::Read as _;", extra + edit)
                src.write_text(broken, encoding="utf-8")
                for compiler in ("rustc", driver):
                    failed = subprocess.run([compiler, *flags], cwd=work, env=env, capture_output=True, text=True)
                    if failed.returncode != 1 or message not in failed.stderr:
                        raise RuntimeError(f"missing {message} diagnostic: {failed.stderr[-1000:]}")
    print("Verified trait candidate order, scopes, glob imports, lints and failed resolution")


def development_test(root, *, bitcode, rotation=False):
    """Exercise the presets from a user's checkout with no project configuration."""
    import compare
    from check_session import session
    from scaling import GRAPH_READ_FIELDS, QUERY_VIEW_FIELDS, TABLE_FIELDS
    tree = root / "dev"
    (tree / "src").mkdir(parents=True)
    (tree / "Cargo.toml").write_text(
        '[package]\nname="trial"\nversion="0.1.0"\nedition="2021"\n[workspace]\n')
    launcher = DEST / "skyforge.exe"
    target = root / "out"
    env = dict(benchmark.environment(STABLE), CARGO_TARGET_DIR=str(target), SKYFORGE_PORT=str(compare.port()),
               SKYFORGE_IDLE_SECS="1", SKYFORGE_SESSION_TRACE="1", SKYFORGE_SESSION_IDLE="60",
               TMP=str(tree), TEMP=str(tree))
    reject = subprocess.run([launcher, "session", "test", "--frozen"], cwd=tree,
                            env=dict(env, SKYFORGE_DEVELOPMENT="invalid"), capture_output=True,
                            stdin=subprocess.DEVNULL, text=True)
    reason = "must be retained or slots" if bitcode else "--bitcode"
    if reject.returncode != 1 or reason not in reject.stderr or target.exists():
        raise RuntimeError(f"invalid development preset accepted: {reject.stderr[-500:]}")
    if not bitcode:
        return

    (tree / "build.rs").write_text('fn main() { println!("cargo:rerun-if-changed=build.rs"); }')
    (tree / "src/bin").mkdir()
    (tree / "src/bin/helper.rs").write_text('fn main() { println!("helper"); }')
    (tree / "tests").mkdir()
    (tree / "tests/cli.rs").write_text("""
#[test] fn launches() {
    let cmd = std::process::Command::new(env!("CARGO_BIN_EXE_helper")).output().unwrap();
    assert!(cmd.status.success());
    assert_eq!(cmd.stdout, b"helper\\n");
}
""", encoding="ascii")

    def write(value):
        code = "\n".join(
            f"mod m{i} {{ #[inline(never)] pub fn f()->i32 {{ std::hint::black_box({i or value}) }} }}"
            for i in range(64))
        terms = "+".join(f"m{i}::f()" for i in range(64))
        (tree / "src/lib.rs").write_text("#![cfg(test)]\n" + code + """
#[test] fn current() {
    let actual = TERMS;
    assert_eq!(actual.to_string(), std::fs::read_to_string("expected").unwrap());
    assert!(option_env!("RUSTC_BOOTSTRAP").is_none());
    assert_eq!(std::path::Path::new(env!("CARGO_MANIFEST_DIR")), std::env::current_dir().unwrap());
}
""".replace("TERMS", terms), encoding="ascii")
        (tree / "expected").write_text(str(value + sum(range(64))), encoding="ascii")

    write(7)
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=tree, env=env, check=True)
    for i, preset in enumerate(("retained", "slots")):
        write(9 + i)
        child = dict(env, SKYFORGE_DEVELOPMENT=preset)
        with session(launcher, child, tree, "--lib") as (request, _):
            request(f"development links \\({preset}\\)", "test current ... ok")
            for value in (21, 9 + i):
                write(value)
                output = request("graph_hit=1", "test current ... ok")
                batch = object_counters(output)
                direct = measurement(output, "borrowed_bitcode")
                if not (batch and batch.get("retained_objects") and direct and direct["borrowed_bitcode"]):
                    raise RuntimeError(f"inactive development preset: {output[-1400:]}")
                if bool(input_history(output)) != (preset == "slots"):
                    raise RuntimeError("unexpected linker history in development preset")
        if list(tree.glob("skyforge-objects-*")) or list(tree.glob("skyforge-link-*.tmp")):
            raise RuntimeError("launcher did not remove temporary object names")
    dev = target / "skyforge-dev"
    if not list(dev.rglob("trial-*.ilk")):
        raise RuntimeError("expected private development link database")
    quiet = child.copy()
    del quiet["SKYFORGE_SESSION_TRACE"]
    with session(launcher, quiet, tree, "--test", "cli") as (request, _):
        if "skyforge: measurements " in request("test launches ... ok"):
            raise RuntimeError("profiling without opting in")
    dbs = list(dev.rglob("*.ilk"))
    if (not any(p.name.startswith("cli-") for p in dbs)
            or any(not p.name.startswith(("trial-", "cli-")) for p in dbs)):
        raise RuntimeError(f"unexpected incremental link for a build script or helper: {dbs}")
    with session(launcher, env, tree, "--lib") as (request, _):
        if "development links" in request("test current ... ok"):
            raise RuntimeError("development settings leaked into a normal session")
    test_image = "*/release/build/trial/*/out/trial-*.exe"
    if not list(target.glob(f"skyforge-session*/{test_image}")):
        raise RuntimeError("ordinary session reused the development directory")
    # Even a configured root with the same leaf must keep the two sets of
    # outputs apart when the optional runtime cannot track linker flags.
    (tree / ".cargo").mkdir()
    (tree / ".cargo/config.toml").write_text('[build]\ntarget-dir = "skyforge-dev"\n')
    plain = dict(env, SKYFORGE_TEST_RUNTIME="0")
    plain.pop("CARGO_TARGET_DIR")
    configured = tree / "skyforge-dev/skyforge-session"
    with session(launcher, dict(plain, SKYFORGE_DEVELOPMENT="retained"), tree, "--lib") as (request, _):
        request("test current ... ok")
    with session(launcher, plain, tree, "--lib") as (request, _):
        request("test current ... ok")
    regular, = configured.glob(test_image)
    development, = configured.parent.glob(f"skyforge-dev/{test_image}")
    if (regular.samefile(development) or regular.with_suffix(".ilk").exists()
            or not development.with_suffix(".ilk").is_file()):
        raise RuntimeError("configured target mixed ordinary and development outputs")
    # Restart the launcher on every edit. Only an intact retained
    # checkpoint with the same owner policy can survive a restart.
    for i, step in enumerate((0, 1, 2, 3, 4, 5, 0, 0, 0, 0, 0)):
        write(51 + i)
        flags = dict(plain, SKYFORGE_DEVELOPMENT="slots" if i >= 9 else "retained")
        if rotation:
            # This fixture also fits the small persistent worker. Exercise
            # the one-shot path used by projects with procedural macros.
            flags["SKYFORGE_RUSTC_WORKERS"] = "0"
            if i >= 9:
                # A journal session must clear an inherited rotation request.
                flags["SKYFORGE_RECYCLE_INPUTS"] = "1"
        if i != 7:
            flags["SKYFORGE_RESUME_CHECKPOINT"] = "1"
        with session(launcher, flags, tree, "--lib") as (request, _):
            result = request("test current ... ok")
            if measurement(result, "checkpoint_step") != {"checkpoint_step": step}:
                raise RuntimeError(f"unexpected checkpoint at launch {i}: {result[-1600:]}")
            recycled = measurement(result, *TABLE_FIELDS["recycle_inputs"])
            if rotation:
                graph = measurement(result, *GRAPH_READ_FIELDS)
                query = measurement(result, *QUERY_VIEW_FIELDS)
                libs = measurement(result, *TABLE_FIELDS["sysroot_view"])
                if not (graph and graph["graph_read_only"] and query and query["query_view_read"]
                        and libs and libs["sysroot_read"]):
                    raise RuntimeError(f"missing development inputs at launch {i}: {result[-2000:]}")
            if rotation and i < 9:
                if not recycled or recycled["recycle_discard"]:
                    raise RuntimeError(f"missing checkpoint rotation at launch {i}: {result[-2000:]}")
                if i in (7, 8) and not (recycled["recycled_objects"] and recycled["recycled_bitcode"]):
                    raise RuntimeError(f"no input rotation on a complete save at launch {i}: {recycled}")
            elif recycled is not None:
                raise RuntimeError(f"unexpected rotation for launch {i}")
    print("Verified both development presets, cleanup, source reversion and ordinary target isolation")


def expansion_test(root):
    """Check empty and nested expansions while alternating with stock rustc."""
    from scaling import EXPANSION_FIELDS, check_expansion
    work = root / "expansion"
    work.mkdir()
    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1")
    driver = DEST / "skyforge-rustc.exe"
    (work / "glue.rs").write_text("""
extern crate proc_macro;
use proc_macro::{Delimiter, Group, Punct, Spacing, TokenStream, TokenTree};

#[proc_macro]
pub fn shift(arg: TokenStream) -> TokenStream {
    let mut left: TokenStream = "1".parse().unwrap();
    left.extend([TokenTree::Punct(Punct::new('<', Spacing::Joint))]);
    let shift: TokenStream =
        [TokenStream::new(), left, "<".parse().unwrap(), arg].into_iter().collect();
    let mut result = TokenStream::from(TokenTree::Group(Group::new(Delimiter::Parenthesis, shift)));
    let shared = result.clone();
    result.extend([TokenStream::new(), "+".parse().unwrap(), shared]);
    result
}

#[proc_macro]
pub fn generate(_: TokenStream) -> TokenStream {
    let value = std::fs::read_to_string("value.in").unwrap();
    format!("pub fn r#type() -> i32 {{ ({value}) }}").parse().unwrap()
}
""", encoding="ascii")
    subprocess.run(["rustc", "glue.rs", "--edition=2021", "--crate-type=proc-macro"], cwd=work,
                   env=env, check=True)
    (work / "example.rs").write_text("""
use glue::{generate, shift};
macro_rules! nothing { () => {} }
macro_rules! item { ($n:ident) => {
    #[derive(Debug, PartialEq, Clone)]
    struct $n { n: i32, #[cfg(any())] stripped: u32 }
    impl $n { fn read(&self) -> i32 { self.n } }
} }
macro_rules! receive { () => { Value { n: r#type() } } }
macro_rules! nested { () => { receive!().read() } }
macro_rules! statement { ($v:expr) => { $v.push(nested!()) } }
macro_rules! statements { ($v:expr) => { nothing!(); statement!($v); } }
macro_rules! pattern { () => { Some(2) } }
item!(Value);
generate!();
#[test]
fn check() {
    let mut out = Vec::new();
    nothing!();
    statements!(out);
    let expected: i32 = std::env::var("EXPECTED").unwrap().parse().unwrap();
    assert_eq!(out, vec![expected]);
    assert_eq!(receive!(), receive!().clone());
    assert_eq!(shift!((1 + 2)), 16);
    let arr = [#[cfg(any())] 0, nested!(), -2];
    assert_eq!(arr, [expected, -2]);
    if let pattern!() = Some(2) {} else { panic!() }
}
""", encoding="ascii")
    flags = ["example.rs", "--edition=2021", "--test", "--extern", "glue=glue.dll", "-Cincremental=inc"]
    for i, mode in enumerate((None, "verify", "leaves", "tokens", "both", "both", "verify", None)):
        value = -14 if i == 6 else -10 - i
        # Keep the invocation text fixed. The procedural macro must still
        # execute on every build, including after a failed expansion.
        broken = i == 5
        (work / "value.in").write_text('"wrong"' if broken else str(value), encoding="ascii")
        child = dict(env, EXPECTED=str(value))
        if mode:
            child["SKYFORGE_EXPANSION"] = mode
        result = subprocess.run([driver if mode else "rustc", *flags], cwd=work, env=child,
                                capture_output=True, text=True)
        if broken:
            if result.returncode != 1 or "mismatched types" not in result.stderr:
                raise RuntimeError(f"missing expansion diagnostic: {result.stderr[-1000:]}")
            continue
        if result.returncode:
            raise RuntimeError(result.stderr[-1600:])
        if mode:
            row = measurement(result.stderr, *EXPANSION_FIELDS)
            check_expansion([row], 1, mode)
            if (not 0 < row["expansion_leaves"] < row["expansion_walks"]
                    or mode != "leaves" and not row["token_streams"]):
                raise RuntimeError(f"missing expansion coverage: {row}")
        subprocess.run([work / "example.exe"], cwd=work, env=child, check=True)
    print("Verified nested expansion, procedural inputs, joined punctuation, diagnostics and reversion")


def parser_test(root, *, lazy=False):
    """Compare token capture and diagnostics for syntax loaded during expansion."""
    import json
    from scaling import LAZY_FIELDS, LAZY_MODES, PARSER_FIELDS, check_lazy, check_parser
    work = root / "cursor"
    work.mkdir()
    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1")
    driver = DEST / "skyforge-rustc.exe"
    flags = ["top.rs", "--edition=2021", "--test", "-Cincremental=inc"]
    (work / "top.rs").write_text("mod loaded;\n", encoding="ascii")
    module = """
macro_rules! relay { ($e:expr) => { $e } }
macro_rules! bind { ($v:stmt) => { $v } }
macro_rules! make { () => { #[cfg_attr(all(), derive(Debug, PartialEq))] struct Wrap(i32); } }
make!();
#[test]
fn parse() {
    #[cfg_attr(all(), allow(unused_variables))]
    let typed: Vec<Vec<u8>>=vec![vec![1]];
    assert_eq!(typed[0], [1]);
    #[allow(unused_mut)]
    let mut x: i32 = relay!(VALUE + 1);
    fn f(i: i32) -> i32 { i + 1 }
    let mut results = Vec::new();
    results.push({ let local = f(x); local });
    bind!(let y = x);
    assert_eq!(results, [f(y)]);
    assert_eq!(Wrap(y), Wrap(std::env::var("EXPECTED").unwrap().parse().unwrap()));
    assert_eq!(relay!({ #[allow(unused_parens)] let z = (x); z }), y);
}
"""
    modes = [None, "verify", "cursor", "cursor", "verify", None, "cursor"]
    if lazy:
        modes += ["lazy-verify", "lazy", "lazy", None, "lazy-verify"]
    for i, mode in enumerate(modes):
        broken = i in (3, 8)
        (work / "loaded.rs").write_text(module.replace("VALUE", "let =" if broken else str(i)), encoding="ascii")
        child = dict(env, EXPECTED=str(i + 1))
        if mode:
            child["SKYFORGE_PARSER"] = mode
        result = subprocess.run([driver if mode else "rustc", *flags], cwd=work, env=child,
                                capture_output=True, text=True)
        if broken:
            if result.returncode != 1 or "error" not in result.stderr or "panicked" in result.stderr:
                raise RuntimeError(f"missing parser diagnostic: {result.stderr[-1200:]}")
            continue
        if result.returncode:
            raise RuntimeError(result.stderr[-1400:])
        if mode:
            row = measurement(result.stderr, *PARSER_FIELDS)
            check_parser([row], 1, mode)
            if mode in LAZY_MODES:
                snapshots = measurement(result.stderr, *LAZY_FIELDS)
                check_lazy([snapshots], 1, mode)
                if not snapshots["lazy_replayed"] or snapshots["lazy_attempted"] == snapshots["lazy_replayed"]:
                    raise RuntimeError(f"expected replayed and discarded cursors: {snapshots}")
            if (not row["parser_statements"] or not row["parser_expressions"]
                    or row["cursor_avoided"] + row["cursor_verified"]
                    <= row["parser_statements"] + row["parser_expressions"]):
                raise RuntimeError(f"missing parser coverage: {row}")
        subprocess.run([work / "top.exe"], cwd=work, env=child, check=True)
    invalid = module.replace("VALUE", "2").replace(
        "relay!({ #[allow(unused_parens)] let z = (x); z })", "relay!(#[allow(unused_parens)] { (x) })")
    (work / "loaded.rs").write_text(invalid, encoding="ascii")
    for mode in (None, "verify", "cursor", *(LAZY_MODES if lazy else ())):
        child = dict(env, SKYFORGE_PARSER=mode or "")
        result = subprocess.run([driver if mode else "rustc", *flags, "--error-format=json"], cwd=work, env=child,
                                capture_output=True, text=True)
        records = [json.loads(line) for line in result.stderr.splitlines() if line.startswith("{")]
        errors = [d["rendered"] for d in records if d.get("level") == "error" and d.get("code")]
        if result.returncode != 1 or not any("E0658" in error for error in errors):
            raise RuntimeError(f"expected attribute diagnostic: {result.stderr[-1000:]}")
        if mode is None:
            expected = errors
        elif expected != errors:
            raise RuntimeError("changed parser diagnostics for unstable attribute")
    print("Verified nested statements, expression captures, attributes and parser diagnostics")


def owner_test(root):
    """Interleave stock and optimized hashing in one incremental lineage."""
    from scaling import OWNER_FIELDS, check_owners
    work = root / "fingerprints"
    work.mkdir()
    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1")
    driver = DEST / "skyforge-rustc.exe"
    flags = ["owners.rs", "--test", "--edition=2021", "-Cincremental=cache"]
    code = """#![allow(dead_code)]
macro_rules! make { ($x:expr) => { Entry($x * 2) } }
mod inner {
    #[derive(Debug, Clone, Eq, PartialEq)]
    pub struct Entry(pub i32);
    pub trait Value { fn get(&self) -> i32; }
    impl Value for Entry {
        fn get(&self) -> i32 {
            fn local(x: i32) -> i32 { x + 3 }
            local(self.0)
        }
    }
    #[doc = env!("DOC")]
    pub async fn read(x: Entry) -> i32 { async { x.get() }.await }
    #[test]
    fn embedded() {
        let entry = make!(include!("generated.in"));
        let value = (|| entry.get())();
        let out = format!("{}:{}:{}:{}", file!(), line!(), value, env!("DOC"));
        assert_eq!(out, std::env::var("ORACLE").unwrap());
    }
}
"""
    for i, (mode, value) in enumerate(((None, 3), ("verify", 4), ("reuse", 7), ("reuse", None),
                                       ("verify", 3), ("reuse", 4), (None, 7))):
        src = "\n" * (i % 4) + code
        line = next(n for n, s in enumerate(src.splitlines(), 1) if "line!()" in s)
        (work / "owners.rs").write_text(src, encoding="ascii")
        (work / "generated.in").write_text(str(value) if value else '"wrong"', encoding="ascii")
        child = dict(env, DOC=f"build {i}")
        if mode:
            child["SKYFORGE_OWNER_HASH"] = mode
        result = subprocess.run([driver if mode else "rustc", *flags], cwd=work,
                                env=child, capture_output=True, text=True)
        if value is None:
            if result.returncode != 1 or "cannot multiply" not in result.stderr:
                raise RuntimeError(f"unexpected diagnostic: {result.stderr[-1200:]}")
            continue
        if result.returncode:
            raise RuntimeError(result.stderr[-1800:])
        if mode:
            visits = measurement(result.stderr, *OWNER_FIELDS)
            check_owners([visits], 1, mode)
            if not visits["spans_direct"] or not visits["spans_fallback"]:
                raise RuntimeError(f"missing span coverage: {visits}")
        child["ORACLE"] = f'owners.rs:{line}:{value * 2 + 3}:{child["DOC"]}'
        subprocess.run([work / "owners.exe"], cwd=work, env=child, check=True, stdout=subprocess.PIPE)
    print("Verified HIR hashes across line shifts, macro expansion, attributes, errors and stock rustc")


def lowering_test(root):
    """Exercise owner dependencies, new definitions and error recovery."""
    driver = DEST / "skyforge-rustc.exe"
    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1")
    flags = ["owners.rs", "--test", "--edition=2021", "-O", "--out-dir", root]
    # Generate independent modules with nested owners, lifetimes, return-
    # position impl Trait, async bodies, closures and derived impls.
    (root / "owners.rs").write_text("""
#![allow(dead_code)]
macro_rules! sample {
    ($module:ident, $id:expr) => {
        mod $module {
            #[derive(Clone, PartialEq, Debug)]
            pub struct Cell<'a, const N: usize>(pub &'a [i32; N]);
            pub trait HasValues {
                fn values(&self) -> impl Iterator<Item = i32> + '_;
            }
            impl<const N: usize> HasValues for Cell<'_, N> {
                fn values(&self) -> impl Iterator<Item = i32> + '_ {
                    self.0.iter().copied().map(|n| n + $id)
                }
            }
            pub async fn later(a: &Cell<'_, 2>) -> i32 {
                async { a.values().sum() }.await
            }
            #[test] fn check() {
                fn nested(x: i32) -> i32 { x + 1 }
                let a = Cell(&[nested(0), include!("value.in")]);
                assert_eq!(a, a.clone());
                let expect = std::env::var("ORACLE").unwrap().parse::<i32>().unwrap();
                assert_eq!(a.values().sum::<i32>(), 1 + expect + 2 * $id);
            }
        }
    };
}
""" + "".join(f"sample!(x{i}, {i});\n" for i in range(40)), encoding="ascii")
    for index, value in enumerate(("7", "11", '"wrong"', "42")):
        (root / "value.in").write_text(value, encoding="ascii")
        for mode in ("stock", "parallel", "compact"):
            compiler = "rustc" if mode == "stock" else driver
            child = dict(env, ORACLE=value)
            if mode == "parallel":
                child.update(SKYFORGE_FRONTEND_JOBS="4", SKYFORGE_PREFETCH_HIR="1")
            if mode == "compact":
                child.update(SKYFORGE_COMPACT_RESOLVER="1")
            args = [compiler, *flags, "-C", f"incremental={root / mode}"]
            result = subprocess.run(args, cwd=root, env=child, capture_output=True, text=True)
            slots = measurement(result.stderr, "detached_slots", "indexed_slots")
            if mode == "compact":
                if not slots or not 40 < slots["detached_slots"] < slots["indexed_slots"]:
                    raise RuntimeError(f"missing detached resolver slots: {slots}\n{result.stderr[-1200:]}")
            elif slots is not None:
                raise RuntimeError(f"unexpected resolver compaction: {mode}")
            if index == 2:
                if result.returncode != 1 or "mismatched types" not in result.stderr:
                    raise RuntimeError(f"unexpected {mode} diagnostic: {result.stderr[-800:]}")
                continue
            if result.returncode:
                raise RuntimeError(result.stderr[-2400:])
            if mode == "parallel":
                stats = measurement(result.stderr, "hir_prefetched", "index_us", "prefetch_us")
                if not stats or stats["hir_prefetched"] < 300:
                    raise RuntimeError(f"missing parallel lowering evidence: {stats}")
            tests = subprocess.run([root / "owners.exe"], cwd=root, env=child, capture_output=True,
                                   text=True, check=True)
            if "40 passed" not in tests.stdout:
                raise RuntimeError(tests.stdout)
    print("Verified parallel and compact lowering on macro output, traits, generics, nested owners and errors")


def partition_test(root):
    """Keep the CGU cap while isolating one concrete function and its inline helpers."""
    driver = DEST / "skyforge-rustc.exe"
    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1")
    inc = root / "partition-cache"
    src = root / "partition.rs"
    count = 88
    suffix = "-23456789abcdef01"

    def compile(first, second=1, *, mode="one", limit=8, remove=False, fail=False,
                edge=None, double=False, staged=False):
        values = [first, second, *range(2, count)]
        code = "#![feature(linkage)]\n" if edge == "internal" else ""
        code += """
#[inline(always)] fn passthrough<T: Copy + std::ops::Add<Output=T>>(x: T) -> T {
    std::hint::black_box(OPERAND)
}
#[inline(never)] fn shared(x: u32) -> u32 { x + 1 }
""".replace("OPERAND", "x + x" if double else "x")
        terms = []
        for i, value in enumerate(values):
            if remove and i == 0:
                terms.append(str(first + 1))
                continue
            before = args = body = actual = ""
            if i == 0:
                if edge == "internal":
                    before = '#[linkage = "internal"] #[inline(never)] fn local() -> u32 { std::hint::black_box(0) }'
                    body = "let offset = local();"
                if edge == "assembly":
                    body = 'unsafe { std::arch::asm!("nop") }'
                if edge == "abi":
                    args, actual = "offset: u32", "std::hint::black_box(0u32)"
            extra = " + offset" if i == 0 and edge in ("abi", "internal") else ""
            attr = "always" if i == 0 and edge == "inline" else "never"
            code += f"""
mod m{i} {{
    {before}
    #[inline({attr})] pub fn f({args}) -> u32 {{
        {body}
        let f = std::hint::black_box(super::passthrough::<u32> as fn(u32) -> u32);
        super::shared(f(0x{value:04x}u32)){extra}
    }}
}}
"""
            terms.append(f"m{i}::f({actual})")
        code += '#[test] fn result() { let sum = ' + '+'.join(terms) + ';'
        code += 'assert_eq!(std::env::var("ORACLE").unwrap(), sum.to_string()); }'
        if fail:
            code += 'const WRONG: u32 = "broken";'
        src.write_bytes(code.encode())
        expected = (2 if double else 1) * sum(values) + count
        child = dict(env, SKYFORGE_CGU_ISOLATION=mode, ORACLE=str(expected))
        if edge == "internal":
            child["RUSTC_BOOTSTRAP"] = "partition"  # Test the unstable linkage attribute.
        if staged:
            child.update(SKYFORGE_OBJECT_STAGE="tag", SKYFORGE_MSVC_INCREMENTAL="force")
        compiler = "rustc" if mode == "stock" else driver
        cmd = [compiler, src, "--crate-name", "partition", "--test", "--edition=2021",
               "-O", "--out-dir", root, "-C", f"extra-filename={suffix}",
               "-C", f"incremental={inc}", "-C", f"codegen-units={limit}"]
        result = subprocess.run(cmd, env=child, cwd=root, capture_output=True, text=True)
        if fail:
            if result.returncode != 1 or "mismatched types" not in result.stderr:
                raise RuntimeError(result.stderr[-1500:])
            return
        if result.returncode:
            raise RuntimeError(result.stderr[-2400:])
        if staged and "stage_reserved=1" not in result.stderr:
            raise RuntimeError("expected a staged incremental link")
        subprocess.run([root / f"partition{suffix}.exe"], cwd=root, env=child,
                       check=True, stdout=subprocess.PIPE)
        directory, = (p for p in inc.glob("*/s-*") if p.is_dir() and not p.name.endswith("-working"))
        files = list(directory.glob("*.o"))
        stats = measurement(result.stderr, "isolated_cgu", "retained_cgu", "inline_copies")
        if len(files) != limit or len(list(directory.glob("sfi1*.o"))) != int(bool(stats)):
            raise RuntimeError(f"unexpected partition: {len(files)} objects, {stats}")
        return stats

    compile(1, mode="stock")
    compile(2, mode="control")
    initial = compile(3)
    if not initial or initial["retained_cgu"] or not initial["inline_copies"]:
        raise RuntimeError(f"expected a new function unit with inline helpers: {initial}")
    previous = root / "kept"
    previous.mkdir()
    for path in inc.glob("*/s-*/*.o"):
        os.link(path, previous / path.name)
    compile(4, fail=True)
    stats = compile(4)
    if not stats or not stats["retained_cgu"]:
        raise RuntimeError(f"lost a prior placement: {stats}")
    kept = [p.name for p in inc.glob("*/s-*/*.o")
            if (previous / p.name).exists() and p.samefile(previous / p.name)]
    if not kept or any(name.startswith("sfi1") for name in kept):
        raise RuntimeError(f"unexpected native reuse on edited root: {kept}")
    stats = compile(4, 8)
    if not stats or not stats["retained_cgu"]:
        raise RuntimeError("lost placement editing a different function")
    if compile(5, 8, remove=True):
        raise RuntimeError("retained a removed function")
    compile(6, mode="control")
    if compile(7, 9):
        raise RuntimeError("expected ambiguous edits to retain stock placement")
    compile(8, mode="stock")
    if not compile(9):
        raise RuntimeError("expected an isolated root before switching to stock")
    compile(9, mode="stock")
    if not compile(10):
        raise RuntimeError("expected an isolated root before switching to control")
    compile(10, mode="control")
    if not compile(11) or not compile(11, edge="abi") or not compile(11, edge="abi", double=True):
        raise RuntimeError("lost placement during ABI or inline helper change")
    if compile(12, 9, edge="inline"):
        raise RuntimeError("retained a function that became an inline copy")
    compile(12, mode="control")
    for edge in ("internal", "assembly"):
        compile(13, mode="control", edge=edge)
        if compile(14, edge=edge):
            raise RuntimeError(f"isolated a function across {edge}")
    compile(15, mode="control", staged=True)
    if not compile(16, staged=True) or not compile(17, staged=True):
        raise RuntimeError("lost placement with staged object files")
    compile(17, mode="stock")
    compile(15, limit=1)
    if compile(16, limit=1):
        raise RuntimeError("unexpected isolation with a single unit")
    print("Verified full partitions, shared inline copies, failed edits, removal and stock interchange")


def group_test(root):
    """Require a complete old grouping and validate every newly compiled answer."""
    driver = DEST / "skyforge-rustc.exe"
    base = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1")
    src = root / "groups.rs"
    inc = root / "layout"
    count = 92

    def compile(value, *, second=1, heavy=False, renamed=False, mode="keep", reused=False, fail=False,
                helper=None, extra=0, delta=(0, 0, 0), drop_first=False, direct=0, colocated=0,
                shared=0, published=0, bad_link=False, anchors=None, stage="group", missing_lib=False,
                step=None, retain=None):
        names = [f"m{i}" for i in range(count + extra)]
        if drop_first:
            names.pop(0)
        if renamed:
            names[0] = "changed"
        steps = 72 if heavy else 0
        callers = {None: 0, "inside": 1, "across": 2, "abi": 2}[helper]
        code = "#[inline(always)] fn copy<T>(x: T) -> T { std::hint::black_box(x) }\n"
        for i, name in enumerate(names):
            code += f"mod {name} {{"
            if i == 0 and helper:
                arg = "n: u32" if helper == "abi" else ""
                expr = "n" if helper == "abi" else "3u32"
                code += f"#[inline(never)] pub fn helper({arg}) -> u32 {{ super::copy({expr}) }}"
            code += "#[inline(never)] pub fn f() -> u32 {"
            code += "let copy = std::hint::black_box(super::copy::<u32> as fn(u32) -> u32);"
            literal = value if i == 0 else second if i == 1 else i
            code += f"let x = copy(0x{literal:04x}u32);"
            if i < direct:
                code += f"let x = x + super::{names[-1]}::f();"
            if i < callers:
                arg = "std::hint::black_box(5u32)" if helper == "abi" else ""
                code += f"let x = x + super::m0::helper({arg});"
            if not i:
                code += "let x = x + super::copy(1);" * steps
            code += "x }}\n"
        tested = names[:-1] if direct else names
        code += "#[test] fn actual() { let result = " + "+".join(name + "::f()" for name in tested)
        code += '; assert_eq!(result.to_string(), std::env::var("VALUE").unwrap()); }'
        if fail:
            code += 'const BROKEN: u32 = "rejected";'
        if missing_lib:
            code += '#[link(name="missing_skyforge_8172")] extern "C" {}'
        src.write_bytes(code.encode())
        expected = value + second - 1 + sum(range(len(tested))) + steps + callers * (5 if helper == "abi" else 3)
        expected += direct * (len(names) - 1)
        env = dict(base, SKYFORGE_CGU_GROUPS=mode, VALUE=str(expected))
        units = 32 if stage == "journal" else 8
        if step is not None:
            env.update(SKYFORGE_GRAPH_WRITES="checkpoint",
                       SKYFORGE_BATCH_CGU=retain or "overlap")
        cmd = ["rustc" if mode == "stock" else driver, src, "--test", "--edition=2021", "-O",
               "-C", f"codegen-units={units}", "-C", f"incremental={inc}", "--out-dir", root]
        suffix = ""
        if anchors is not None:
            suffix = "-fedcba9876543210"
            env.update(SKYFORGE_OBJECT_STAGE=stage, SKYFORGE_MSVC_INCREMENTAL="force")
            cmd.extend(["-C", f"extra-filename={suffix}"])
        if bad_link:
            cmd.extend(["-C", f"linker={root / 'missing-linker.exe'}"])
        result = subprocess.run(cmd, env=env, cwd=root, capture_output=True, text=True)
        if bad_link:
            if result.returncode == 0 or "missing-linker.exe" not in result.stderr:
                raise RuntimeError(result.stderr[-1800:])
            return
        if missing_lib:
            if (result.returncode == 0 or "missing_skyforge_8172" not in result.stderr
                    or "stage_reserved=1" not in result.stderr or "anchors=" not in result.stderr):
                raise RuntimeError(result.stderr[-1800:])
            return
        if fail:
            if result.returncode != 1 or "mismatched types" not in result.stderr:
                raise RuntimeError(result.stderr[-1800:])
            return
        if result.returncode:
            raise RuntimeError(result.stderr[-1800:])
        subprocess.run([root / f"groups{suffix}.exe"], cwd=root, env=env, check=True, stdout=subprocess.PIPE)
        if step is not None:
            history = input_history(result.stderr)
            kept = 0
            if retain:
                batch = object_counters(result.stderr)
                if not batch or batch.get("retained_objects", 0) < 8:
                    raise RuntimeError(f"missing retained journal inputs at {value}: {batch}")
                if retain == "retain":
                    kept = batch["retained_objects"]
            if (not history or history["compared"] + kept < units
                    or measurement(result.stderr, "checkpoint_step") != dict(checkpoint_step=step)):
                raise RuntimeError(f"missing group history at {value}: {result.stderr[-1200:]}")
        if anchors is not None:
            observed = measurement(result.stderr, "anchors", "planned")
            if observed != (dict(anchors=anchors, planned=anchors) if anchors >= 0 else None):
                raise RuntimeError(f"unexpected link input renames at {value}: {observed}")
        folder, = (p for p in inc.glob("*/s-*") if p.is_dir() and not p.name.endswith("-working"))
        objects = {p.name: hashlib.sha256(p.read_bytes()).digest() for p in folder.glob("*.o")}
        named = mode in ("adapt", "focus", "caller", "feedback", "pool")
        path = folder / ("skyforge-groups-v2.bin" if named else "skyforge-groups-v1.bin")
        metrics = group_counters(result.stderr)
        if len(objects) != units:
            raise RuntimeError("changed the requested partition size")
        if mode == "stock":
            if metrics or list(folder.glob("skyforge-groups-*.bin")):
                raise RuntimeError("found grouping metadata on a stock build")
        else:
            check_layouts([metrics], 1, mode)
            if mode == "feedback":
                costs = (folder / "skyforge-lto-v1.bin").read_bytes()
                if costs != struct.pack("<II", metrics["lto_optimize"], metrics["lto_copy"]):
                    raise RuntimeError("saved LLVM decision counts differ from the backend trace")
            if (not metrics or metrics["group_inputs"] < len(names) or metrics["group_count"] != units
                    or metrics["plan_reused"] != int(reused) or (not step and path.stat().st_size != metrics["plan_bytes"])
                    or metrics.get("layout_shared", 0) != shared
                    or metrics.get("layout_published", 0) != published
                    or metrics.get("colocated_inputs", 0) != colocated
                    or (named and tuple(metrics[k] for k in ("added_inputs", "removed_inputs", "focused_module")) != delta)):
                raise RuntimeError(f"unexpected grouping counters for value={value}: {metrics}")
        return objects, path

    stock, _ = compile(1, mode="stock")
    recorded, path = compile(1, mode="record")
    if recorded != stock:
        raise RuntimeError("recording changed native objects")
    heavy, _ = compile(2, heavy=True, mode="record")
    if heavy.keys() == stock.keys():
        raise RuntimeError("fixture did not disturb rustc's normal grouping")
    held, path = compile(3, reused=True)
    if held.keys() != heavy.keys():
        raise RuntimeError("regrouped the modules despite identical inputs")
    data = path.read_bytes()
    compile(4, fail=True)
    if not path.is_file() or path.read_bytes() != data:
        raise RuntimeError("failed build modified the published layout")
    compile(4, heavy=True, reused=True)
    _, path = compile(5, renamed=True)
    _, path = compile(6)
    # Swap two intact member IDs between groups. This remains a permutation
    # but would no longer produce the previously published group names.
    data = path.read_bytes()
    offsets = []
    at = 12
    for _ in range(8):
        length = int.from_bytes(data[at:at+2], "little")
        offsets.append((length, at + 2))
        at += 2 + 2 * length
    size, first = max(offsets)
    if at != len(data) or size <= 1:
        raise RuntimeError("fixture requires a non-singleton group")
    # Swapping two singleton groups would only reorder the same valid partition.
    second = next(start for _, start in offsets if start != first)
    swapped = bytearray(data)
    swapped[first:first+2], swapped[second:second+2] = data[second:second+2], data[first:first+2]
    duplicate = data[:second] + data[first:first+2] + data[second+2:]
    for i, invalid in enumerate((data[:-1], data + b"!", b"?" + data[1:], data[:10] + b"\x01\0" + data[12:],
                                 data[:12] + b"\0\0" + data[14:], data[:14] + b"\xff\xff" + data[16:],
                                 duplicate, swapped)):
        path.write_bytes(invalid)
        objects, path = compile(7 + i)
        if objects.keys() != stock.keys():
            raise RuntimeError("invalid layout disturbed the ordinary partition")
    for helper in ("inside", "across", "abi", None):
        objects, _ = compile(21, helper=helper, reused=True)
        if objects.keys() != stock.keys():
            raise RuntimeError("helper extraction disturbed a retained grouping")
    simple, _ = compile(22, mode="adapt")
    if simple.keys() != stock.keys():
        raise RuntimeError("missing name map disturbed the ordinary partition")
    inserted, _ = compile(23, mode="adapt", extra=1, reused=True, delta=(1, 0, 0))
    if len(inserted.keys() & simple.keys()) != 7:
        raise RuntimeError("one addition should only touch one group")
    restored, _ = compile(24, mode="adapt", reused=True, delta=(0, 1, 0))
    if restored.keys() != simple.keys():
        raise RuntimeError("removing the extra module changed the remaining layout")
    compile(25, mode="adapt", renamed=True, reused=True, delta=(1, 1, 0))
    compile(26, mode="adapt", extra=4, reused=True, delta=(5, 1, 0))
    compile(27, mode="adapt", extra=21)
    _, path = compile(28, mode="adapt")
    data = path.read_bytes()
    for i, invalid in enumerate((data[:12] + data[37:62] + data[37:], data[:12] + b"!" + data[13:],
                                 data[:12] + b"0" * 25 + data[37:], data[:-1], data + b"!")):
        path.write_bytes(invalid)
        _, path = compile(29 + i, mode="adapt")
    focused, _ = compile(34, mode="focus", reused=True, delta=(0, 0, 1))
    if len(focused.keys() & simple.keys()) != 6:
        raise RuntimeError("focusing a module should change two groups")
    for i, opts in enumerate((dict(heavy=True), dict(helper="inside"), dict())):
        again, _ = compile(35 + i, mode="focus", reused=True, **opts)
        if again.keys() != focused.keys():
            raise RuntimeError("failed to retain a focused module")
    for i, helper in enumerate(("across", "abi", None)):
        cross, _ = compile(38 + i, mode="adapt", helper=helper, reused=True)
        if cross.keys() != focused.keys():
            raise RuntimeError("changed focus layout during cross-module calls")
    reduced, _ = compile(41, mode="adapt", drop_first=True, reused=True, delta=(0, 1, 0))
    if len(reduced.keys() & focused.keys()) != 6:
        raise RuntimeError("removing the singleton should only change it and one donor group")
    compile(42, mode="adapt", reused=True, delta=(1, 0, 0))
    compile(43, mode="caller", extra=1, direct=1, colocated=1, reused=True, delta=(1, 0, 0))
    compile(44, mode="caller", reused=True, delta=(0, 1, 0))
    compile(45, mode="caller", extra=1, direct=2, reused=True, delta=(1, 0, 0))
    compile(46, mode="stock")
    first, path = compile(1, mode="feedback")
    if first != stock:
        raise RuntimeError("observing LLVM changed the ordinary native objects")
    name = (path.parent / "skyforge-candidate-v1.bin").read_bytes()
    if len(name) != 25:
        raise RuntimeError("missing repeated-edit candidate")

    def replace_hint(filename, data):
        hint = path.parent / filename
        if hint.resolve() != hint or hint.stat().st_nlink != 1:
            raise RuntimeError("unexpected feedback file")
        hint.write_bytes(data)

    high, low = struct.pack("<II", 2, 6), struct.pack("<II", 1, 7)
    for value in (1, 47):
        # Two genuine switches, m0 -> m1 -> m0, neither a repeat.
        replace_hint("skyforge-lto-v1.bin", high)
        current, path = compile(value, second=17, mode="feedback", reused=True)
        if current.keys() != first.keys():
            raise RuntimeError("moved a different module after an expensive edit")
    hints = [(name, low), (name[:-1], high), (b"!" * 25, high), (name, high[:-1]),
             (name, high + b"!"), (name, b"\xff" * 8), (name, struct.pack("<II", 3, 6)), (name, high)]
    for i, (candidate, cost) in enumerate(hints):
        # Replace only the two small hints in this test's private directory.
        replace_hint("skyforge-candidate-v1.bin", candidate)
        replace_hint("skyforge-lto-v1.bin", cost)
        promote = candidate == name and cost == high
        current, path = compile(48 + i, second=17, mode="feedback", reused=True, delta=(0, 0, int(promote)))
        if current.keys() != (focused if promote else first).keys():
            raise RuntimeError("feedback changed an unexpected group")
    compile(56, mode="feedback", fail=True)
    compile(57, mode="feedback", extra=1, direct=1, colocated=1, reused=True, delta=(1, 0, 0))
    compile(58, mode="feedback", reused=True, delta=(0, 1, 0))
    compile(59, mode="stock")
    print("Verified group retention across MIR changes, input changes, corrupt layouts and stock rustc")

    # Capture one successfully linked layout. All following incremental
    # histories are independent, each warmed by the ordinary compiler.
    home = root / "private-home"
    home.mkdir()
    base["CARGO_HOME"] = str(home)
    pool = home / "skyforge/layouts-v1"
    inc = root / "link-error"
    compile(60, mode="pool", bad_link=True)
    if list(pool.glob("*")):
        raise RuntimeError("published a failed link")
    inc = root / "origin"
    compile(61, mode="stock")
    initial, path = compile(62, mode="pool", published=1)
    slot, = pool.glob("*.bin")
    saved = path.read_bytes()
    if slot.read_bytes() != saved or slot.samefile(path) or initial.keys() != stock.keys():
        raise RuntimeError("unexpected shared layout or link to a private file")
    inc = root / "receiver"
    compile(63, mode="stock")
    moved, _ = compile(64, mode="pool", heavy=True, reused=True, shared=1)
    if moved.keys() != stock.keys():
        raise RuntimeError("failed to use a compatible peer layout")
    slot.write_bytes(saved[:11])
    compile(65, mode="pool", reused=True)  # A valid private plan takes precedence.
    inc = root / "partial"
    compile(66, mode="stock")
    fallback, _ = compile(67, mode="pool")
    if fallback.keys() != stock.keys() or slot.read_bytes() != saved[:11]:
        raise RuntimeError("partial hint should cause a miss without overwriting it")
    inc = root / "different"
    other, path = compile(68, mode="adapt", heavy=True)
    if other.keys() == stock.keys():
        raise RuntimeError("expected two distinct layouts")
    # A structurally valid hint in the wrong slot must fail the receiver's
    # independent work-product check. A pending writer must never block it.
    slot.write_bytes(path.read_bytes())
    pending = slot.with_suffix(".pending")
    pending.write_bytes(b"in progress")
    inc = root / "collision"
    compile(69, mode="stock")
    fallback, _ = compile(70, mode="pool")
    if fallback.keys() != stock.keys() or pending.read_bytes() != b"in progress":
        raise RuntimeError("a colliding slot or a pending publication affected placement")
    pending.unlink()
    compile(71, mode="pool", reused=True, published=1)
    if slot.read_bytes() != saved:
        raise RuntimeError("failed to replace a colliding slot")
    print("Verified private precedence, cross-history grouping, failed links, partial and colliding slots")

    # Publish the same plan from independent compilations with no previous
    # pool. Each output must be usable even if another writer wins the slot.
    home = root / "race-home"
    home.mkdir()
    race = Barrier(4)

    def writer(i):
        out = root / f"writer-{i}"
        out.mkdir()
        env = dict(base, CARGO_HOME=str(home), SKYFORGE_CGU_GROUPS="pool",
                   VALUE=str(71 + sum(range(count))))
        cmd = [driver, src, "--test", "--edition=2021", "-O", "-C", "codegen-units=8",
               "-C", f"incremental={out / 'inc'}", "--out-dir", out]
        race.wait(timeout=30)
        result = subprocess.run(cmd, env=env, cwd=root, capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(result.stderr[-1800:])
        subprocess.run([out / "groups.exe"], cwd=out, env=env, check=True, stdout=subprocess.PIPE)
        return group_counters(result.stderr)

    with ThreadPoolExecutor(max_workers=race.parties) as runners:
        reports = list(runners.map(writer, range(race.parties)))
    check_layouts(reports, race.parties, "pool")
    files = list((home / "skyforge/layouts-v1").iterdir())
    if (len(files) != 1 or files[0].name != slot.name or files[0].read_bytes() != saved
            or sum(r.get("layout_published", 0) for r in reports) != 1):
        raise RuntimeError("duplicate, incomplete or inconsistent concurrent publication")
    print("Verified concurrent publications from four independent compilers")

    inc = root / "anchored"
    before, _ = compile(72, mode="adapt", anchors=8)
    added, _ = compile(73, mode="adapt", anchors=8, extra=1, reused=True, delta=(1, 0, 0))
    compile(74, mode="adapt", anchors=8, fail=True)
    after, _ = compile(74, mode="adapt", anchors=8, reused=True, delta=(0, 1, 0))
    if before.keys() != after.keys() or len(before.keys() & added.keys()) != 7:
        raise RuntimeError("temporary names changed the underlying cached object names")
    blocked = root / "groups-fedcba9876543210.-gconflict.--.rcgu.o"
    blocked.write_bytes(b"reserved")
    compile(75, mode="adapt", anchors=-1, reused=True)
    if blocked.read_bytes() != b"reserved":
        raise RuntimeError("the linker touched an occupied alias")
    blocked.unlink()
    compile(76, mode="adapt", anchors=8, reused=True)
    stable = dict(mode="adapt", stage="delta", reused=True)
    _, path = compile(77, **stable, anchors=0)
    original = path.read_bytes()
    _, path = compile(78, **stable, anchors=1, extra=1, delta=(1, 0, 0))
    compile(79, **stable, anchors=1, extra=1)
    _, path = compile(80, **stable, anchors=0, delta=(0, 1, 0))
    hint = path.parent / "skyforge-link-v1.bin"
    if hint.read_bytes() != original or hint.samefile(path):
        raise RuntimeError("lost the independent original grouping")
    replace_hint(hint.name, original[:-1])
    _, path = compile(81, **stable, anchors=0, extra=1, delta=(1, 0, 0))
    if (path.parent / hint.name).read_bytes() != path.read_bytes():
        raise RuntimeError("incomplete temporary naming hint did not reset")
    compile(82, **stable, anchors=1, delta=(0, 1, 0))
    compile(83, **stable, anchors=0, extra=1, delta=(1, 0, 0))
    compile(84, **stable, anchors=1, missing_lib=True)
    compile(85, **stable, anchors=0, extra=1, delta=(1, 0, 0))
    if list(root.glob("*.--.rcgu.o")) or (root / ".sf-temporaries").exists():
        raise RuntimeError("a staged object or reservation survived linking")
    print("Verified temporary group names, compiler recovery, collision fallback and object cleanup")

    # A private link alias can change while rustc keeps an older session.
    # The runtime oracle above depends on every compiled module.
    inc = root / "journal-layout"
    with hold_receipt(root, base):
        journal = dict(mode="adapt", stage="journal")
        old, path = compile(86, **journal, anchors=0, step=0)
        info = path.read_bytes()
        addition = dict(extra=1, reused=True, anchors=1, delta=(1, 0, 0))
        added, _ = compile(87, **journal, **addition, step=1)
        restored, _ = compile(88, **journal, reused=True, anchors=0, step=2)
        if old != added or old != restored or path.read_bytes() != info:
            raise RuntimeError("deferred group changes modified the previous checkpoint")
        compile(89, **journal, **addition, step=0)
        compile(90, **journal, anchors=0, step=1, reused=True, delta=(0, 1, 0))
    print("Verified private link aliases across deferred additions and removals")
    # Start a fresh namespace with a warm checkpoint, then change a
    # codegen unit whose original object may still be held by the pool.
    with hold_receipt(root, base):
        keep = dict(journal, retain="retain", reused=True)
        baseline, _ = compile(91, **keep, anchors=0, step=0, delta=(0, 1, 0))
        change = dict(extra=1, anchors=1, delta=(1, 0, 0))
        added, _ = compile(92, **keep, **change, step=1)
        restored, _ = compile(91, **keep, anchors=0, step=2)
        if baseline != added or baseline != restored:
            raise RuntimeError("retained inputs modified a checkpoint")
        compile(93, **keep, **change, step=0)
        compile(94, **keep, anchors=0, step=1, delta=(0, 1, 0))
        compile(93, **keep, anchors=1, step=2, extra=1)
    with hold_receipt(root, base, slots=True):
        keep = dict(journal, retain="slots", reused=True)
        start, _ = compile(95, **keep, anchors=0, step=0, delta=(0, 1, 0))
        added, _ = compile(96, **keep, **change, step=1)
        restored, _ = compile(95, **keep, anchors=0, step=2)
        if start != added or start != restored:
            raise RuntimeError("link slots changed a deferred work product")
        compile(97, **keep, **change, step=0)
        compile(98, **keep, anchors=0, step=1, delta=(0, 1, 0))
        compile(97, **keep, anchors=1, step=2, extra=1)
    if list(root.glob("*.--j*.rcgu.o")) or (root / ".sf-temporaries").exists():
        raise RuntimeError("journal reservation survived retained linking")
    print("Verified journal names and retained objects across edits and reversions")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bitcode", action="store_true", help="verify a driver built with --bitcode")
    parser.add_argument("--query-view", action="store_true", help="verify the guarded query cache adapter")
    parser.add_argument("--sysroot-view", action="store_true", help="verify guarded standalone sysroot metadata")
    parser.add_argument("--recycle-inputs", action="store_true", help="verify rotation of retired checkpoint inputs")
    parser.add_argument("--candidates", action="store_true", help="verify the late-resolution experiment")
    parser.add_argument("--owners", action="store_true", help="verify the owner hashing experiment")
    parser.add_argument("--walks", action="store_true", help="verify the syntax traversal experiment")
    parser.add_argument("--expansion", action="store_true", help="verify the macro expansion experiment")
    parser.add_argument("--parser", action="store_true", help="verify the parser and macro expansion experiments")
    parser.add_argument("--frontend", action="store_true", help="verify all four front-end experiments")
    parser.add_argument("--lazy-cursor", action="store_true", help="verify deferred nested parser snapshots")
    args = parse_experiment(parser)
    if args.lookups:
        from check_lookups import lookup_test
        with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="lookups-") as tmp:
            lookup_test(Path(tmp))
    if args.recycle_inputs:
        from check_recycle import recycle_test
        with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="recycle-test-") as tmp:
            recycle_test(Path(tmp))
    with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="compiler-test-") as tmp:
        claim_test(Path(tmp))
        cleanup_test(Path(tmp))
        metadata_test(Path(tmp))
        graph_read_test(Path(tmp))
        if args.query_view:
            query_view_test(Path(tmp))
        if args.sysroot_view or args.frontend:
            external_inputs_test(Path(tmp), sysroot_view=args.sysroot_view, modules=args.frontend)
        from check_seed import seed_test
        seed_test(Path(tmp))
        phase_test(Path(tmp))
        check(Path(tmp))
        object_test(Path(tmp), bitcode=args.bitcode)
        if args.bitcode:
            thin_input_test(Path(tmp))
        # Keep the active paths short enough for MSVC. object_test covers
        # falling back to randomized names with a long output directory.
        with tempfile.TemporaryDirectory(prefix="sf-") as dev:
            development_test(Path(dev).resolve(), bitcode=args.bitcode,
                             rotation=args.query_view and args.sysroot_view and args.recycle_inputs)
        if args.candidates:
            candidate_test(Path(tmp))
        if args.owners:
            owner_test(Path(tmp))
        if args.walks:
            from check_leaf import test_leaf
            test_leaf(Path(tmp))
        if args.expansion or args.parser or args.frontend or args.lazy_cursor:
            expansion_test(Path(tmp))
        if args.parser or args.frontend or args.lazy_cursor:
            parser_test(Path(tmp), lazy=args.lazy_cursor)
        if args.frontend:
            from check_frontend import test_bridge, test_capacity, test_combined, test_decoded
            test_capacity(Path(tmp))
            test_bridge(Path(tmp))
            test_decoded(Path(tmp))
            test_combined(Path(tmp), lazy=args.lazy_cursor)
        lowering_test(Path(tmp))
        partition_test(Path(tmp))
        group_test(Path(tmp))
