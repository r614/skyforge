"""Check cargo clean, copied targets, session shutdown and explicit reset."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, environment, run
from compare import port
from profile_edit import limit_cpus


def check(root, launcher, slots):
    home = root / "home"
    home.mkdir()
    state = home / ".skyforge/sessions-v2"
    shutdown = [launcher, "session", "shutdown"]
    trees = (root / "one", root / "two")
    settings = dict(environment(), CARGO_HOME=str(root / "cargo"), CARGO_INCREMENTAL="1",
                    SKYFORGE_SESSION_TRACE="1", SKYFORGE_PORT=str(port()),
                    SKYFORGE_COPIES=os.pathsep.join(map(str, trees)), RUST_TEST_THREADS="1",
                    SKYFORGE_BACKEND_JOBS="1")
    settings.pop("CARGO_BUILD_BUILD_DIR", None)
    settings.pop("CARGO_BUILD_TARGET_DIR", None)
    if slots:
        settings.update(SKYFORGE_DEVELOPMENT="slots", SKYFORGE_RESUME_LINK="1")
    settings.setdefault("RUSTUP_HOME", str(Path.home() / ".rustup"))
    settings["LOCALAPPDATA" if os.name == "nt" else "HOME"] = str(home)
    cmd = [launcher, "share", "test", "--release", "--lib", "--frozen"]

    def cargo(tree, action):
        # Keep both paths under this particular disposable tree even if
        # an outer Cargo config specifies a separate build.build-dir.
        target = (tree / "target").resolve()
        if target.parent != tree or tree.parent != root or target.name != "target":
            raise RuntimeError("expected the disposable Cargo target")
        env = dict(settings, CARGO_BUILD_BUILD_DIR=str(target))
        run(["cargo", action, "--frozen", "--target-dir", target], tree, env)
        if action == "clean" and target.exists():
            raise RuntimeError("expected an empty target after cargo clean")

    for i, tree in enumerate(trees):
        tree.mkdir()
        (tree / "Cargo.toml").write_text(
            '[package]\nname="sf_clean"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
            '[lib]\npath="lib.rs"\n[profile.release]\ncodegen-units=4\n')
        (tree / "lib.rs").write_text(
            '#[test] fn local() { assert_eq!(include_str!("value"),'
            ' std::fs::read_to_string("value").unwrap()); }\n')
        (tree / "value").write_text(str(i))
        run(["cargo", "generate-lockfile", "--offline"], tree, settings)
        # Create the ordinary target with Cargo's own CACHEDIR.TAG.
        cargo(tree, "check")

    def build(tree, kind):
        ms, log = run(cmd, tree, settings, required_stdout="test result: ok. 1 passed")
        resumed = "resumed prepared session" in log
        hit = "graph_hit=1" in log
        owners = list((tree / "target/skyforge").glob("*/s-*/.skyforge-owner"))
        if slots and not any((tree / "target/skyforge/skyforge-dev").glob("**/sf_clean-*.ilk")):
            raise RuntimeError("MSVC development link did not create a database")
        invalidated = "graph invalidated" in log
        if (resumed != (kind not in ("prime", "peer", "restart", "after_reset"))
                or hit != (kind in ("unchanged", "recheck", "edit"))
                or invalidated != (kind in ("clean", "foreign")) or len(owners) != 1):
            raise RuntimeError(f"unexpected graph transition on {kind}: {log[-1600:]}")
        print(json.dumps(dict(kind=kind, slots=slots, resumed=resumed, graph_hit=hit, invalidated=invalidated,
                              verified=True, diagnostic_ms=ms)), flush=True)
        return owners[0]

    a, b = trees
    try:
        owner_a = build(a, "prime")
        stamp = owner_a.read_bytes()
        owner_b = build(b, "peer")
        assert len(stamp) == 32 and stamp != owner_b.read_bytes()
        build(a, "unchanged")
        cargo(a, "clean")
        cargo(a, "check")
        recovered = build(a, "clean")
        assert recovered == owner_a and recovered.read_bytes() == stamp
        build(a, "recheck")
        # A's sources predate B's compile. Cargo can accept B's copied
        # fingerprints as fresh, but the included value in B is different.
        before = owner_a.stat()
        cargo(a, "clean")
        shutil.copytree(b / "target", a / "target")
        assert owner_a.read_bytes() == owner_b.read_bytes()
        os.utime(owner_a, ns=(before.st_atime_ns, before.st_mtime_ns))
        build(a, "foreign")
        # The new Workspace must leave B's tree alone and get a private one.
        assert len(list(owner_a.parent.parent.glob("*/release"))) == 2
        (a / "value").write_text("2")
        build(a, "edit")
        assert owner_a.read_bytes() == owner_b.read_bytes()
        # Affect only this probe's disposable profile. Both copies are
        # idle. The optional link histories must survive this shutdown.
        ms, _ = run(shutdown, a, settings, required_stdout="closed 2 idle sessions, skipped 0")
        assert not any(state.glob("*/alive"))
        assert owner_a.read_bytes() == owner_b.read_bytes()
        print(json.dumps(dict(kind="shutdown", closed=2, slots=slots, diagnostic_ms=ms)), flush=True)
        (a / "value").write_text("3")
        build(a, "restart")

        # The reset command only forgets saved session state. The foreign
        # owner's tree, our own private outputs and compiler objects stay put.
        def outputs():
            files = [p for p in (a / "target/skyforge").rglob("sf_clean-*" + SUFFIX)
                     if p.is_file() and p.parent.name in ("deps", "out") and os.access(p, os.X_OK)]
            if slots:
                files.extend((a / "target/skyforge").rglob("sf_clean-*.ilk"))
            objects = list((root / "cargo/skyforge").rglob("*.o"))
            if not files or not objects:
                raise RuntimeError("expected a test image and incremental objects")
            snapshot = {}
            for path in files + objects:
                meta = path.stat()
                with path.open("rb") as stream:
                    snapshot[path] = (meta.st_ino, meta.st_size, meta.st_mtime_ns,
                                      hashlib.file_digest(stream, "sha256").digest())
            return snapshot

        original = outputs()
        reset = [launcher, "session", "reset"]
        ms, _ = run(reset, a, settings, required_stdout="closed 1 idle sessions, skipped 0")
        assert not any(state.glob("*/alive"))
        run(reset, a, settings, required_stdout="closed 0 idle sessions, skipped 0")
        assert outputs() == original and owner_a.read_bytes() == owner_b.read_bytes()
        assert all(p.read_bytes() == b"SFLINK05" for p in state.glob("links-*.sfl"))
        print(json.dumps(dict(kind="reset", closed=1, slots=slots, unchanged_files=len(original),
                              bytes_checked=True, diagnostic_ms=ms)), flush=True)
        (a / "value").write_text("4")
        build(a, "after_reset")
        run(shutdown, a, settings, required_stdout="closed 1 idle sessions, skipped 0")
        run(shutdown, a, settings, required_stdout="closed 0 idle sessions, skipped 0")
    finally:
        deadline = time.monotonic() + 16
        while any(state.glob("*/alive")) and time.monotonic() < deadline:
            time.sleep(.1)
        assert not any(state.glob("*/alive"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path, default=FOLDER / ("skyforge" + SUFFIX))
    parser.add_argument("--cpus", type=int, nargs="+")
    parser.add_argument("--slots", action="store_true", help="use the MSVC development linker")
    args = parser.parse_args()
    if args.slots and (os.name != "nt" or not args.launcher.with_name("skyforge-native-session-v1").is_file()):
        parser.error("--slots requires a prepared MSVC bitcode launcher")
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        check(Path(tmp).resolve(), args.launcher.resolve(strict=True), args.slots)
