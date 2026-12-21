"""Serial correctness and timing probes. No network, benchmark suites or project edits."""
import os
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
import sys
import tempfile
import time

from rustc import ROOT, STABLE, SUFFIX


def run(cmd, cwd, env, success=True):
    start = time.monotonic()
    result = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=60)
    ms = round(1000 * (time.monotonic() - start))
    if (result.returncode == 0) != success:
        raise RuntimeError(f"{cmd}: {result.stdout[-500:]} {result.stderr[-1800:]}")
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


def timing(exe, root, env, fixture=None):
    # Each process exits before the next one starts. Alternate the order of
    # the two arms, with identical edits and independent target directories.
    tree = root / "timing"
    tree.mkdir()
    if fixture:
        import scaling
        _, project, original, trees = scaling.load(fixture, scaling.environment(fixture))
        assert project == scaling.oss.PROJECTS["itoa"]
        for name in ("Cargo.toml", "Cargo.lock", "skyforge.expected"):
            shutil.copyfile(trees[0] / name, tree / name)
        for name in ("src", "tests"):
            shutil.copytree(trees[0] / name, tree / name)
        selection = ["--test", "test"]
    else:
        (tree / "Cargo.toml").write_text(
            '[package]\nname="tiny"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
            '[lib]\npath="lib.rs"\n')
        source = tree / "lib.rs"
        source.write_text("")
        run(["cargo", "generate-lockfile", "--offline"], tree, env)
        selection = ["--lib"]
    settings = dict(env, SKYFORGE_PERSIST="1", CARGO_INCREMENTAL="1")
    settings.pop("SKYFORGE_TRACE", None)
    times = [[], []]
    for edit in range(5):
        if fixture:
            scaling.edit(tree, project, original, f"{edit + 1000:06x}")
        else:
            source.write_text(f"#[test] fn checked() {{ assert_eq!(std::hint::black_box({edit}), {edit}) }}")
        for arm in ((0, 1) if edit % 2 == 0 else (1, 0)):
            cmd = [("cargo", exe)[arm], "test", "--release", "--frozen", *selection, "--no-run"]
            ms, _ = run(cmd, tree, settings)
            unchanged, _ = run(cmd, tree, settings)
            if fixture:
                binaries = [p for p in (tree / "target").rglob("test-*" + SUFFIX)
                            if p.is_file() and os.access(p, os.X_OK)
                            and p.parent.name in ("deps", "out")
                            and ("skyforge-session" in str(p)) == bool(arm)]
                assert len(binaries) == 1, binaries
                run([binaries[0], "--test-threads=1"], tree, settings)
            if edit:
                times[arm].append((ms, unchanged))
    for label, samples in zip(["cargo", "persistent"], times):
        print(label, "edit and unchanged ms", samples, "median", list(map(median, zip(*samples))))
    time.sleep(11)


if __name__ == "__main__":
    folder = ROOT / "target" / ("partition" if SUFFIX else "experiment") / "release"
    rustc = Path(subprocess.check_output(
        ["rustup", "which", "--toolchain", STABLE, "rustc"], text=True).strip())
    env = dict(os.environ, RUSTUP_TOOLCHAIN=STABLE, SKYFORGE_TRACE="1",
               CARGO_BUILD_JOBS="1", SKYFORGE_JOBS="1", SKYFORGE_RUSTC_WORKERS="1")
    for key in ("RUSTC", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_TARGET_DIR",
                "RUSTC_BOOTSTRAP", "CARGO", "SKYFORGE_SEMANTIC_DIR"):
        env.pop(key, None)
    env["PATH"] = str(rustc.parent) + os.pathsep + env["PATH"]
    env["LD_LIBRARY_PATH"] = str(rustc.parent.parent / "lib") + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        if "--timing" in sys.argv:
            fixture = Path(sys.argv[sys.argv.index("--itoa")+1]).resolve() if "--itoa" in sys.argv else None
            timing(folder / ("skyforge" + SUFFIX), Path(tmp), env, fixture)
            sys.exit(0)
        if "--session-only" not in sys.argv:
            frontend(folder / ("skyforge-rustc" + SUFFIX), Path(tmp), env)
            checkout_probe(folder / ("skyforge" + SUFFIX), Path(tmp), env)
        if "--frontend-only" not in sys.argv:
            persistent(folder / ("skyforge" + SUFFIX), Path(tmp), env)
