"""Check Linux debug sections, archive inputs and real cross-copy object reuse."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import tempfile

from check_persistent import FOLDER, environment, products, run
from compare import port
from profile_edit import limit_cpus, numbers


def check(root, exe, enabled):
    trees = [root / "copy a", root / "copy b"]
    home = root / "home"
    bin_dir = root / "bin"
    home.mkdir(parents=True)
    bin_dir.mkdir()
    env = environment()
    cc = shutil.which("cc", path=env["PATH"])
    if not cc:
        raise RuntimeError("requires the GNU C compiler")
    # Record exactly what the real linker driver is given. Keep using cc,
    # the same target and the same linker throughout this check.
    shim = bin_dir / "cc"
    shim.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$PWD/link-args" || exit 1\n'
                    f'exec {shlex.quote(cc)} "$@"\n')
    shim.chmod(0o700)
    env.setdefault("RUSTUP_HOME", str(Path.home() / ".rustup"))
    env.update(CARGO_HOME=str(home), HOME=str(home), SKYFORGE_COPIES=os.pathsep.join(map(str, trees)),
               SKYFORGE_SESSION_TRACE="1", SKYFORGE_PORT=str(port()), RUST_TEST_THREADS="1",
               CARGO_INCREMENTAL="1", PATH=str(bin_dir) + os.pathsep + env["PATH"])
    if not enabled:
        env["SKYFORGE_RELATIVE_ARCHIVES"] = "0"
    common = ''.join(
        f'mod m{i} {{ #[inline(never)] pub fn calc(x:u32)->u32 {{ x.wrapping_add({i}) }} }}\n'
        for i in range(24))
    calls = " + ".join(f"m{i}::calc(x)" for i in range(24))
    common += """
#[test] fn reads_dep() {
    let x = std::hint::black_box(5u32);
    let value = CALLS + stable_dep::read();
    assert_eq!(value.to_string(), std::fs::read_to_string("expected").unwrap());
}
""".replace("CALLS", calls)

    def dependency(tree, number, marker):
        (tree / "dep/pretty.py").write_text(f"# sf-visualizer-{marker}\n")
        (tree / "dep/lib.rs").write_text(
            '#![debugger_visualizer(gdb_script_file = "pretty.py")]\n'
            f'#[inline(never)] pub fn read() -> u32 {{ {number} }}\n')
        (tree / "expected").write_text(str(sum(range(5, 29)) + number))

    for tree in trees:
        (tree / "dep").mkdir(parents=True)
        (tree / "Cargo.toml").write_text(
            '[package]\nname="archive_user"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
            '[lib]\npath="lib.rs"\n[profile.release]\ndebug=1\ncodegen-units=16\n'
            '[dependencies]\nstable_dep={path="dep"}\n')
        (tree / "dep/Cargo.toml").write_text(
            '[package]\nname="stable_dep"\nversion="0.1.0"\nedition="2021"\n[lib]\npath="lib.rs"\n')
        (tree / "lib.rs").write_text(common)
        dependency(tree, 10, "alpha")
        run(["cargo", "generate-lockfile", "--offline"], tree, env)

    cmd = [exe, "share", "test", "--release", "--lib", "--frozen", "--no-run"]
    digests = {}
    baseline = {}
    peer = None
    marker = "alpha"
    try:
        for step in ("producer", "peer", "library", "visualizer", "private", "unchanged"):
            idx = int(step not in ("producer", "unchanged"))
            tree = trees[idx]
            if step == "library":
                dependency(tree, 41, "alpha")
            elif step == "visualizer":
                marker = "bravo"
                dependency(tree, 41, marker)
            elif step == "private":
                (tree / "lib.rs").write_text(common + """
