"""Serial correctness and timing probes. No network, benchmark suites or project edits."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
import tempfile
import time

from benchmark import clean_environment, select_installed_toolchain
from rustc import ROOT, STABLE, SUFFIX

FOLDER = ROOT / "target" / ("partition" if SUFFIX else "experiment") / "release"


def environment():
    rustc = Path(subprocess.check_output(
        ["rustup", "which", "--toolchain", STABLE, "rustc"], text=True).strip())
    env = clean_environment()
    for key in ("CARGO_HOME", "CARGO_NET_OFFLINE"):
        if key in os.environ:
            env[key] = os.environ[key]
    select_installed_toolchain(env, rustc)
    env.update(SKYFORGE_TRACE="1", RUST_TEST_THREADS="1", RUSTUP_AUTO_INSTALL="0",
               CARGO_BUILD_JOBS="1", SKYFORGE_JOBS="1", SKYFORGE_RUSTC_WORKERS="1")
    env["PATH"] = str(rustc.parent) + os.pathsep + env["PATH"]
    env["LD_LIBRARY_PATH"] = str(rustc.parent.parent / "lib") + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    return env


def latest_session(crate_dir):
    return max(p.parent for p in crate_dir.glob("s-*/work-products.bin")
               if not p.parent.name.endswith("-working"))


def products(crate_dir, metadata=False):
    # Inspect only finalized directories after a successful, serial build.
    # The file identity, mtime and bytes must agree. This is conservative on
    # filesystems where rustc copies a cached work product instead of linking.
    latest = latest_session(crate_dir)
    objects = {}
    for path in latest.iterdir():
        if path.suffix in (".bc", ".o") or (metadata and path.name in ("dep-graph.bin", "query-cache.bin")):
            stat = path.stat()
            if not stat.st_ino:
                raise RuntimeError("object identity unavailable")
            objects[path.name] = (stat.st_dev, stat.st_ino, stat.st_mtime_ns,
                                  hashlib.sha256(path.read_bytes()).digest())
    return objects


def cargo(env):
    # CreateProcess can look up an unqualified executable on the observer's
    # PATH before applying the child's environment. Resolve both arms using
    # the requested path or we may time an extra rustup proxy for Cargo.
    path = shutil.which("cargo" + SUFFIX, path=env["PATH"])
    if not path or not Path(path).is_absolute():
        raise RuntimeError("Cargo not found on the benchmark PATH")
    return Path(path)


def run(cmd, cwd, env, success=True, required_stdout=None, timeout=60):
    if cmd[0] == "cargo":
        cmd = [cargo(env), *cmd[1:]]
    start = time.monotonic()
    result = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, encoding="utf-8", errors="backslashreplace", timeout=timeout)
    ms = round(1000 * (time.monotonic() - start))
    if (result.returncode == 0) != success:
        raise RuntimeError(f"{cmd}: {result.stdout[-500:]} {result.stderr[-1800:]}")
    if required_stdout is not None and result.stdout.count(required_stdout) != 1:
        raise RuntimeError(f"unexpected test output: {result.stdout[-600:]}")
    return ms, result.stderr


def frontend(driver, root, env):
    store = root / "semantic"
    counts = {}
    for case in ["seed", "cold", "peer", "invalid"]:
        tree = root / case
        out = tree / "target"
        out.mkdir(parents=True)
        edit = 0 if case == "seed" else 1
        source = "".join(f"pub fn f{i}(x: u32) -> u32 {{ x + {i} }}\n" for i in range(120))
        source += f"pub fn changed() -> u32 {{ {edit} }}\n"
        source += f"#[test] fn check() {{ assert_eq!(changed(), {edit}); assert_eq!(f90(1), 91); }}\n"
        if case == "invalid":
            source = source.replace("x + 90 ", "false ")
        (tree / "lib.rs").write_text(source)
        settings = dict(env, SKYFORGE_SESSION_DRIVER="1", SKYFORGE_IN_COMPILER="1",
                        SKYFORGE_FRONTEND_DIR=str(out / "cold" if case == "cold" else store))
        args = [driver, "--test", "lib.rs", "--crate-name", "test_probe",
                "-C", "incremental=target/frontend-v1/unit", "-C", "metadata=probe",
                "-C", "codegen-units=4", "--out-dir", "target"]
        ms, log = run(args, tree, settings, case != "invalid")
        if case in ("peer", "invalid") and "semantic restored=1" not in log:
            raise RuntimeError(log[-2000:])
        if case == "invalid":
            assert "E0308" in log, log
            continue
        run([out / ("test_probe" + SUFFIX)], tree, env)
        rows = re.findall(r"typeck_runs=(\d+) borrowck_runs=(\d+) local_mir_runs=(\d+)", log)
        assert rows, log
        counts[case] = tuple(map(int, rows[-1]))
        print(case, ms, "ms, provider executions (typeck, borrowck, MIR)", counts[case])
    assert counts["peer"][0] < counts["cold"][0], counts
    assert all(p.name in ("dep-graph.bin", "query-cache.bin")
               for p in store.rglob("*") if p.is_file())


def checkout_probe(exe, root, env):
    settings = dict(env, SKYFORGE_FRONTEND_DIR=str(root / "shared"), SKYFORGE_SESSION_TRACE="1")
    for index in range(2):
        tree = root / f"checkout{index}"
        tree.mkdir()
        (tree / "Cargo.toml").write_text(
            '[package]\nname="checkout_probe"\nversion="0.1.0"\nedition="2021"\n'
            '[workspace]\n[lib]\npath="lib.rs"\n')
        (tree / "lib.rs").write_text(
            "".join(f"pub fn f{i}() -> usize {{ {i} }}\n" for i in range(120))
            + f"#[test] fn check() {{ assert_eq!(f{index}(), {index}); }}")
        run(["cargo", "generate-lockfile", "--offline"], tree, env)
        ms, log = run([exe, "session", "test", "--lib", "--frozen", "--no-run"], tree, settings)
        rows = re.findall(r"typeck_runs=(\d+) borrowck_runs=(\d+) local_mir_runs=(\d+)", log)
        assert rows, log
        counts = tuple(map(int, rows[-1]))
        print("checkout", index, ms, "ms, final provider counts", counts)
        if index:
            assert "semantic restored=1" in log, log[-1800:]
            assert counts[0] < baseline[0] and counts[1] < baseline[1], (baseline, counts)
        else:
            baseline = counts
        binaries = [p for p in (tree / "target").rglob("checkout_probe-*" + SUFFIX)
                    if p.is_file() and os.access(p, os.X_OK) and p.parent.name in ("deps", "out")]
        assert len(binaries) == 1, binaries
        run([binaries[0], "--test-threads=1"], tree, env)


def persistent(exe, root, env):
    tree = root / "project"
    tree.mkdir()
    (tree / "Cargo.toml").write_text(
        '[package]\nname="repeat_probe"\nversion="0.1.0"\nedition="2021"\n'
        '[workspace]\n[lib]\npath="lib.rs"\n')
    source = tree / "lib.rs"
    source.write_text("pub fn changed() -> u32 { 0 }")
    run(["cargo", "generate-lockfile", "--offline"], tree, env)
    cmd = [exe, "test", "--lib", "--frozen", "--no-run"]
    settings = dict(env, SKYFORGE_PERSIST="1", SKYFORGE_SESSION_TRACE="1",
                    SKYFORGE_FRONTEND_DIR=str(root / "project-cache"))
    for case in ("first", "unchanged", "edit", "error", "recovery", "environment"):
        if case in ("edit", "error", "recovery"):
            value = {"edit": "1", "error": "false", "recovery": "2"}[case]
            source.write_text("pub fn changed() -> u32 { " + value + " }")
        if case == "environment":
            settings["SKYFORGE_PROBE_ENV"] = "changed"
        ms, log = run(cmd, tree, settings, case != "error")
        resumed = "resumed prepared session" in log
        print(case, ms, "ms, resumed", resumed)
        assert resumed == (case in ("unchanged", "edit", "error")), log[-1800:]
        if case == "error":
            assert "E0308" in log, log
        if case in ("unchanged", "edit"):
            assert "graph_hit=1" in log, log
        if case == "edit":
            assert "reused=1" in log, log
    # Let idle workers release Windows file mappings before temp cleanup.
    time.sleep(11)


def foreground(exe, root, env):
    """Separate CLI processes, native stdio, doctests and Cargo error reporting."""
    tree = root / "test project"
    tree.mkdir()
    settings = dict(env, SKYFORGE_SESSION_TRACE="1", CARGO_HOME=str(root / "test home"))
    (tree / "Cargo.toml").write_text(
        '[package]\nname="interactive"\nversion="0.1.0"\nedition="2021"\n'
        '[workspace]\n[lib]\npath="lib.rs"\n'
        '[[test]]\nname="console"\npath="console.rs"\nharness=false\n')
    (tree / "build.rs").write_text(
        'fn main() { println!("cargo:rustc-env=BUILT_VALUE=a b=c"); }')
    (tree / "console.rs").write_text(r'''
fn main() {
    assert_eq!(std::env::var("BUILT_VALUE").unwrap(), "a b=c");
    assert_eq!(std::env::current_dir().unwrap(), std::path::Path::new(env!("CARGO_MANIFEST_DIR")));
    assert!(std::env::var_os("SKYFORGE_INTERNAL_READY").is_none());
    let mut input = String::new();
    println!("ready for input");
    std::io::stdin().read_line(&mut input).unwrap();
    println!("console got {} {}", interactive::value(), input.trim());
    eprintln!("console stderr");
    if input.trim() == "fail" { std::process::exit(42); }
}
''')
    def edit(value):
        (tree / "lib.rs").write_text(f'''
/// ```
/// assert_eq!(interactive::value(), {value});
/// ```
pub fn value() -> i32 {{ {value} }}
#[test] fn library() {{ assert_eq!(value(), {value}); }}
''')
    edit(1)
    run(["cargo", "generate-lockfile", "--offline"], tree, settings)
    command = [exe, "test"]
    try:
        for i, (value, line) in enumerate([(1, "first"), (2, "second"), (2, "third"), (2, "fail")]):
            if i == 1:
                edit(value)
            result = subprocess.run(command, cwd=tree, env=settings, input=line + "\n",
                                    capture_output=True, text=True, timeout=60)
            out, log = result.stdout, result.stderr
            assert result.returncode == (42 if line == "fail" else 0), (result.returncode, out, log)
            assert out.count("ready for input") == 1 and out.count(f"console got {value} {line}") == 1, out
            assert out.count("test library ... ok") == 1 and log.count("console stderr") == 1, (out, log)
            assert ("resumed prepared session" in log) == bool(i), log
            if line != "fail":
                assert "Doc-tests interactive" in log and out.count("test result: ok") == 2, (out, log)
                assert "graph_hit=" + str(int(i != 0)) in log, log
            else:
                assert "Doc-tests" not in log and "test failed" in log, log
            print("foreground", line, "exit", result.returncode, "including doctest", line != "fail")
        keep = subprocess.run([*command, "--no-fail-fast"], cwd=tree, env=settings,
                              input="fail\n", capture_output=True, text=True, timeout=60)
        assert keep.returncode == 101 and "Doc-tests interactive" in keep.stderr, keep
        assert keep.stdout.count("console got 2 fail") == 1 and keep.stdout.count("test result: ok") == 2, keep
        print("foreground no-fail-fast exit 101 including doctest True")
        # A test failure may retire its session. A subsequent compile error
        # must not run any prior test executable or replay its output.
        (tree / "lib.rs").write_text("pub fn value() -> i32 { false }")
        failed = subprocess.run(command, cwd=tree, env=settings, input="never\n",
                                capture_output=True, text=True, timeout=60)
        assert failed.returncode and "E0308" in failed.stderr and "ready for input" not in failed.stdout, failed
    finally:
        # Wait for a failed or interrupted session to release temporary files.
        if os.name == "nt":
            time.sleep(1)


def shared(exe, root, env, race=False, early=False, require_metadata=False):
    """Full native sharing plus persistent Cargo, rustc and foreground tests."""
    import compare
    trees = [root / "copy a", root / "copy b"]
    home = root / "project-home"
    settings = dict(env, CARGO_HOME=str(home), SKYFORGE_COPIES=os.pathsep.join(map(str, trees)),
                    SKYFORGE_PORT=str(compare.port()), SKYFORGE_SESSION_TRACE="1")
    if race:
        settings.update(SKYFORGE_JOBS="2", SKYFORGE_BACKEND_JOBS="1", RUST_TEST_THREADS="1")
    if early:
        settings["SKYFORGE_EARLY_BASELINE"] = "1"
    common = "".join(
        f"mod m{i} {{ #[inline(never)] pub fn run(x:u32)->u32 {{ x.wrapping_add({i}) }} }}\n"
        for i in range(24))
    calls = " + ".join(f"m{i}::run(x)" for i in range(24))
    common += '''
include!(concat!(env!("CARGO_MANIFEST_DIR"), "/src/included.rs"));
#[test] fn local() {
    assert_eq!(std::env::current_dir().unwrap(), std::path::Path::new(env!("CARGO_MANIFEST_DIR")));
    assert_eq!(std::path::Path::new(ABS), std::path::Path::new("/skyforge/src/src/included.rs"));
    assert_eq!(file!().replace(char::from(92), "/"), "src/lib.rs");
    let expected = std::fs::read_to_string("src/answer.txt").unwrap();
    assert_eq!(include_str!("answer.txt"), expected);
    assert_eq!(include_bytes!("answer.txt"), expected.as_bytes());
    assert_eq!(changed(), expected.parse::<u32>().unwrap());
    let x = std::hint::black_box(1);
    assert_eq!(CALLS, 300);
}
'''.replace("CALLS", calls)
    for tree in trees:
        (tree / "src").mkdir(parents=True)
        (tree / "Cargo.toml").write_text(
            '[package]\nname="coupled"\nversion="0.1.0"\nedition="2021"\n'
            '[workspace]\n[profile.release]\ncodegen-units=16\n')
        (tree / "src/included.rs").write_text('const ABS: &str = file!();')
        (tree / "src/lib.rs").write_text(common)
        run(["cargo", "generate-lockfile", "--offline"], tree, settings)
    session = [exe, "share", "test", "--release", "--lib", "--frozen"]

    def compile_copy(idx):
        return idx, *run(session, trees[idx], settings, required_stdout="test result: ok. 1 passed")

    def builds():
        for first in [11, 13]:
            for idx, tree in enumerate(trees):
                value = first + idx
                (tree / "src/answer.txt").write_text(str(value))
                (tree / "src/lib.rs").write_text(common + f"fn changed() -> u32 {{ {value} }}\n")
            if race:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(2) as pool:
                    # Either process can win cold admission. Require exactly
                    # one producer, then check both completed histories.
                    yield from sorted(pool.map(compile_copy, range(2)),
                                      key=lambda row: "source=producer" not in row[2])
            else:
                yield from map(compile_copy, range(2))

    history = {}
    baseline = None
    try:
        for step, (idx, ms, log) in enumerate(builds()):
            route = ["producer", "baseline", "private", "private"][step]
            assert f"source={route}" in log and "session cycle=" in log, log
            offered = "baseline prelink=1" in log
            assert offered == (early and step == 0), log
            if offered:
                assert log.index("baseline prelink=1") < log.index("backend phase_slot=1"), log
            if step >= 2:
                assert "resumed prepared session" in log and "graph_hit=1" in log and "reused=1" in log, log
            unit, = home.glob("skyforge/v3/copies-*/unit-*")
            base, = (unit / "base-cwd-v1").glob("coupled-*")
            saved = products(base, metadata=True)
            if baseline is None:
                baseline = saved
            else:
                assert baseline == saved, "a private edit mutated the published baseline"
            match = re.search(r"skyforge: (?:candidate|cold) (.+) source=" + route, log)
            assert match, log
            private = Path(match.group(1))
            assert private.parent == unit and private.name.endswith(".cwd-v1"), private
            history.setdefault(idx, private)
            assert history[idx] == private and len(set(history.values())) == len(history)
            crate, = private.glob("coupled-*")
            native = products(crate, metadata=True)
            if step == 0 and require_metadata:
                for name in ('dep-graph.bin', 'query-cache.bin'):
                    assert name in baseline and native.get(name) == baseline[name], name
                print('shared finalized graph and query cache')
            retained = sum(name.endswith(".o") and baseline.get(name) == stamp
                           for name, stamp in native.items())
            bitcode = sum(name.endswith(".pre-lto.bc") and baseline.get(name) == stamp
                          for name, stamp in native.items())
            report = [line for line in log.splitlines()
                      if "typeck_runs=" in line or "previous_products=" in line or "green_cgus=" in line]
            assert retained > 0, (step, report)
            if step == 0:
                can_link_bitcode = bitcode > 0
            if can_link_bitcode or (os.name != "nt" and any(n.endswith(".pre-lto.bc") for n in baseline)):
                assert bitcode > 0, (step, report)
            print("shared session", step, route, ms, "ms, retained objects", retained, "bitcode", bitcode)
        # A checkout might be copied with its entire target directory. A
        # mismatched owner must select a different Cargo fingerprint tree,
        # even when the copied files would otherwise all appear fresh.
        first, second = [(t / "target/skyforge") for t in trees]
        owner, = first.glob("*/s-*/.skyforge-owner")
        other = second / owner.relative_to(first)
        assert len(other.read_bytes()) == 32 and other.read_bytes() != owner.read_bytes()
        other.write_bytes(owner.read_bytes())
        # Also check a fresh workspace through the environment form of
        # share. check_session_reset.py covers a still-live graph.
        alternative = dict(settings, SKYFORGE_SHARE="1")
        _, log = run([exe, *session[2:]], trees[1], alternative,
                     required_stdout="test result: ok. 1 passed")
        assert "source=baseline" in log and other.read_bytes() == owner.read_bytes(), log
        assert len(list(other.parent.parent.glob("*/release"))) == 2, log
        print("copied target owner mismatch isolated")
        # Make the next request fail and ensure no previously valid test runs.
        (trees[0] / "src/lib.rs").write_text(common + "fn changed() -> u32 { false }")
        _, log = run(session, trees[0], settings, success=False)
        assert "E0308" in log and products(base, metadata=True) == baseline, log
    finally:
        time.sleep(11)


def automatic(exe, root, env):
    """No session flags, lock flags or persistence variables."""
    tree = root / "automatic"
    tree.mkdir()
    settings = dict(env, SKYFORGE_SESSION_TRACE="1", CARGO_HOME=str(root / "home"))
    manifest = tree / "Cargo.toml"
    manifest.write_text('[package]\nname="ordinary"\nversion="0.1.0"\nedition="2021"\n'
                        '[workspace]\n[lib]\npath="lib.rs"\n')
    source = tree / "lib.rs"
    source.write_text('#[test] fn edit() { assert_eq!(env!("CARGO_PKG_VERSION"), "0.1.0"); }')
    run(["cargo", "generate-lockfile", "--offline"], tree, settings)
    cmd = [exe, "test", "--no-run", "--lib"]
    # Rewriting Cargo.lock invalidates the graph captured before resolution.
    # The following call must replan from the new bytes before reusing it.
    for case in ("first", "source", "manifest", "replan", "unchanged", "disabled", "override"):
        if case == "source":
            source.write_text(source.read_text() + "\n#[test] fn extra() {}")
        if case == "manifest":
            for path in (source, manifest):
                path.write_text(path.read_text().replace("0.1.0", "0.2.0"))
        if case == "override":
            (tree / ".cargo").mkdir()
            (tree / ".cargo/config.toml").write_text('[build]\nrustc = "./missing-compiler"\n')
        mode = dict(settings, SKYFORGE_PERSIST="0") if case == "disabled" else settings
        ms, log = run(cmd, tree, mode, case != "override")
        resumed = "resumed prepared session" in log
        print("ordinary", case, ms, "ms, resumed", resumed)
        assert resumed == (case in ("source", "manifest", "replan", "unchanged")), log[-1400:]
        if case in ("disabled", "override"):
            assert "session cycle=" not in log and "skyforge-session" not in log, log
            if case == "override":
                assert "missing-compiler" in log, log
            continue
        assert "graph_hit=" + str(int(case in ("source", "unchanged"))) in log, log
        if case == "source":
            assert "reused=1" in log, log
        if case == "manifest":
            assert "graph invalidated" in log, log
            assert 'version = "0.2.0"' in (tree / "Cargo.lock").read_text()
        binaries = [p for p in (tree / "target").rglob("ordinary-*" + SUFFIX)
                    if p.is_file() and os.access(p, os.X_OK) and p.parent.name in ("deps", "out")]
        assert binaries, log
        run([max(binaries, key=lambda p: p.stat().st_mtime_ns), "--test-threads=1"], tree, settings)
    time.sleep(11)


def pinned_driver(root, env):
    if os.name != "nt":
        return
    # Only touch our disposable driver copy. No worker retains an image
    # mapping, so a write denial here must come from the validator.
    folder = root / "bin"
    folder.mkdir()
    for name in ["skyforge.exe", "cargo-skyforge.exe", "skyforge-cargo.exe",
                 "skyforge-rustc.exe", "skyforge-session-v3", "skyforge-partition-v2"]:
        shutil.copy2(FOLDER / name, folder / name)
    driver = folder / "skyforge-rustc.exe"
    tree = root / "pinned"
    tree.mkdir()
    (tree / "Cargo.toml").write_text(
        '[package]\nname="pinned"\nversion="0.1.0"\nedition="2021"\n'
        '[workspace]\n[lib]\npath="lib.rs"\n')
    (tree / "lib.rs").write_text("#[test] fn test() {}")
    settings = dict(env, SKYFORGE_RUSTC_WORKERS="0", SKYFORGE_TEST_RUNTIME="0",
                    SKYFORGE_SESSION_TRACE="1", CARGO_HOME=str(root / "pinned-home"))
    run(["cargo", "generate-lockfile", "--offline"], tree, settings)
    cmd = [folder / "skyforge.exe", "test", "--lib", "--frozen", "--no-run"]
    _, log = run(cmd, tree, settings)
    assert "pinned session driver" in log, log
    _, log = run(cmd, tree, settings)
    assert "graph_hit=1" in log, log
    try:
        with driver.open("r+b"):
            raise RuntimeError("driver writer was allowed during a pin")
    except PermissionError:
        pass
    before = driver.stat()
    replacement = folder / "replacement.exe"
    shutil.copy2(driver, replacement)
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    driver.rename(folder / "original.exe")
    replacement.rename(driver)
    after = driver.stat()
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert before.st_ino != after.st_ino
    _, log = run(cmd, tree, settings)
    assert "resumed prepared session" in log, log
    assert "pinned compiler changed" in log and "graph_hit=0" in log, log
    _, log = run(cmd, tree, settings)
    assert "graph_hit=1" in log, log
    print("Pinned driver rejected an in-place writer and caught same-size, same-time replacement.")
    time.sleep(11)


def toolchain(exe, root, env):
    # Use the installed rustup and toolchain. Avoid automatic installation
    # when checking the nonmatching selection.
    tree = root / "toolchain"
    tree.mkdir()
    (tree / "Cargo.toml").write_text(
        '[package]\nname="selection"\nversion="0.1.0"\nedition="2021"\n'
        '[workspace]\n[lib]\npath="lib.rs"\n')
    (tree / "lib.rs").write_text("#[test] fn test() {}")
    rustup = Path(shutil.which("rustup"))
    rustc = Path(subprocess.check_output(
        [rustup, "which", "--toolchain", STABLE, "rustc"],
        text=True).strip())
    sysroot = rustc.parent.parent
    # A runner image can contain independent copies of rustup. Build both
    # layouts using the actual proxy binary, without touching the installation.
    proxy = root / "proxy"
    proxy.mkdir()
    local = proxy / ("rustup" + SUFFIX)
    compiler = proxy / ("rustc" + SUFFIX)
    shutil.copy2(rustup, local)
    (proxy / ("cargo" + SUFFIX)).hardlink_to(local)
    shutil.copy2(rustup, compiler)
    settings = dict(env, SKYFORGE_SESSION_TRACE="1", CARGO_HOME=str(root / "tool-home"),
                    RUSTUP_TOOLCHAIN=sysroot.name, RUSTUP_HOME=str(sysroot.parent.parent),
                    RUSTUP_AUTO_INSTALL="0", PATH=os.pathsep.join(map(str, [FOLDER, proxy, env["PATH"]])))
    settings["LOCALAPPDATA" if os.name == "nt" else "HOME"] = str(root / "profile")
    run(["cargo", "generate-lockfile", "--offline"], tree, settings)
    # An independent compiler must remain in control even if its bytes match.
    _, log = run([exe, "test", "--no-run", "--lib"], tree, settings)
    assert "session cycle=" not in log and "skyforge: metrics" in log, log
    # Exercise the host's real proxies when they have a shared identity.
    # Otherwise create that layout privately to test positive selection.
    aliases = [rustup.with_name(name + SUFFIX) for name in ("cargo", "rustc")]
    if all(path.is_file() and path.samefile(rustup) for path in aliases):
        settings["PATH"] = os.pathsep.join(map(str, [FOLDER, rustup.parent, env["PATH"]]))
    else:
        print("Host rustup proxies do not share a file identity. Testing private hard links.")
        compiler.unlink()
        compiler.hardlink_to(local)
    for prefix in ([exe], ["cargo", "skyforge"]):
        cmd = [*prefix, "test", "--no-run", "--lib"]
        _, log = run(cmd, tree, settings)
        assert "session cycle=" in log, log
        _, log = run(cmd, tree, settings)
        assert "resumed prepared session" in log and "graph_hit=1" in log, log
    _, log = run([exe, "test", "--no-run", "--lib"], tree,
                 dict(settings, RUSTUP_TOOLCHAIN="missing-skyforge-test"), False)
    assert "missing-skyforge-test" in log and "session cycle=" not in log, log
    run([exe, "session", "shutdown"], tree, settings, required_stdout="skipped 0 busy sessions")
    print("Verified copied compiler fallback, linked rustup proxies and unavailable toolchain.")


def itoa(tree, fixture, *, body=False, logic=False, mask=False):
    import scaling
    _, project, original, trees = scaling.load(fixture, scaling.environment(fixture))
    assert project == scaling.oss.PROJECTS["itoa"]
    for name in ("Cargo.toml", "Cargo.lock"):
        shutil.copyfile(trees[0] / name, tree / name)
    # Only the base source is checked against the pinned digest. The first
    # editable checkout may contain a prior experiment or a partial edit.
    # The first update creates its own expected value in this private copy.
    shutil.copytree(fixture / "base" / "src", tree / "src")
    shutil.copytree(trees[0] / "tests", tree / "tests")
    if body or logic or mask:
        # Same library and test harness. Hold the returned literal fixed.
        # Change only the range, operator or integer mask on each edit.
        with (tree / project.tests).open("a", encoding="utf-8") as tests:
            tests.write('\n#[test] fn fixed_branch() { '
                        'assert_eq!(itoa::Buffer::new().format(63085124u64), "fixed"); }\n')

        def change(n):
            start = n % 3
            if mask:
                # The first byte is '5'. (53 ^ n) % 3 yields 0, 1, 2.
                value = (17, 16, 19)[start]
                selection = ("let a = string.as_bytes()[0] as usize; "
                             f"let offset = (a ^ {value}) % 3; "
                             "return &string[offset..offset + 6];")
            elif logic:
                # For '5' and '4' the sum, xor and or are 105, 1 and 53.
                # Their residues are 0, 1 and 2. No literal endpoints change.
                op = ("+", "^", "|")[start]
                selection = ("let a = string.as_bytes()[0] as usize; "
                             "let b = string.as_bytes()[1] as usize; "
                             f"let offset = (a {op} b) % 3; "
                             "return &string[offset..offset + 6];")
            else:
                selection = f"return &string[{start}..{start + 6}];"
            fragment = ('if string == "63085124" { return "fixed"; }\n'
                        f'        if string == "54123789" {{ {selection} }}\n'
                        '        ' + project.needle)
            (tree / project.source).write_bytes(original.replace(project.needle, fragment).encode())
            (tree / "skyforge.expected").write_bytes((b"541237", b"412378", b"123789")[start])
        return change
    return lambda n: scaling.edit(tree, project, original, f"{n + 1000:06x}")


def prepared_output(tree, binary):
    parts = binary.relative_to(tree / "target").parts
    return any(part.startswith(("skyforge-session", "skyforge-dev")) for part in parts[:-1])


def verify_itoa(tree, settings, prepared, development=False, split=False):
    binaries = [p for p in (tree / "target").rglob("test-*" + SUFFIX)
                if p.is_file() and os.access(p, os.X_OK)
                and p.parent.name in ("deps", "out")
                and prepared_output(tree, p) == prepared]
    assert len(binaries) == 1, binaries
    if development and not binaries[0].with_suffix(".ilk").is_file():
        raise RuntimeError("expected a development link database")
    if split and b"$ORIGIN/libsf_test_v2_" not in binaries[0].read_bytes():
        raise RuntimeError("expected a prepared test runtime dependency")
    run([binaries[0], "--test-threads=1"], tree, settings, required_stdout="test skyforge_oracle ... ok")


def compiler_probes(root, env):
    """Verify the direct Cargo baseline has a working compiler probe cache."""
    import json

    settings = dict(env, CARGO_HOME=str(root / "cargo"), CARGO_LOG="cargo::util::rustc=debug",
                    CARGO_NET_OFFLINE="true")
    for mode, selected in (("short", STABLE), ("qualified", env["RUSTUP_TOOLCHAIN"])):
        tree = root / mode
        tree.mkdir()
        (tree / "Cargo.toml").write_text(
            '[package]\nname="tiny"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
            '[lib]\npath="lib.rs"\n')
        (tree / "lib.rs").write_text("#[test] fn ok() {}")
        trial = dict(settings, RUSTUP_TOOLCHAIN=selected)
        run(["cargo", "generate-lockfile", "--offline"], tree, trial)
        cmd = ["cargo", "test", "--release", "--lib", "--no-run", "--frozen"]
        run(cmd, tree, trial)
        observations = []
        for _ in range(4):
            ms, log = run(cmd, tree, trial)
            observations.append(dict(ms=ms, hits=log.count("rustc info cache hit"),
                                     misses=log.count("rustc info cache miss"),
                                     disabled=log.count("rustc info cache disabled")))
        cache = (tree / "target/.rustc_info.json").is_file()
        print(json.dumps(dict(mode=mode, toolchain=selected, cache=cache, runs=observations,
                              median_ms=median(r["ms"] for r in observations))), flush=True)
        if mode == "qualified" and (not cache or any(
                not r["hits"] or r["misses"] or r["disabled"] for r in observations)):
            raise RuntimeError("direct Cargo did not retain its compiler probe results")


def timing(exe, root, env, fixture=None, auto=False):
    # Each process exits before the next one starts. Alternate the order of
    # the two arms, with identical edits and independent target directories.
    tree = root / "timing"
    tree.mkdir()
    if fixture:
        update = itoa(tree, fixture)
        selection = ["--test", "test"]
    else:
        (tree / "Cargo.toml").write_text(
            '[package]\nname="tiny"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
            '[lib]\npath="lib.rs"\n')
        source = tree / "lib.rs"
        source.write_text("")
        run(["cargo", "generate-lockfile", "--offline"], tree, env)
        selection = ["--lib"]
    settings = dict(env, CARGO_INCREMENTAL="1")
    if auto:
        settings.pop("SKYFORGE_RUSTC_WORKERS")
    else:
        settings["SKYFORGE_PERSIST"] = "1"
    settings.pop("SKYFORGE_TRACE", None)
    selected = cargo(settings)
    times = [[], []]
    for edit in range(5):
        if fixture:
            update(edit)
        else:
            source.write_text(f"#[test] fn checked() {{ assert_eq!(std::hint::black_box({edit}), {edit}) }}")
        for arm in ((0, 1) if edit % 2 == 0 else (1, 0)):
            cmd = [(selected, exe)[arm], "test", "--release", "--frozen", *selection, "--no-run"]
            ms, _ = run(cmd, tree, settings)
            unchanged, _ = run(cmd, tree, settings)
            if fixture:
                verify_itoa(tree, settings, bool(arm))
            if edit:
                times[arm].append((ms, unchanged))
    for label, samples in zip(["cargo", "persistent"], times):
        print(label, "edit and unchanged ms", samples, "median", list(map(median, zip(*samples))))
    time.sleep(11)


def main():
    global FOLDER
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    for option in ("frontend-only", "foreground-only", "shared-only", "automatic-only", "session-only", "pin-only", "toolchain-only",
                   "probes-only", "timing"):
        group.add_argument("--" + option, action="store_true")
    parser.add_argument("--itoa", type=Path, help="local prepared itoa fixture for --timing")
    parser.add_argument("--auto", action="store_true", help="time automatic selection and default workers")
    parser.add_argument("--proxy", action="store_true", help="keep the normal PATH for rustup")
    parser.add_argument("--race", action="store_true", help="start both copies together with --shared-only")
    parser.add_argument("--require-linked-metadata", action="store_true")
    parser.add_argument("--early", action="store_true", help="publish the cold baseline before native link")
    parser.add_argument("--launcher", type=Path, help="use this prepared installation")
    args = parser.parse_args()
    if (args.itoa or args.auto or args.proxy) and not args.timing:
        parser.error("--itoa, --auto and --proxy require --timing")
    if args.race and not args.shared_only:
        parser.error("--race requires --shared-only")
    if args.require_linked_metadata and not args.shared_only:
        parser.error("--require-linked-metadata needs --shared-only")
    if args.early and not args.race:
        parser.error("--early requires --race")
    env = environment()
    if args.proxy:
        env["PATH"] = os.environ["PATH"]
    if args.launcher:
        FOLDER = args.launcher.resolve(strict=True).parent
    exe = args.launcher.resolve() if args.launcher else FOLDER / ("skyforge" + SUFFIX)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        if args.probes_only:
            return compiler_probes(root, env)
        if args.foreground_only:
            return foreground(exe, root, env)
        if args.shared_only:
            return shared(exe, root, env, args.race, args.early, args.require_linked_metadata)
        if args.pin_only:
            return pinned_driver(root, env)
        if args.toolchain_only:
            return toolchain(exe, root, env)
        if args.timing:
            fixture = args.itoa.resolve() if args.itoa else None
            return timing(exe, root, env, fixture, args.auto)
        if not args.session_only and not args.automatic_only:
            frontend(FOLDER / ("skyforge-rustc" + SUFFIX), root, env)
            checkout_probe(exe, root, env)
        if not args.frontend_only and not args.automatic_only:
            persistent(exe, root, env)
        if not args.frontend_only and not args.session_only:
            automatic(exe, root, env)
        if not (args.frontend_only or args.session_only or args.automatic_only):
            foreground(exe, root, env)
            shared(exe, root, env)
            pinned_driver(root, env)
            toolchain(exe, root, env)


if __name__ == "__main__":
    main()
