"""Test ThinLocal grouping of cross-crate generic instances with a single caller unit."""
import argparse
import json
from pathlib import Path
import tempfile

from check_persistent import FOLDER, SUFFIX, cargo, environment, products, run
from profile_edit import limit_cpus, numbers


def check(driver, root, adaptive):
    env = dict(environment(), CARGO_PRIMARY_PACKAGE="1", SKYFORGE_SESSION_DRIVER="1",
               SKYFORGE_BACKEND_JOBS="1", SKYFORGE_CGU_GROUPS="auto" if adaptive else "imports")
    rustc = cargo(env).with_name("rustc" + SUFFIX)
    library = [rustc, "--crate-name", "upstream", "--crate-type=rlib", "upstream.rs",
               "--edition=2021", "-Copt-level=3", "-Cmetadata=api"]
    command = [driver, "--test", "test.rs", "--crate-name", "consumer", "--edition=2021",
               "--extern", "upstream=libupstream.rlib", "-Copt-level=3", "-Ccodegen-units=16",
               "-Cincremental=incremental", "-Cmetadata=consumer"]
    previous = {}
    variants = ("one", "local", "upstream", "retained", "two", "two", "one", "asm", "never", "abi", "revert")
    for i, case in enumerate(variants):
        extra = 3 if case == "abi" else 0
        parameter = ", delta: u64" if extra else ""
        argument = ", 3" if extra else ""
        add = " + delta" if extra else ""
        value = 0 if case in ("local", "revert") else 2 if case == "retained" else i
        local = 1 if case in ("local", "retained") else 0
        attr = "#[inline(never)]" if case == "never" else ""
        (root / "upstream.rs").write_text(f"""
{attr}
pub fn convert<T: Into<u64>>(n: T{parameter}) -> u64 {{
    std::hint::black_box(n.into()) + {value}{add}
}}
""", encoding="utf-8")
        run(library, root, env)
        second = ""
        call = "0"
        if case == "two":
            second = """
mod second {
    #[inline(never)]
    pub fn call(x: u8) -> u64 { upstream::convert(x) }
}
"""
            call = "second::call(x)"
        assembly = 'unsafe { std::arch::asm!("nop"); }' if case == "asm" else ""
        (root / "test.rs").write_text(f"""
{second}
#[inline(never)]
fn first(x: u8) -> u64 {{
    {assembly}
    upstream::convert(x{argument}) + upstream::convert(u16::from(x){argument})
}}
#[test]
fn checked() {{
    let x = std::hint::black_box(7u8);
    let expected = std::env::var("EXPECTED").unwrap().parse::<u64>().unwrap();
    assert_eq!(first(x) + {call} + {local}, expected);
}}
""", encoding="utf-8")
        ms, log = run(command, root, env)
        want = (7 + value + extra) * (3 if case == "two" else 2) + local
        run([root / ("consumer" + SUFFIX)], root, dict(env, EXPECTED=str(want)),
            required_stdout="test result: ok. 1 passed")
        merged = numbers(log, "merged_instances")
        crate, = (root / "incremental").glob("consumer-*")
        native = {k: v for k, v in products(crate).items() if k.endswith(".o")}
        dirty = sum(v != previous.get(k) for k, v in native.items())
        kept = sum(numbers(log, "kept_import"))
        print(json.dumps(dict(step=i, case=case, merged=merged, objects=len(native), kept=kept, adaptive=adaptive,
                              dirty=dirty, ms=ms)), flush=True)
        assert len(native) <= 16
        skip = case in ("two", "asm", "never") or (adaptive and i <= 1)
        assert merged == ([] if skip else [2]), log
        if adaptive and case == "retained":
            assert kept == 1, log
        if case == "upstream":
            assert dirty == 1, dirty
        previous = native


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adaptive", action="store_true", help="wait for a changed dependency")
    parser.add_argument("--driver", type=Path, default=FOLDER / ("skyforge-rustc" + SUFFIX))
    parser.add_argument("--cpus", type=int, nargs="+")
    options = parser.parse_args()
    limit_cpus(options.cpus)
    with tempfile.TemporaryDirectory() as temp:
        check(options.driver.resolve(strict=True), Path(temp), options.adaptive)
