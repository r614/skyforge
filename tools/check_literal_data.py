"""Exercise the opt-in generic literal experiment with stock rustc consumers."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, cargo, environment, products, run
from compare import port
from profile_edit import limit_cpus, numbers


SOURCE = r"""
#![deny(warnings, unsafe_code, unused_qualifications)]
#![no_std]
pub const ORIGIN: &str = file!();
pub fn choose<T: Copy>(_: T, n: u8) -> &'static str {
    if n == 0 { return TOKEN; }
    match n {
        1 => r#"literal \ string"#,
        _ => "line\nbreak",
    }
}

pub struct Item;
impl Item {
    pub fn method<T>(_: T) -> &'static str { "other" }
}
pub const fn fixed<T: Copy>(_: T) -> &'static str { "constant" }
pub fn from_macro<T>(_: T) -> &'static str { concat!("a", "b") }
pub fn nested<T>(_: T) -> &'static str { (|| "closure")() }
pub fn identity<T>(_: T, p: &str) -> &str { p }
pub fn nongeneric() -> &'static str { "single" }
pub fn included<T>(_: T) -> &'static str { include_str!("input") }
pub fn bytes<T>(_: T, first: bool) -> &'static [u8] {
    if first { BYTES } else { br#"raw\bytes"# }
}
pub fn exact_array<T>(_: T) -> &'static [u8; 4] { b"left" }
pub fn read_bytes<T>(_: T) -> &'static [u8] { include_bytes!("input") }
pub fn same_name<const __SKYFORGE_TEXT: usize>() -> &'static str { "constant" }
pub fn place<T>(_: T) -> (&'static str, u32, u32) { (file!(), line!(), column!()) }
"""
CONSUMER = r"""
fn main() {
    let expected = std::fs::read_to_string("expected").unwrap();
    assert_eq!(api::choose(1u8, 0), expected);
    assert_eq!(api::choose(0u128, 0), expected);
    assert_eq!(api::choose(false, 1), r#"literal \ string"#);
    assert_eq!(api::choose(false, 2), "line\nbreak");
    assert_eq!(api::Item::method(0), "other");
    const K: &str = api::fixed(3);
    assert_eq!(K, "constant");
    assert_eq!(api::from_macro(true), "ab");
    assert_eq!(api::nested(2), "closure");
    assert_eq!(api::identity(1, "borrowed"), "borrowed");
    assert_eq!(api::nongeneric(), "single");
    assert_eq!(api::included(3), "included");
    assert_eq!(api::ORIGIN, "api.rs");
    let want = std::fs::read("expected_bytes").unwrap();
    assert_eq!(api::bytes(false, true), want);
    assert_eq!(api::bytes(u32::MAX, true), want);
    assert_eq!(api::bytes(1u8, false), br#"raw\bytes"#);
    assert_eq!(api::exact_array(true), b"left");
    assert_eq!(api::read_bytes('a'), b"included");
    assert_eq!(api::same_name::<12>(), "constant");
    let (file, line, column) = api::place(1u8);
    assert_eq!(file, "api.rs");
    let source = std::fs::read_to_string(file).unwrap();
    let marker = source.lines().nth(line as usize - 1).unwrap();
    assert!(marker[column as usize - 1..].starts_with("column!()"));
}
"""


def direct(root, driver, env):
    rustc = cargo(env).with_name("rustc" + SUFFIX)
    settings = dict(env, SKYFORGE_LITERAL_DATA="1", SKYFORGE_BACKEND_JOBS="1",
                    SKYFORGE_SESSION_DRIVER="1")
    base = [driver, "api.rs", "--edition=2021", "--crate-type=rlib",
            "-Copt-level=3", "-Cincremental=library", "-Cmetadata=api"]
    marked = [*base[:-1], "-Cmetadata=skyforge_literal_data_v2", "-Cmetadata=0123456789abcdef"]
    source = root / "api.rs"
    (root / "input").write_text("included", encoding="utf-8")
    (root / "consumer.rs").write_text(CONSUMER, encoding="utf-8")
    def edit(literal, byte_literal='b"first"'):
        source.write_text(SOURCE.replace("TOKEN", literal).replace("BYTES", byte_literal), encoding="utf-8")
    edit('"first"')
    # An environment setting without Cargo's tracked marker is insufficient.
    _, plain = run(base, root, settings)
    assert not numbers(plain, "returned_literals"), plain
    for args in [marked[:-1], [*marked[:-1], "-Cmetadata=api"], [*marked, "-Cmetadata=extra"],
                 [*marked[:-2], "-Cmetadata=skyforge_literal_data_v1", marked[-1]]]:
        _, plain = run(args, root, settings)
        assert not numbers(plain, "returned_literals"), plain
    _, fixed = run(marked, root, dict(settings, SKYFORGE_LITERAL_DATA="0"))
    assert numbers(fixed, "returned_literals") == [7], fixed
    history = {}
    for i, (literal, value, byte_literal, byte_value) in enumerate([
        ('"first"', "first", 'b"first"', b"first"),
        ('"other"', "other", 'b"first"', b"first"),
        ('"other"', "other", 'b"other"', b"other"),
        ('""', "", 'b""', b""),
        ('r#"λ text"#', "λ text", r'b"\x00\xff"', b"\x00\xff"),
        ('"escaped\\tline"', "escaped\tline", 'br#"raw"#', b"raw"),
        ('"first"', "first", 'b"first"', b"first"),
    ]):
        edit(literal, byte_literal)
        (root / "expected").write_bytes(value.encode())
        (root / "expected_bytes").write_bytes(byte_value)
        _, log = run(marked, root, settings)
        assert numbers(log, "returned_literals") == [7], log
        run([rustc, "consumer.rs", "--edition=2021", "-Cincremental=consumer-inc",
             "-Copt-level=3", "--extern", "api=libapi.rlib"], root, env)
        run([root / ("consumer" + SUFFIX)], root, env)
        crate, = (root / "consumer-inc").glob("consumer-*")
        current = {k: v for k, v in products(crate).items() if k.endswith(".o")}
        same = sum(v == history.get(k) for k, v in current.items())
        print(json.dumps(dict(case="stock_consumer", step=i, objects=len(current), retained=same)))
        assert current
        if i in (1, 2):
            assert same == len(current), "unexpected reoptimization after a data-only edit"
        history = current
    for change, data, code in [("7", 'b"byte"', "E0308"), ("NOT_DEFINED", 'b""', "E0425"),
                               ('"text"', '"bad"', "E0308")]:
        edit(change, data)
        for cmd in (marked, [rustc, "api.rs", "--edition=2021", "--crate-type=rlib"]):
            _, err = run(cmd, root, settings, success=False)
            assert code in err, err
    print(json.dumps(dict(case="diagnostics", type_error=True, missing_name=True)))



RANGES = """
#![no_std]
#![deny(warnings, unsafe_code, unused_qualifications)]
pub fn window<T>(_: T, input: &str) -> &str { &input[LO..HI] }
pub fn bytes<T>(_: T, b: &[u8]) -> &[u8] {
    if b.len() > 7 { return &b[LO..HI]; }
    b
}
pub fn array<T>(a: &[T]) -> &[T] { &a[LO..HI] }
pub fn inclusive<T>(_: T, b: &str) -> &str { &b[0..=5] }
pub fn computed<T>(_: T, b: &str, n: usize) -> &str { &b[n..n+4] }
pub struct Custom(pub &'static str);
impl core::ops::Index<core::ops::Range<i32>> for Custom {
    type Output = str;
    fn index(&self, r: core::ops::Range<i32>) -> &str {
        &self.0[r.start as usize+1..r.end as usize+1]
    }
}
pub fn unusual<T>(_: T, v: &Custom) -> &str { &v[CUSTOM..6] }
"""

RANGE_CONSUMER = """
fn main() {
    let input = "0123456789";
    let start: usize = std::env::args().nth(1).unwrap().parse().unwrap();
    let custom: usize = std::env::args().nth(2).unwrap().parse().unwrap();
    let end = start + 6;
    let expected = &input[start..end];
    assert_eq!(api::window('a', input), expected);
    assert_eq!(api::window(42u16, input), expected);
    assert_eq!(api::bytes((), input.as_bytes()), expected.as_bytes());
    assert_eq!(api::bytes((), b"short"), b"short");
    let words = [10u16, 90, 60, 50, 1, 0, 8, 9, 10];
    assert_eq!(api::array(&words), &words[start..end]);
    assert_eq!(api::unusual(0, &api::Custom(input)), &input[custom+1..7]);
    assert_eq!(api::inclusive((), input), "012345");
    assert_eq!(api::computed((), input, start), &input[start..start+4]);
    // An invalid range still panics at the actual indexing expression.
    std::panic::set_hook(Box::new(|info| {
        let location = info.location().unwrap();
        let source = std::fs::read_to_string(location.file()).unwrap();
        let line = source.lines().nth(location.line() as usize - 1).unwrap();
        assert!(line.contains("pub fn window"));
    }));
    assert!(std::panic::catch_unwind(|| api::window(false, "a")).is_err());
}
"""


def ranges(tree, driver, env):
    tree.mkdir()
    rustc = cargo(env).with_name("rustc" + SUFFIX)
    flags = ["api.rs", "--edition=2021", "--crate-type=rlib", "-Copt-level=3"]
    cmd = [driver, *flags, "-Cincremental=library",
           "-Cmetadata=skyforge_literal_data_v2", "-Cmetadata=0123456789abcdef"]
    settings = dict(env, SKYFORGE_BACKEND_JOBS="1", SKYFORGE_SESSION_DRIVER="1")
    source = tree / "api.rs"
    (tree / "consumer.rs").write_text(RANGE_CONSUMER)
    history = {}
    for step, (start, custom) in enumerate(((0, 0), (1, 0), (2, 0), (0, 0), (0, 1))):
        body = RANGES.replace("LO", str(start)).replace("HI", str(start + 6)).replace("CUSTOM", str(custom))
        source.write_text(body)
        _, log = run(cmd, tree, settings)
        lifted = sum(numbers(log, "typed_ranges"))
        if step == 0:
            # Only window, bytes and array. The custom i32 indexer still
            # infers i32 at the original unsuffixed endpoints.
            assert lifted == 3, log
        run([rustc, "consumer.rs", "--edition=2021", "-Cincremental=consumer-inc",
             "-Copt-level=3", "--extern", "api=libapi.rlib"], tree, env)
        run([tree / ("consumer" + SUFFIX), str(start), str(custom)], tree, env)
        crate, = (tree / "consumer-inc").glob("consumer-*")
        current = {k: v for k, v in products(crate).items() if k.endswith(".o")}
        retained = sum(v == history.get(k) for k, v in current.items())
        assert current
        if step in (1, 2, 3):
            assert retained == len(current), (step, retained, len(current))
        print(json.dumps(dict(case="typed_range", step=step, typed_ranges=lifted,
                              objects=len(current), retained=retained, custom_start=custom)))
        history = current
    source.write_text(body.replace("v[1..6]", "v[1usize..6usize]"))
    for compiler in (cmd, [rustc, *flags]):
        _, log = run(compiler, tree, settings, success=False)
        assert "E0308" in log or "E0277" in log, log
    print(json.dumps(dict(case="index_type_error", checked=True)))


def session(root, launcher, env):
    root.mkdir()
    (root / "src").mkdir()
    (root / "tests").mkdir()
    (root / ".cargo").mkdir()
    (root / ".cargo/config.toml").write_text("[build]\njobs = 1\n")
    (root / "Cargo.toml").write_text('[package]\nname="small"\nversion="1.0.0"\nedition="2021"\n[workspace]\n')
    (root / "tests/reads.rs").write_text("""
        #[test] fn check() {
            let want = std::fs::read_to_string("expected").unwrap();
            assert_eq!(small::text(1u8), want);
            assert_eq!(small::text(1u16), want);
            assert_eq!(small::scalar::<()>(0x77, 0x34), 0x43);
        }
    """)
    env = dict(env, CARGO_HOME=str(root / "home"), SKYFORGE_PORT=str(port()),
               SKYFORGE_SESSION_TRACE="1", SKYFORGE_SESSION_LIMIT="2", CARGO_INCREMENTAL="1")
    for name in ("SKYFORGE_RUSTC_WORKERS", "CARGO_BUILD_JOBS"):
        env.pop(name, None)
    source = root / "src/lib.rs"

    def edit(value):
        source.write_text(f'pub fn text<T>(v: T) -> &\'static str {{ '
                          f'let x = v; let _keep = x; "{value}" }}\n'
                          'pub fn scalar<T>(x: u32, y: u32) -> u32 { x ^ y }\n')
        (root / "expected").write_text(value)

    edit("first")
    run(["cargo", "generate-lockfile", "--offline"], root, env)
    cmd = [launcher, "test", "--frozen", "--release", "--test", "reads", "--no-run"]

    def images():
        return {p for p in (root / "target").rglob("reads-*" + SUFFIX)
                if p.is_file() and p.parent.name in ("out", "deps") and os.access(p, os.X_OK)}

    paths = {}
    for step, (enabled, outline) in enumerate((
            (False, False), (True, False), (True, False), (False, False), (True, False),
            (True, False), (False, True), (True, True), (False, True), (True, True),
            (False, "scalar"), (True, "scalar"), (False, "scalar"), (True, "scalar"))):
        if step == 2:
            edit("newer")
        scalar = outline == "scalar"
        settings = dict(env, SKYFORGE_LITERAL_DATA=str(int(enabled)),
                        SKYFORGE_OUTLINE="scalar" if scalar else str(int(outline)))
        _, log = run(cmd, root, settings)
        stats, = (line for line in log.splitlines() if line.startswith("skyforge: session cycle="))
        calls = 0
        for field in ("spawned", "reused", "fallback"):
            count, = numbers(stats, field)
            calls += count
        # Cargo replays earlier diagnostics for clean units. Check the
        # executor's own counts before interpreting compiler measurements.
        transformed = numbers(log, "returned_literals") if calls else []
        assert transformed == ([1] if enabled and calls else []), log
        outlined = sum(numbers(log, "outlined")) if calls else 0
        assert outlined == int(outline is True and calls > 0), log
        if calls:
            assert sum(numbers(log, "factored")) == int(scalar), log
        if step in (0, 1, 2, 3, 6, 7, 10, 11):
            assert calls >= 2, log
        if step in (4, 8, 9, 12, 13):
            assert calls == 0, log
        if step == 5:
            assert "resumed prepared session" in log and calls == 0, log
        if step == 2 and sys.platform == "linux":
            assert numbers(stats, "reused") == [1], log
        binaries = images()
        key = enabled, outline
        if key not in paths:
            paths[key], = binaries.difference(paths.values())
        assert binaries == set(paths.values()), binaries
        run([paths[key]], root, settings, required_stdout="test result: ok. 1 passed")
        print(json.dumps(dict(case="mode_switch", enabled=enabled, outline=outline, step=step,
                              binaries=len(binaries), calls=calls, returned=sum(transformed))))
    # Make a successful rebuild impossible, then verify the error is
    # reported even though all six older test images are still present.
    source.write_text("pub fn text<T>(_: T) -> &'static str { 7 }")
    _, log = run(cmd, root, settings, success=False)
    assert "E0308" in log, log
    edit("recovered")
    _, log = run(cmd, root, settings)
    assert numbers(log, "returned_literals") == [1], log
    run([paths[True, "scalar"]], root, settings, required_stdout="test result: ok. 1 passed")
    print(json.dumps(dict(case="recovered", type_error=True)))
    # These profiles cannot use the transform. Toggling it must not
    # change the library or downstream Cargo metadata in either case.
    for variable in ("CARGO_PROFILE_RELEASE_OPT_LEVEL", "CARGO_INCREMENTAL"):
        edit(variable)
        profile = dict(settings, **{variable: "0"})
        _, log = run(cmd, root, profile)
        assert not numbers(log, "returned_literals") and not numbers(log, "outlined"), log
        before = images()
        _, log = run(cmd, root, dict(profile, SKYFORGE_LITERAL_DATA="0", SKYFORGE_OUTLINE="0"))
        assert before == images() and not numbers(log, "returned_literals") and not numbers(log, "outlined"), log
        print(json.dumps(dict(case="ineligible", setting=variable, distinct_images=0)))
    # An attribute macro can observe the complete token stream. Exclude
    # its consumers, even when the function itself looks eligible.
    macro = root / "inspect"
    macro.mkdir()
    (macro / "Cargo.toml").write_text(
        '[package]\nname="inspect"\nversion="1.0.0"\nedition="2021"\n'
        '[lib]\nproc-macro=true\npath="lib.rs"\n')
    (macro / "lib.rs").write_text("""
        extern crate proc_macro;
        use proc_macro::TokenStream;
        #[proc_macro_attribute]
        pub fn original(_: TokenStream, item: TokenStream) -> TokenStream {
            assert!(!item.to_string().to_uppercase().contains("__SKYFORGE"));
            item
        }
    """)
    with (root / "Cargo.toml").open("a") as manifest:
        manifest.write('[dependencies]\ninspect={path="inspect"}\n')
    run(["cargo", "generate-lockfile", "--offline"], root, env)
    edit("macro")
    source.write_text("#[inspect::original]\n" + source.read_text())
    before = images()
    _, log = run(cmd, root, settings)
    assert not numbers(log, "returned_literals") and not numbers(log, "outlined"), log
    assert not numbers(log, "factored") and not numbers(log, "scalar_candidates"), log
    extra, = images() - before
    run([extra], root, settings, required_stdout="test result: ok. 1 passed")
    print(json.dumps(dict(case="macro", original_tokens=True)))
    time.sleep(11)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path, default=FOLDER / ("skyforge" + SUFFIX))
    parser.add_argument("--cpus", type=int, nargs="+")
    args = parser.parse_args()
    limit_cpus(args.cpus)
    path = args.launcher.resolve(strict=True)
    with tempfile.TemporaryDirectory() as directory:
        tree = Path(directory)
        settings = environment()
        direct(tree, path.with_name("skyforge-rustc" + SUFFIX), settings)
        ranges(tree / "ranges", path.with_name("skyforge-rustc" + SUFFIX), settings)
        session(tree / "session", path, settings)
