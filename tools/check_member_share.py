"""Check cross-copy reuse when the Cargo workspace is below the checkout root."""
import argparse
import os
from pathlib import Path
import re
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, environment, products, run
from compare import port


def check(root, launcher, slots):
    trees = [root / "copy a", root / "copy b"]
    home = root / "h"
    env = dict(environment(), CARGO_HOME=str(home), SKYFORGE_COPIES=os.pathsep.join(map(str, trees)),
               SKYFORGE_PORT=str(port()), SKYFORGE_SESSION_TRACE="1", SKYFORGE_BACKEND_JOBS="1",
               RUST_TEST_THREADS="1")
    if os.name == "nt":
        env["LOCALAPPDATA"] = str(root / "local")
    if slots:
        env["SKYFORGE_DEVELOPMENT"] = "slots"
    cmd = [launcher, "share", "test", "--frozen", "--release", "--lib", "--no-run"]
    source = "".join(f"mod m{i} {{ #[inline(never)] pub fn f(x:u32)->u32 {{ x+{i} }} }}\n"
                     for i in range(24))
    calls = "+".join(f"m{i}::f(x)" for i in range(24))
    source += r'''
include!(env!("ROOT_SOURCE"));
#[test] fn member() {
    use std::path::Path;
    assert_eq!(std::env::current_dir().unwrap(), Path::new(env!("CARGO_MANIFEST_DIR")));
    assert_eq!(file!().replace('\\', "/"), "crates/probe/src/lib.rs");
    assert_eq!(Path::new(ROOT_PATH), Path::new("/skyforge/src/origin.rs"));
    assert_eq!(env!("COPY_ID"), std::env::var("COPY_ID").unwrap());
    let expected = std::fs::read_to_string("src/value").unwrap();
    assert_eq!(include_str!("value"), expected);
    assert_eq!(include_bytes!("value"), expected.as_bytes());
    assert_eq!(changed().to_string(), expected);
    let x = std::hint::black_box(1);
    assert_eq!(CALLS, 300);
}
'''.replace("CALLS", calls)
    baseline = None
    histories = {}
    for step, route in enumerate(["producer", "baseline", "private", "private"]):
        index = step % 2
        repo = trees[index]
        ws = repo / "rust"
        pkg = ws / "crates/probe"
        settings = dict(env, ROOT_SOURCE=str(repo / "origin.rs"), COPY_ID=str(index))
        if step < 2:
            (pkg / "src").mkdir(parents=True)
            (repo / "origin.rs").write_text("const ROOT_PATH: &str = file!();")
            (ws / "Cargo.toml").write_text('[workspace]\nmembers=["crates/probe"]\nresolver="2"\n'
                                           '[profile.release]\ncodegen-units=16\n')
            (pkg / "Cargo.toml").write_text('[package]\nname="probe"\nversion="0.1.0"\nedition="2021"\n')
        value = 70 + step
        (pkg / "src/value").write_text(str(value))
        (pkg / "src/lib.rs").write_text(source + f"fn changed() -> u32 {{ {value} }}\n")
        if step < 2:
            run(["cargo", "generate-lockfile", "--offline"], pkg, settings)
        ms, log = run(cmd, pkg, settings)
        match = re.search(r"skyforge: (?:candidate|cold) (.+) source=" + route, log)
        assert match and "session cycle=" in log, log
        if slots:
            assert "stage_reserved=1" in log and "matching=" in log, log
        private = Path(match[1])
        histories.setdefault(index, private)
        assert histories[index] == private and len(set(histories.values())) == len(histories)
        unit, = home.glob("skyforge/v3/copies-*/unit-*")
        assert private.parent == unit and private.name.endswith(".cwd-v1"), (
            private, unit, [str(p.relative_to(repo)) for p in (repo / "target/skyforge").rglob("*")
                            if p.is_dir() or p.suffix == SUFFIX and p.name.startswith("probe-")][:20],
            [line for line in log.splitlines() if "skyforge:" in line][:15])
        base, = (unit / "base-cwd-v1").glob("probe-*")
        if baseline is None:
            baseline = products(base)
        assert products(base) == baseline
        crate, = private.glob("probe-*")
        kept = sum(k.endswith(".o") and baseline.get(k) == v for k, v in products(crate).items())
        assert kept > 0, log
        images = (repo / "target/skyforge").glob("*/s-*/release/**/probe-*")
        image, = (p for p in images if p.is_file() and p.suffix == SUFFIX
                  and p.parent.name in ("deps", "out"))
        run([image], pkg, settings, required_stdout="test result: ok. 1 passed")
        print(route, index, ms, "ms, retained objects", kept, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path, default=FOLDER / ("skyforge" + SUFFIX))
    parser.add_argument("--slots", action="store_true", help="also require the MSVC slot journal")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        try:
            check(Path(tmp).resolve(), args.launcher.resolve(), args.slots)
        finally:
            if os.name == "nt":
                time.sleep(11)  # Idle compiler workers release Windows file handles.