#[test] fn paths() {
    assert_eq!(std::path::Path::new(env!("CARGO_MANIFEST_DIR")), std::env::current_dir().unwrap());
    assert_eq!(file!(), "lib.rs");
    assert_eq!(include_str!("expected"), std::fs::read_to_string("expected").unwrap());
}
""")
            elif step == "unchanged":
                marker = "alpha"
            record = tree / "link-args"
            record.unlink(missing_ok=True)
            ms, log = run(cmd, tree, env)
            if step != "unchanged":
                assert bool(numbers(log, "original_archives")) == enabled, log[-1350:]
                if enabled:
                    assert numbers(log, "original_archives")[-1] >= 1, log[-1350:]
                archive, = [Path(arg) for arg in record.read_text().splitlines()
                            if Path(arg).name.startswith("libstable_dep-") and arg.endswith(".rlib")]
                assert archive.is_file() and archive.is_absolute() and archive.is_relative_to(tree), archive
            else:
                assert not record.exists()
            binary, = [p for p in (tree / "target").rglob("archive_user-*")
                       if p.is_file() and p.parent.name in ("deps", "out") and os.access(p, os.X_OK)]
            image = binary.read_bytes()
            digest = hashlib.sha256(image).hexdigest()
            digests[step] = digest
            assert f"sf-visualizer-{marker}".encode() in image, (marker, binary)
            if marker == "bravo":
                assert b"sf-visualizer-alpha" not in image
            count = 2 if step == "private" else 1
            run([binary], tree, env, required_stdout=f"test result: ok. {count} passed")
            unit, = home.glob("skyforge/v3/copies-*/unit-*/base-cwd-v1/archive_user-*")
            pinned = products(unit, metadata=True)
            if not baseline:
                baseline = pinned
            assert baseline == pinned
            histories = set(unit.parent.parent.glob("tree-*.cwd-v1"))
            if step == "producer":
                initial, = histories
            if step == "peer":
                peer, = histories - {initial}
                assert numbers(log, "previous_products")[-1] >= 16, log[-1500:]
            current = products((peer if idx else initial) / unit.name)
            objects = [name for name in current if name.endswith(".o")]
            linked = sum(current[name] == pinned.get(name) for name in objects)
            if enabled and step in ("peer", "library"):
                assert linked == len(objects) == 16, (linked, len(objects), log[-1500:])
            if step == "visualizer":
                assert linked == 0
            if step in ("peer", "unchanged"):
                assert digest == digests["producer"]
            print(json.dumps(dict(relative=enabled, case=step, objects=len(objects), linked=linked,
                                  verified=True, binary=digest, ms=ms,
                                  previous=numbers(log, "previous_products")[-1:],
                                  original_archives=numbers(log, "original_archives")[-1:])), flush=True)
        if enabled:
            # CrateInfo also stores archive paths separately for the LTO
            # reader. It needs the original paths before the final link.
            settings = dict(env, CARGO_PROFILE_RELEASE_LTO="thin")
            record = trees[0] / "link-args"
            record.unlink(missing_ok=True)
            ms, log = run(cmd, trees[0], settings, timeout=120)
            assert record.is_file() and "original_archives=" not in log, log[-1200:]
            args = record.read_text().splitlines()
            output = Path(args[args.index("-o") + 1])
            output = trees[0] / output
            assert output.resolve().is_relative_to(trees[0])
            run([output], trees[0], settings, required_stdout="test result: ok. 1 passed")
            print(json.dumps(dict(case="cross_crate_lto", relative=False, verified=True, ms=ms,
                                  original_archives=[])), flush=True)
    finally:
        run([exe, "session", "shutdown"], trees[0], env, required_stdout="skipped 0 busy")
    return digests


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path, default=FOLDER / "skyforge")
    parser.add_argument("--cpus", type=int, nargs="+")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("requires the prepared Linux compiler")
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        # The path test deliberately embeds CARGO_MANIFEST_DIR. Use the
        # exact same paths twice, with fresh private histories and targets.
        trial = root / "trial"
        launcher = args.launcher.resolve(strict=True)
        control = check(trial, launcher, False)
        assert trial.resolve() == trial and trial.parent == root
        trial.rename(root / "saved")
        candidate = check(trial, launcher, True)
        assert control == candidate, "different final ELF for matching archive inputs"
